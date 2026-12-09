"""Repository interface and its SQLite implementation (decision D11).

Decision: SQLite (WAL) behind an interface, over Postgres (operations overhead) or in-memory dicts (no durable
records), because writes are transactional and the engine never sees SQL, so Postgres or a DMS API can replace it.

Storage layout:
* master data (retailers, products, history, stock snapshot, preferences) is seeded from the workbook into
  ``master`` rows (JSON payloads validated by the Pydantic schemas) and cached in memory at start-up;
* runtime records (callbacks, complaints, escalations, ...) go to one ``records`` table, one JSON payload per
  record, validated by their Pydantic models before writing.
  Decision: one generic table over fourteen bespoke ones, because the console only filters by kind, retailer or
  call, and a new record kind then needs no migration;
* confirmed orders go to ``orders`` with a UNIQUE idempotency key, so a repeated "haan, confirm" can never
  create a second order (invariant I6, decision D17);
* ``stock_holds`` keeps short-lived in-cart holds per call (invariant I2b).
"""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

from telecaller.data.loader import load_workbook
from telecaller.data.schemas import (
    CallScenario,
    Dataset,
    InventoryRow,
    Product,
    PurchaseRecord,
    Retailer,
    RetailerPreference,
)


class Repository(Protocol):
    """What the domain and dialogue layers may ask of the data store."""

    def retailer(self, retailer_id: str) -> Retailer:
        """Return one retailer by ID.

        Args:
            retailer_id: Retailer ID (never a name: 100 retailers share 78 names).

        Returns:
            The retailer.
        """

    def retailers(self) -> list[Retailer]:
        """Return all retailers."""

    def product(self, sku_id: str) -> Product:
        """Return one product by SKU ID.

        Args:
            sku_id: SKU ID, e.g. ``"P002"``.

        Returns:
            The product.
        """

    def products(self) -> list[Product]:
        """Return the catalogue."""

    def history(self, retailer_id: str) -> list[PurchaseRecord]:
        """Return the retailer's per-SKU purchase history (10 rows).

        Args:
            retailer_id: Retailer ID.

        Returns:
            One purchase record per SKU the retailer buys.
        """

    def preference(self, retailer_id: str) -> RetailerPreference:
        """Return the retailer's preferences.

        Args:
            retailer_id: Retailer ID.

        Returns:
            Calling window, language, preferred brands, typical order value and do-not-call flag.
        """

    def snapshot_stock(self, distributor_id: str, sku_id: str) -> int:
        """Return the stock snapshot for one distributor and SKU.

        Args:
            distributor_id: Distributor ID, e.g. ``"D006"``.
            sku_id: SKU ID.

        Returns:
            Units in the workbook's snapshot.
        """

    def available_now(self, distributor_id: str, sku_id: str, call_id: str | None = None) -> int:
        """Return sellable units now (snapshot minus confirmed orders and other calls' holds).

        Args:
            distributor_id: The retailer's mapped distributor (I2).
            sku_id: SKU ID.
            call_id: The asking call, whose own hold is not subtracted.

        Returns:
            Non-negative sellable units (I2b).
        """

    def is_do_not_call(self, retailer_id: str) -> bool:
        """Return True when the sheet flag or a runtime request says do not call.

        Args:
            retailer_id: Retailer ID.

        Returns:
            Whether the retailer must not be called (E02, CS16).
        """


