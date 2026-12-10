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

Stock writes are check-and-act in ONE transaction: :meth:`SQLiteRepository.try_hold` measures availability and
writes the hold together, and :meth:`SQLiteRepository.place_order` re-checks every line and inserts the order
together (``BEGIN IMMEDIATE`` under the connection lock), so two calls can never both sell the last units.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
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
        """Return True when the retailer's newest do-not-call decision is an opt-out.

        The sheet flag is the first decision; a later opt-out on a call or a staff decision in the console
        (an audited "allow calls again" or "mark do not call") overrides it.

        Args:
            retailer_id: Retailer ID.

        Returns:
            Whether the retailer must not be called (E02, CS16, C-3).
        """


@dataclass(frozen=True)
class OrderWrite:
    """Outcome of :meth:`SQLiteRepository.place_order`, one atomic stock check plus insert.

    Attributes:
        order: The stored order: the new one, or the one already stored under the same idempotency key (a repeat).
            None when nothing was stored (short stock or an order-ID conflict).
        created: True only when this call inserted the order.
        short_lines: Lines above ``available_now`` (then nothing is stored), each ``{"sku_id", "quantity",
            "available"}``; quantities of repeated SKU lines are summed.
        conflict: ``"order_id_exists"`` when the order ID is already stored under another idempotency key.
    """

    order: dict[str, Any] | None
    created: bool
    short_lines: list[dict[str, Any]] = field(default_factory=list)
    conflict: str | None = None