class SQLiteRepository:
    """SQLite-backed repository seeded from the workbook.

    Thread-safe for the demo's needs: one connection, and every read and write holds the same re-entrant
    lock (Pipecat runs the voice pipeline on asyncio, while FastAPI runs the console's plain ``def``
    endpoints on a thread pool, so several threads use the connection at once). Reads go through
    :meth:`_fetchall`, which fetches all rows before releasing the lock.
    """

    def __init__(self, db_path: Path | str, workbook: Path | str | None = None, *, reseed: bool = False) -> None:
        """Open (and if needed create and seed) the database.

        Args:
            db_path: SQLite file, or ``":memory:"`` for tests.
            workbook: Workbook used to seed master data when the database is new or ``reseed`` is True.
            reseed: Drop all runtime state and re-seed master data (``scripts/reset_demo_state.py``).
        """
        self._lock = threading.RLock()
        if str(db_path) != ":memory:":
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(db_path), check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA foreign_keys=ON")
        self._create_tables()
        empty = self._db.execute("SELECT COUNT(*) FROM master").fetchone()[0] == 0
        if reseed or empty:
            if workbook is None:
                raise ValueError("a workbook path is required to seed a new database")
            self.reseed(load_workbook(workbook))
        self._cache()

    # ------------------------------------------------------------------ setup
    def _create_tables(self) -> None:
        """Create the four tables if they do not exist."""
        with self._lock, self._db:
            self._db.executescript("""
                CREATE TABLE IF NOT EXISTS master (
                    kind TEXT NOT NULL, key TEXT NOT NULL, payload TEXT NOT NULL, PRIMARY KEY (kind, key));
                CREATE TABLE IF NOT EXISTS records (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, retailer_id TEXT, call_id TEXT,
                    created_at TEXT NOT NULL, payload TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS records_kind ON records(kind, retailer_id);
                CREATE TABLE IF NOT EXISTS orders (
                    order_id TEXT PRIMARY KEY, idempotency_key TEXT NOT NULL UNIQUE, retailer_id TEXT NOT NULL,
                    distributor_id TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL,
                    payload TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS order_lines (
                    order_id TEXT NOT NULL REFERENCES orders(order_id), distributor_id TEXT NOT NULL,
                    sku_id TEXT NOT NULL, quantity INTEGER NOT NULL CHECK (quantity > 0));
                CREATE TABLE IF NOT EXISTS stock_holds (
                    call_id TEXT NOT NULL, distributor_id TEXT NOT NULL, sku_id TEXT NOT NULL,
                    quantity INTEGER NOT NULL, expires_at TEXT NOT NULL,
                    PRIMARY KEY (call_id, distributor_id, sku_id));
            """)

    def reseed(self, ds: Dataset) -> None:
        """Replace master data with the workbook's and clear all runtime state.

        Args:
            ds: A freshly loaded dataset.
        """
        rows: list[tuple[str, str, str]] = []
        rows += [("retailer", r.retailer_id, r.model_dump_json()) for r in ds.retailers]
        rows += [("product", p.sku_id, p.model_dump_json()) for p in ds.products]
        rows += [("purchase", f"{p.retailer_id}:{p.sku_id}", p.model_dump_json()) for p in ds.purchases]
        rows += [("inventory", f"{i.distributor_id}:{i.sku_id}", i.model_dump_json()) for i in ds.inventory]
        rows += [("preference", p.retailer_id, p.model_dump_json()) for p in ds.preferences]
        rows += [("scenario", s.scenario_id, s.model_dump_json()) for s in ds.scenarios]
        rows += [("data_quality", str(i), json.dumps(msg)) for i, msg in enumerate(ds.data_quality)]
        with self._lock, self._db:
            for table in ("order_lines", "orders", "records", "stock_holds", "master"):
                self._db.execute(f"DELETE FROM {table}")  # noqa: S608 - fixed table names
            self._db.executemany("INSERT INTO master(kind, key, payload) VALUES (?, ?, ?)", rows)

    def _cache(self) -> None:
        """Load master data into memory (it is read-only during calls)."""
        def load(kind: str, model: Any) -> dict[str, Any]:
            """Read every master row of one kind and validate it into its model.

            Args:
                kind: The ``master.kind`` value (retailer, product, purchase, ...).
                model: The Pydantic model class of that kind.

            Returns:
                The validated models keyed by their master key.
            """
            cur = self._db.execute("SELECT key, payload FROM master WHERE kind = ?", (kind,))
            return {k: model.model_validate_json(p) for k, p in cur.fetchall()}

        with self._lock:
            self._retailers: dict[str, Retailer] = load("retailer", Retailer)
            self._products: dict[str, Product] = load("product", Product)
            purchases: dict[str, PurchaseRecord] = load("purchase", PurchaseRecord)
            self._inventory: dict[str, InventoryRow] = load("inventory", InventoryRow)
            self._prefs: dict[str, RetailerPreference] = load("preference", RetailerPreference)
            self._scenarios: dict[str, CallScenario] = load("scenario", CallScenario)
        self._history: dict[str, list[PurchaseRecord]] = {}
        for p in purchases.values():
            self._history.setdefault(p.retailer_id, []).append(p)
        for rows in self._history.values():
            rows.sort(key=lambda p: p.sku_id)

    def _fetchall(self, sql: str, args: Iterable[Any] = ()) -> list[sqlite3.Row]:
        """Run a read query and fetch every row while holding the connection lock.

        Decision: reads take the same re-entrant lock as writes, over unlocked reads or a connection per thread,
        because the console's thread pool and the live call share one ``sqlite3`` connection.

        Unlocked concurrent ``execute`` calls on one connection raised ``InterfaceError: bad parameter or other API
        misuse`` under console load. Revisit with Postgres or more than one worker process.

        Args:
            sql: A parameterised SELECT statement.
            args: The query parameters.

        Returns:
            All rows, fetched before the lock is released, so no cursor outlives the lock.
        """
        with self._lock:
            return self._db.execute(sql, tuple(args)).fetchall()

    # ------------------------------------------------------------------ master data
    def retailer(self, retailer_id: str) -> Retailer:
        """Return one retailer by ID.

        Args:
            retailer_id: e.g. ``"R059"``.

        Returns:
            The retailer.

        Raises:
            KeyError: Unknown ID.
        """
        return self._retailers[retailer_id]

    def retailers(self) -> list[Retailer]:
        """Return all retailers, sorted by ID.

        Returns:
            List of retailers.
        """
        return [self._retailers[k] for k in sorted(self._retailers)]

    def product(self, sku_id: str) -> Product:
        """Return one product by SKU ID.

        Args:
            sku_id: e.g. ``"P001"``.

        Returns:
            The product.
        """
        return self._products[sku_id]

    def products(self) -> list[Product]:
        """Return the catalogue sorted by SKU ID.

        Returns:
            List of products.
        """
        return [self._products[k] for k in sorted(self._products)]

    def history(self, retailer_id: str) -> list[PurchaseRecord]:
        """Return the retailer's per-SKU history (10 rows, sorted by SKU).

        Args:
            retailer_id: Retailer ID.

        Returns:
            Purchase records.
        """
        return list(self._history.get(retailer_id, []))

    def preference(self, retailer_id: str) -> RetailerPreference:
        """Return the retailer's preference row.

        Args:
            retailer_id: Retailer ID.

        Returns:
            Preferences.
        """
        return self._prefs[retailer_id]

    def scenarios(self) -> list[CallScenario]:
        """Return CS01-CS19.

        Returns:
            Call scenarios sorted by ID.
        """
        return [self._scenarios[k] for k in sorted(self._scenarios)]

    def data_quality(self) -> list[str]:
        """Return the data-quality findings recorded at seeding time.

        Returns:
            Findings in plain language.
        """
        rows = self._fetchall("SELECT payload FROM master WHERE kind = 'data_quality' ORDER BY CAST(key AS INT)")
        return [json.loads(p) for (p,) in rows]

    # ------------------------------------------------------------------ stock (I2, I2b)
    def snapshot_stock(self, distributor_id: str, sku_id: str) -> int:
        """Return the workbook's stock snapshot for a distributor and SKU.

        Args:
            distributor_id: e.g. ``"D006"``.
            sku_id: e.g. ``"P002"``.

        Returns:
            Units in the snapshot.
        """
        return self._inventory[f"{distributor_id}:{sku_id}"].available_stock_units

    def available_now(self, distributor_id: str, sku_id: str, call_id: str | None = None) -> int:
        """Units the agent may sell now (invariant I2b).

        ``available_now`` = snapshot - quantities in CONFIRMED orders for this distributor and SKU - unexpired
        holds placed by OTHER calls. The asking call's own hold is not subtracted, so its cart can use it.

        Args:
            distributor_id: The retailer's mapped distributor (never another one: I2).
            sku_id: SKU ID.
            call_id: The asking call, whose own hold is ignored.

        Returns:
            Non-negative sellable units.
        """
        with self._lock:
            sold = self._db.execute(
                "SELECT COALESCE(SUM(l.quantity), 0) FROM order_lines l JOIN orders o ON o.order_id = l.order_id "
                "WHERE o.status = 'CONFIRMED' AND l.distributor_id = ? AND l.sku_id = ?",
                (distributor_id, sku_id)).fetchone()[0]
            held = self._db.execute(
                "SELECT COALESCE(SUM(quantity), 0) FROM stock_holds WHERE distributor_id = ? AND sku_id = ? "
                "AND expires_at > ? AND call_id != ?",
                (distributor_id, sku_id, _now_iso(), call_id or "")).fetchone()[0]
        return max(0, self.snapshot_stock(distributor_id, sku_id) - int(sold) - int(held))

    def set_hold(self, call_id: str, distributor_id: str, sku_id: str, quantity: int, ttl_seconds: int) -> None:
        """Create or replace this call's in-cart hold for one SKU (removed when ``quantity`` is 0).

        Args:
            call_id: The live call.
            distributor_id: Mapped distributor.
            sku_id: SKU ID.
            quantity: Units currently in the cart.
            ttl_seconds: Hold lifetime; a dropped call's holds expire on their own.
        """
        with self._lock, self._db:
            self._db.execute("DELETE FROM stock_holds WHERE call_id = ? AND distributor_id = ? AND sku_id = ?",
                             (call_id, distributor_id, sku_id))
            if quantity > 0:
                expires = (datetime.now(UTC) + timedelta(seconds=ttl_seconds)).isoformat()
                self._db.execute("INSERT INTO stock_holds VALUES (?, ?, ?, ?, ?)",
                                 (call_id, distributor_id, sku_id, quantity, expires))

    def release_holds(self, call_id: str) -> None:
        """Drop every hold of a call (after confirmation, cancellation or hang-up).

        Args:
            call_id: The call.
        """
        with self._lock, self._db:
            self._db.execute("DELETE FROM stock_holds WHERE call_id = ?", (call_id,))

    # ------------------------------------------------------------------ orders (I6, D17)
    def save_confirmed_order(self, order: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        """Persist a confirmed order once; a repeat with the same idempotency key returns the stored one.

        Args:
            order: Order JSON (``docs/order.schema.json``) with ``order_id``, ``idempotency_key``,
                ``retailer_id``, ``distributor_id`` and ``lines``.

        Returns:
            (stored order, created) where ``created`` is False for a duplicate confirmation.
        """
        with self._lock:
            row = self._db.execute("SELECT payload FROM orders WHERE idempotency_key = ?",
                                   (order["idempotency_key"],)).fetchone()
            if row:
                return json.loads(row[0]), False
            with self._db:
                self._db.execute("INSERT INTO orders VALUES (?, ?, ?, ?, ?, ?, ?)",
                                 (order["order_id"], order["idempotency_key"], order["retailer_id"],
                                  order["distributor_id"], order["confirmation_status"], order["created_at"],
                                  json.dumps(order, ensure_ascii=False)))
                self._db.executemany("INSERT INTO order_lines VALUES (?, ?, ?, ?)",
                                     [(order["order_id"], order["distributor_id"], ln["sku_id"],
                                       ln["quantity_units"]) for ln in order["lines"]])
        return order, True

    def get_order(self, order_id: str) -> dict[str, Any] | None:
        """Return a stored order by ID.

        Args:
            order_id: Order UUID.

        Returns:
            The order JSON, or None.
        """
        rows = self._fetchall("SELECT payload FROM orders WHERE order_id = ?", (order_id,))
        return json.loads(rows[0][0]) if rows else None

    def orders(self, retailer_id: str | None = None) -> list[dict[str, Any]]:
        """Return confirmed orders, newest first.

        Args:
            retailer_id: Optional filter.

        Returns:
            Order JSON payloads.
        """
        q, args = "SELECT payload FROM orders", ()
        if retailer_id:
            q, args = q + " WHERE retailer_id = ?", (retailer_id,)
        return [json.loads(p) for (p,) in self._fetchall(q + " ORDER BY created_at DESC", args)]

    # ------------------------------------------------------------------ records
    def add_record(self, kind: str, payload: dict[str, Any], *, retailer_id: str | None = None,
                   call_id: str | None = None) -> int:
        """Append a runtime record (callback, complaint, escalation, DNC update, insight, ...).

        Args:
            kind: Record type, e.g. ``"CallbackTask"``.
            payload: JSON-serialisable record (validated by its model before this call).
            retailer_id: For filtering.
            call_id: For filtering.

        Returns:
            The record's row ID.
        """
        with self._lock, self._db:
            cur = self._db.execute(
                "INSERT INTO records(kind, retailer_id, call_id, created_at, payload) VALUES (?, ?, ?, ?, ?)",
                (kind, retailer_id, call_id, _now_iso(), json.dumps(payload, ensure_ascii=False, default=str)))
            return int(cur.lastrowid)

    def update_record(self, record_id: int, payload: dict[str, Any]) -> None:
        """Replace a record's payload (escalation status changes from the review queue).

        Args:
            record_id: Row ID from :meth:`add_record`.
            payload: New payload.
        """
        with self._lock, self._db:
            self._db.execute("UPDATE records SET payload = ? WHERE id = ?",
                             (json.dumps(payload, ensure_ascii=False, default=str), record_id))

    def records(self, kind: str | None = None, *, retailer_id: str | None = None,
                call_id: str | None = None) -> list[dict[str, Any]]:
        """Query runtime records, oldest first, each with its ``_id`` and ``_kind``.

        Args:
            kind: Optional record type.
            retailer_id: Optional filter.
            call_id: Optional filter.

        Returns:
            Payload dicts.
        """
        clauses, args = [], []
        for col, val in (("kind", kind), ("retailer_id", retailer_id), ("call_id", call_id)):
            if val is not None:
                clauses.append(f"{col} = ?")
                args.append(val)
        q = "SELECT id, kind, payload FROM records" + (" WHERE " + " AND ".join(clauses) if clauses else "")
        out = []
        for rid, k, p in self._fetchall(q + " ORDER BY id", args):
            d = json.loads(p)
            d.update({"_id": rid, "_kind": k})
            out.append(d)
        return out

    # ------------------------------------------------------------------ do-not-call (CS16, E02)
    def is_do_not_call(self, retailer_id: str) -> bool:
        """True when the sheet flag is Yes or a runtime ``DNCUpdate`` exists for the retailer.

        Args:
            retailer_id: Retailer ID.

        Returns:
            Whether the retailer must not be called.
        """
        if self._prefs[retailer_id].do_not_call:
            return True
        return bool(self.records("DNCUpdate", retailer_id=retailer_id))

    def close(self) -> None:
        """Close the database connection, waiting for any query in flight on another thread."""
        with self._lock:
            self._db.close()


def _now_iso() -> str:
    """Current UTC time as ISO text (wall clock: used only for holds and audit, never for data logic).

    Returns:
        ISO-8601 timestamp.
    """
    return datetime.now(UTC).isoformat()


def iter_ids(items: Iterable[Any], attr: str) -> list[str]:
    """Return the given attribute of each item (small helper for tests and reports).

    Args:
        items: Model instances.
        attr: Attribute name.

    Returns:
        List of attribute values.
    """
    return [getattr(i, attr) for i in items]