#: The OMS acknowledgement lookup. The literal ``kind = 'OMSAck'`` must stay in the SQL text: it is what lets SQLite
#: use the partial expression index ``records_oms_key`` (a bound parameter for the kind would force a table scan).
_OMS_ACK_BY_KEY = ("SELECT payload FROM records WHERE kind = 'OMSAck' "
                   "AND json_extract(payload, '$.idempotency_key') = ? ORDER BY id LIMIT 1")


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
        """Create the five tables and their indexes if they do not exist.

        ``CREATE INDEX IF NOT EXISTS`` also upgrades a database created before an index was added. The indexes
        serve the hot paths: the stock sum per distributor and SKU (``available_now``, run several times per
        turn), the order-line join, records of one call (the live console snapshot), holds per SKU, and the OMS
        acknowledgement lookup by idempotency key.

        Decision: a partial expression index on the ``OMSAck`` payload over a dedicated acknowledgement table,
        because acks stay ordinary records (the console lists them) while the lookup stops scanning every ack.
        """
        with self._lock, self._db:
            self._db.executescript("""
                CREATE TABLE IF NOT EXISTS master (
                    kind TEXT NOT NULL, key TEXT NOT NULL, payload TEXT NOT NULL, PRIMARY KEY (kind, key));
                CREATE TABLE IF NOT EXISTS records (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, retailer_id TEXT, call_id TEXT,
                    created_at TEXT NOT NULL, payload TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS records_kind ON records(kind, retailer_id);
                CREATE INDEX IF NOT EXISTS records_call ON records(call_id);
                CREATE INDEX IF NOT EXISTS records_oms_key ON records(json_extract(payload, '$.idempotency_key'))
                    WHERE kind = 'OMSAck';
                CREATE TABLE IF NOT EXISTS orders (
                    order_id TEXT PRIMARY KEY, idempotency_key TEXT NOT NULL UNIQUE, retailer_id TEXT NOT NULL,
                    distributor_id TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL,
                    payload TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS order_lines (
                    order_id TEXT NOT NULL REFERENCES orders(order_id), distributor_id TEXT NOT NULL,
                    sku_id TEXT NOT NULL, quantity INTEGER NOT NULL CHECK (quantity > 0));
                CREATE INDEX IF NOT EXISTS order_lines_stock ON order_lines(distributor_id, sku_id);
                CREATE INDEX IF NOT EXISTS order_lines_order ON order_lines(order_id);
                CREATE TABLE IF NOT EXISTS stock_holds (
                    call_id TEXT NOT NULL, distributor_id TEXT NOT NULL, sku_id TEXT NOT NULL,
                    quantity INTEGER NOT NULL, expires_at TEXT NOT NULL,
                    PRIMARY KEY (call_id, distributor_id, sku_id));
                CREATE INDEX IF NOT EXISTS stock_holds_stock ON stock_holds(distributor_id, sku_id);
            """)

    @contextmanager
    def _immediate(self) -> Iterator[sqlite3.Connection]:
        """Run a check-then-write as one transaction that holds SQLite's write lock from its first statement.

        Decision: ``BEGIN IMMEDIATE`` under the re-entrant lock, over the module's implicit deferred transaction,
        because a stock or idempotency check must not interleave with another writer: the lock serialises this
        process's threads, and the immediate write lock serialises other processes on the same file.

        Yields:
            The connection, inside the open transaction (committed on exit, rolled back on any exception).
        """
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield self._db
            except BaseException:
                self._db.rollback()
                raise
            self._db.commit()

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

    def distributor_ids(self) -> set[str]:
        """Return every distributor in the stock snapshot (the OMS rejects any other ID).

        Returns:
            Distributor IDs, e.g. ``{"D001", ..., "D010"}``.
        """
        return {key.split(":", 1)[0] for key in self._inventory}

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
            self._write_hold(call_id, distributor_id, sku_id, quantity, ttl_seconds)

    def _write_hold(self, call_id: str, distributor_id: str, sku_id: str, quantity: int, ttl_seconds: int) -> None:
        """Replace one hold row inside the caller's transaction (no stock check here).

        Args:
            call_id: The live call.
            distributor_id: Mapped distributor.
            sku_id: SKU ID.
            quantity: Units to hold; 0 or less deletes the hold.
            ttl_seconds: Hold lifetime from now.
        """
        self._db.execute("DELETE FROM stock_holds WHERE call_id = ? AND distributor_id = ? AND sku_id = ?",
                         (call_id, distributor_id, sku_id))
        if quantity > 0:
            expires = (datetime.now(UTC) + timedelta(seconds=ttl_seconds)).isoformat()
            self._db.execute("INSERT INTO stock_holds VALUES (?, ?, ?, ?, ?)",
                             (call_id, distributor_id, sku_id, quantity, expires))

    def try_hold(self, call_id: str, distributor_id: str, sku_id: str, quantity: int, ttl_seconds: int) -> int:
        """Check stock and write this call's hold for one SKU in one transaction (invariants I2, I2b).

        The cart calls this for every line it adds or changes. The hold is the line's whole quantity (not an
        increment), so the check compares ``quantity`` with the units available to this call, i.e. excluding the
        call's own current hold, which the new hold replaces.

        Decision: measure and write in ONE ``BEGIN IMMEDIATE`` transaction over ``available_now`` followed by
        ``set_hold``, because two calls could both pass the separate check before either wrote its hold (measured
        oversell: 80 units confirmed against 8 in stock with 10 concurrent carts).

        Args:
            call_id: The live call.
            distributor_id: The retailer's mapped distributor.
            sku_id: SKU ID.
            quantity: The cart line's new total; 0 or less releases the hold.
            ttl_seconds: Hold lifetime (a dropped call's holds expire on their own).

        Returns:
            Units available to this call, measured inside the transaction. The hold is written only when
            ``0 < quantity <= available``; otherwise the call's previous hold for the SKU is left unchanged, so a
            refused change never shrinks or grows what the cart already holds.
        """
        with self._immediate():
            available = self.available_now(distributor_id, sku_id, call_id)
            if quantity <= 0 or quantity <= available:
                self._write_hold(call_id, distributor_id, sku_id, quantity, ttl_seconds)
        return available

    def release_holds(self, call_id: str) -> None:
        """Drop every hold of a call (after confirmation, cancellation or hang-up).

        Args:
            call_id: The call.
        """
        with self._lock, self._db:
            self._db.execute("DELETE FROM stock_holds WHERE call_id = ?", (call_id,))

    # ------------------------------------------------------------------ orders (I6, D17)
    def place_order(self, order: dict[str, Any], *, call_id: str | None = None, check_stock: bool = True,
                    stamp_stock: bool = False) -> OrderWrite:
        """Store a confirmed order once, after re-checking its stock, all in one transaction (I2, I2b, I6).

        Inside one ``BEGIN IMMEDIATE`` transaction: a stored order with the same idempotency key is returned as a
        repeat; an order ID already used by another key is refused; with ``check_stock`` every SKU's total
        quantity is compared with ``available_now`` at the order's distributor (excluding ``call_id``'s own
        holds, which this order consumes) and nothing is stored when any line is short; otherwise the order and
        its lines are inserted and ``call_id``'s holds are released.

        Decision: re-check at insert time over trusting the in-cart holds, because a hold can expire during a long
        call (900 s TTL) and another call may then take the units; the old code confirmed 16 units against 14.
        Decision: release the call's holds in the same transaction over a separate release afterwards, because in
        between the units count twice (order + hold) and a concurrent confirmation was refused for stock it had.

        Args:
            order: Order JSON (``docs/order.schema.json``) with ``order_id``, ``idempotency_key``, ``retailer_id``,
                ``distributor_id``, ``confirmation_status``, ``created_at`` and ``lines`` (``sku_id``,
                ``quantity_units``).
            call_id: The confirming call: its holds are not subtracted, and are released once the order is stored.
            check_stock: Refuse the order when a line exceeds ``available_now``.
            stamp_stock: Write each line's ``stock_checked_units`` as the availability measured here (the cart's
                own orders); False keeps an externally posted body byte-for-byte, so its replay still matches.

        Returns:
            What happened (:class:`OrderWrite`).
        """
        lines = order["lines"]
        with self._immediate() as db:
            row = db.execute("SELECT payload FROM orders WHERE idempotency_key = ?",
                             (order["idempotency_key"],)).fetchone()
            if row:
                return OrderWrite(json.loads(row[0]), False)
            if db.execute("SELECT 1 FROM orders WHERE order_id = ?", (order["order_id"],)).fetchone():
                return OrderWrite(None, False, conflict="order_id_exists")
            stored = order
            if check_stock:
                wanted: dict[str, int] = {}
                for ln in lines:
                    wanted[ln["sku_id"]] = wanted.get(ln["sku_id"], 0) + int(ln["quantity_units"])
                available = {sku: self.available_now(order["distributor_id"], sku, call_id) for sku in wanted}
                short = [{"sku_id": sku, "quantity": qty, "available": available[sku]}
                         for sku, qty in wanted.items() if qty > available[sku]]
                if short:
                    return OrderWrite(None, False, short)
                if stamp_stock:
                    stored = {**order, "lines": [{**ln, "stock_checked_units": available[ln["sku_id"]]}
                                                 for ln in lines]}
            db.execute("INSERT INTO orders VALUES (?, ?, ?, ?, ?, ?, ?)",
                       (stored["order_id"], stored["idempotency_key"], stored["retailer_id"],
                        stored["distributor_id"], stored["confirmation_status"], stored["created_at"],
                        json.dumps(stored, ensure_ascii=False)))
            db.executemany("INSERT INTO order_lines VALUES (?, ?, ?, ?)",
                           [(stored["order_id"], stored["distributor_id"], ln["sku_id"], ln["quantity_units"])
                            for ln in stored["lines"]])
            if call_id is not None:
                db.execute("DELETE FROM stock_holds WHERE call_id = ?", (call_id,))
        return OrderWrite(stored, True)

    def save_confirmed_order(self, order: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        """Persist a confirmed order once, without a stock check; a repeat key returns the stored one.

        Used for replays of an order already stored (the cart's duplicate "haan, confirm") and by tests that seed
        orders directly. New orders from a call or the OMS go through :meth:`place_order`, which re-checks stock.

        Args:
            order: Order JSON (``docs/order.schema.json``) with ``order_id``, ``idempotency_key``,
                ``retailer_id``, ``distributor_id`` and ``lines``.

        Returns:
            (stored order, created) where ``created`` is False for a duplicate confirmation.

        Raises:
            sqlite3.IntegrityError: The order ID is already stored under another idempotency key.
        """
        written = self.place_order(order, check_stock=False)
        if written.order is None:
            raise sqlite3.IntegrityError(f"order_id {order['order_id']} is stored under another idempotency key")
        return written.order, written.created

    def order_by_key(self, idempotency_key: str) -> dict[str, Any] | None:
        """Return the stored order with this idempotency key (the OMS compares a replayed body with it).

        Args:
            idempotency_key: ``call_id:version``.

        Returns:
            The order JSON, or None.
        """
        rows = self._fetchall("SELECT payload FROM orders WHERE idempotency_key = ?", (idempotency_key,))
        return json.loads(rows[0][0]) if rows else None

    # ------------------------------------------------------------------ OMS acknowledgements (I6)
    def oms_ack(self, idempotency_key: str) -> dict[str, Any] | None:
        """Return the OMS acknowledgement recorded for an idempotency key (one indexed lookup, no scan).

        Args:
            idempotency_key: ``call_id:version``.

        Returns:
            The ack payload (no internal ``_id``/``_kind`` fields), or None.
        """
        rows = self._fetchall(_OMS_ACK_BY_KEY, (idempotency_key,))
        return json.loads(rows[0][0]) if rows else None

    def add_oms_ack(self, ack: dict[str, Any], *, retailer_id: str | None = None,
                    call_id: str | None = None) -> tuple[dict[str, Any], bool]:
        """Record an OMS acknowledgement once per idempotency key (lookup and insert in one transaction).

        Args:
            ack: ``{oms_order_id, order_id, idempotency_key, status, received_at}``.
            retailer_id: For filtering.
            call_id: For filtering.

        Returns:
            (the ack on record, created): the earlier ack and False when the key was acknowledged before.
        """
        with self._immediate() as db:
            row = db.execute(_OMS_ACK_BY_KEY, (ack["idempotency_key"],)).fetchone()
            if row:
                return json.loads(row[0]), False
            db.execute("INSERT INTO records(kind, retailer_id, call_id, created_at, payload) VALUES (?, ?, ?, ?, ?)",
                       ("OMSAck", retailer_id, call_id, _now_iso(), json.dumps(ack, ensure_ascii=False, default=str)))
        return ack, True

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

    # ------------------------------------------------------------------ do-not-call (CS16, E02, C-3)
    # The do-not-call state is an append-only list of decisions per retailer: the workbook's Do_Not_Call_Flag is
    # the initial opt-out, and every ``DNCUpdate`` record after it is a later decision ("added" when the retailer
    # opts out on a call or staff mark the shop, "removed" when the retailer asks to be called again). The newest
    # decision wins; no decision is ever deleted, so the full audit trail stays readable.
    # Decision: "latest decision wins" over "any opt-out is permanent", because a retailer who asks to be called
    # by an executive must be callable again, and an audited re-consent is the only way to get there; a removal
    # never erases the opt-out it overrides.
    def is_do_not_call(self, retailer_id: str) -> bool:
        """True when the retailer's newest do-not-call decision is an opt-out ("added").

        The newest ``DNCUpdate`` record decides; with no record, the workbook's ``Do_Not_Call_Flag`` does. Records
        written before decisions carried an ``action`` (call opt-outs) count as "added".

        Args:
            retailer_id: Retailer ID.

        Returns:
            Whether the retailer must not be called (E02, CS16, C-3).

        Raises:
            KeyError: For an unknown retailer.
        """
        sheet_flag = self._prefs[retailer_id].do_not_call
        recs = self.records("DNCUpdate", retailer_id=retailer_id)
        if not recs:
            return sheet_flag
        return dnc_action(recs[-1]) == DNC_ADDED

    def dnc_state(self, retailer_id: str) -> dict[str, Any]:
        """The retailer's do-not-call state with its full decision history (for the console's admin dialog).

        Args:
            retailer_id: Retailer ID.

        Returns:
            ``{"retailer_id", "do_not_call", "sheet_flag", "latest", "history"}``: ``history`` lists every decision
            oldest first (see :func:`dnc_decision`; the sheet flag, when set, is the first entry) and ``latest`` is
            its last entry (None when the retailer was never on the list).

        Raises:
            KeyError: For an unknown retailer.
        """
        return self._dnc_state(retailer_id, self.records("DNCUpdate", retailer_id=retailer_id))

    def dnc_states(self) -> dict[str, dict[str, Any]]:
        """The do-not-call state of every retailer that has any decision (sheet flag or record), in one query.

        Returns:
            States keyed by retailer ID (see :meth:`dnc_state`); retailers never on the list are left out.
        """
        by_retailer: dict[str, list[dict[str, Any]]] = {}
        for rec in self.records("DNCUpdate"):
            by_retailer.setdefault(rec["retailer_id"], []).append(rec)
        ids = sorted({rid for rid, p in self._prefs.items() if p.do_not_call} | set(by_retailer) & set(self._prefs))
        return {rid: self._dnc_state(rid, by_retailer.get(rid, [])) for rid in ids}

    def _dnc_state(self, retailer_id: str, recs: list[dict[str, Any]]) -> dict[str, Any]:
        """Build one retailer's state from its ``DNCUpdate`` records (oldest first).

        Args:
            retailer_id: Retailer ID.
            recs: The retailer's records, oldest first.

        Returns:
            The state dict described in :meth:`dnc_state`.
        """
        sheet_flag = self._prefs[retailer_id].do_not_call
        history = ([_sheet_decision()] if sheet_flag else []) + [dnc_decision(r) for r in recs]
        latest = history[-1] if history else None
        return {"retailer_id": retailer_id, "do_not_call": bool(latest and latest["action"] == DNC_ADDED),
                "sheet_flag": sheet_flag, "latest": latest, "history": history}

    def set_do_not_call(self, retailer_id: str, do_not_call: bool, *, actor: str, reason: str,
                        at: str | None = None) -> tuple[dict[str, Any], bool]:
        """Record a staff decision: put the retailer on the do-not-call list, or take it off (re-consent).

        A request that matches the current state writes nothing (the audit trail only holds real changes). The
        check and the write run under the connection lock, so two consoles cannot both record the same change.

        Decision: the decision time is the wall clock, over the demo clock, because it is an audit record of what
        a person did and when; the demo clock only drives calling rules (windows, callbacks).

        Args:
            retailer_id: Retailer ID.
            do_not_call: True to add the retailer to the list, False to allow calls again.
            actor: Who decided (the console's "Acting as" name).
            reason: Why (required by the API; e.g. "Retailer asked to be called by an executive").
            at: ISO time of the decision (tests pin it); default now.

        Returns:
            ``(state, changed)``: the new state (see :meth:`dnc_state`) and whether a record was written.

        Raises:
            KeyError: For an unknown retailer.
        """
        with self._lock:
            if self.is_do_not_call(retailer_id) == do_not_call:
                return self.dnc_state(retailer_id), False
            payload = {"retailer_id": retailer_id, "call_id": None,
                       "action": DNC_ADDED if do_not_call else DNC_REMOVED, "reason": reason, "utterance": None,
                       "actor": actor, "source": "console",
                       "created_at": at or datetime.now().isoformat(timespec="seconds")}
            self.add_record("DNCUpdate", payload, retailer_id=retailer_id)
            return self.dnc_state(retailer_id), True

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


#: ``DNCUpdate.action`` values: "added" puts a retailer on the do-not-call list, "removed" takes it off.
DNC_ADDED = "added"
DNC_REMOVED = "removed"


def dnc_action(record: dict[str, Any]) -> str:
    """The action of a ``DNCUpdate`` record ("added" for records written before actions existed: call opt-outs).

    Args:
        record: A ``DNCUpdate`` payload.

    Returns:
        ``"added"`` or ``"removed"``.
    """
    return DNC_REMOVED if record.get("action") == DNC_REMOVED else DNC_ADDED


def dnc_decision(record: dict[str, Any]) -> dict[str, Any]:
    """One ``DNCUpdate`` record as a console-ready decision (who, when, why, from where).

    Args:
        record: A ``DNCUpdate`` payload with its ``_id``.

    Returns:
        ``{"action", "source", "actor", "reason", "utterance", "created_at", "call_id", "record_id"}``; ``source``
        is ``"call"`` for an opt-out the retailer said on a call and ``"console"`` for a staff decision.
    """
    source = record.get("source") or ("call" if record.get("call_id") else "console")
    actor = record.get("actor") or ("Retailer, on a call" if source == "call" else "Marico console")
    return {"action": dnc_action(record), "source": source, "actor": actor, "reason": record.get("reason") or "",
            "utterance": record.get("utterance"), "created_at": record.get("created_at"),
            "call_id": record.get("call_id"), "record_id": record.get("_id")}


def _sheet_decision() -> dict[str, Any]:
    """The workbook's Do_Not_Call_Flag as the first decision of a flagged retailer (no time: it predates calls).

    Returns:
        A decision dict shaped like :func:`dnc_decision`'s.
    """
    return {"action": DNC_ADDED, "source": "sheet", "actor": "Retailer master (workbook)",
            "reason": "Do_Not_Call_Flag is Yes in the retailer master", "utterance": None, "created_at": None,
            "call_id": None, "record_id": None}


def iter_ids(items: Iterable[Any], attr: str) -> list[str]:
    """Return the given attribute of each item (small helper for tests and reports).

    Args:
        items: Model instances.
        attr: Attribute name.

    Returns:
        List of attribute values.
    """
    return [getattr(i, attr) for i in items]
