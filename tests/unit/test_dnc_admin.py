"""Do-not-call admin: the newest decision wins, staff can allow calls again (or mark a shop), every change is audited.

The workbook's ``Do_Not_Call_Flag`` is the first decision for R001, R025 and R082; an opt-out on a call writes a
``DNCUpdate`` ("added"); a signed-in Marico employee can record a re-consent ("removed") or a manual opt-out from the
console. Nothing is ever deleted.
REQ: C-3, CS16, E02.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from telecaller.config import Settings
from telecaller.data.repository import SQLiteRepository
from telecaller.domain.planner import plan_window
from tests.unit.test_live_calls import join, make_app, next_event, recv
from tests.unit.test_web_auth import PASSCODE, _login

REASON = "Retailer asked to be called by an executive"


def _dnc_suppressed(repo: SQLiteRepository, settings: Settings, window: str) -> set[str]:
    """Retailers the planner suppresses as do-not-call in one window.

    Args:
        repo: Repository.
        settings: Settings.
        window: Calling window, e.g. ``"15:00-17:00"``.

    Returns:
        Retailer IDs suppressed with reason ``DO_NOT_CALL``.
    """
    plan = plan_window(repo, window, settings.business, now=settings.demo_clock)
    return {s["retailer"] for s in plan["suppressed"] if s["reason"] == "DO_NOT_CALL"}


@pytest.fixture()
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    """The started hosted-demo app (console API, live hub) on a fresh database.

    Args:
        tmp_path: Temporary directory.
        monkeypatch: pytest monkeypatch.

    Yields:
        The test client; ``client.repo`` is its repository.
    """
    app, repo = make_app(tmp_path, monkeypatch)
    with TestClient(app) as c:
        c.repo = repo  # type: ignore[attr-defined]
        yield c
    repo.close()


def _allow(client: TestClient, rid: str = "R001", **overrides: object) -> object:
    """POST "allow calls again" for a retailer.

    Args:
        client: Test client.
        rid: Retailer ID.
        **overrides: Body fields to replace.

    Returns:
        The HTTP response.
    """
    body = {"do_not_call": False, "reason": REASON, "actor": "Asha (sales ops)", **overrides}
    return client.post(f"/api/retailers/{rid}/do-not-call", json=body)


# ------------------------------------------------------------------------------------------ repository semantics
def test_C3_sheet_flag_is_overridden_by_a_later_removal_and_kept_in_history(repo: SQLiteRepository) -> None:
    """R001's sheet flag counts as the first opt-out; a staff removal makes it callable, with both decisions kept."""
    assert repo.is_do_not_call("R001") and repo.dnc_state("R001")["latest"]["source"] == "sheet"
    state, changed = repo.set_do_not_call("R001", False, actor="Asha", reason=REASON, at="2026-11-20T18:00:00")
    assert changed and not state["do_not_call"] and not repo.is_do_not_call("R001")
    assert [(d["action"], d["source"]) for d in state["history"]] == [("added", "sheet"), ("removed", "console")]
    latest = state["latest"]
    assert (latest["actor"], latest["reason"], latest["created_at"]) == ("Asha", REASON, "2026-11-20T18:00:00")
    assert state["sheet_flag"] is True


def test_C3_runtime_add_remove_add_newest_decision_wins(repo: SQLiteRepository) -> None:
    """A call opt-out (record without ``action``) adds; a removal re-allows; a staff mark adds again. REQ: CS16."""
    assert not repo.is_do_not_call("R059")
    repo.add_record("DNCUpdate", {"retailer_id": "R059", "call_id": "call-1", "reason": "retailer asked",
                                  "utterance": "call mat karna", "created_at": "2026-11-20T17:30:00"},
                    retailer_id="R059", call_id="call-1")
    assert repo.is_do_not_call("R059") and repo.dnc_state("R059")["latest"]["source"] == "call"
    repo.set_do_not_call("R059", False, actor="Asha", reason=REASON)
    assert not repo.is_do_not_call("R059")
    repo.set_do_not_call("R059", True, actor="Ravi", reason="Retailer phoned the office to opt out")
    assert repo.is_do_not_call("R059")
    assert [d["action"] for d in repo.dnc_state("R059")["history"]] == ["added", "removed", "added"]
    assert len(repo.records("DNCUpdate", retailer_id="R059")) == 3


def test_C3_matching_request_writes_no_record(repo: SQLiteRepository) -> None:
    """Marking a callable shop callable (or a listed shop listed) changes nothing and stores nothing."""
    _, changed = repo.set_do_not_call("R059", False, actor="Asha", reason=REASON)
    assert not changed and repo.records("DNCUpdate") == []
    _, changed = repo.set_do_not_call("R001", True, actor="Asha", reason="duplicate")
    assert not changed and repo.records("DNCUpdate") == []


def test_C3_planner_stops_suppressing_an_unflagged_retailer(repo: SQLiteRepository, settings: Settings) -> None:
    """After an allowed re-consent the planner no longer lists R001 as do-not-call in its window. REQ: E02."""
    window = repo.preference("R001").preferred_calling_window
    assert "R001" in _dnc_suppressed(repo, settings, window)
    repo.set_do_not_call("R001", False, actor="Asha", reason=REASON)
    assert "R001" not in _dnc_suppressed(repo, settings, window)


# ------------------------------------------------------------------------------------------ API
def test_C3_console_can_allow_calls_again_with_audit_record(client: TestClient) -> None:
    """The POST returns the new state, writes a DNCUpdate "removed" record and the text call is then allowed."""
    assert client.post("/api/text-call/R001", json={"override": True}).status_code == 403
    r = _allow(client)
    assert r.status_code == 200
    body = r.json()
    assert body["changed"] and body["do_not_call"] is False and body["name"] == "Sharma Traders"
    assert body["latest"]["action"] == "removed" and body["latest"]["actor"] == "Asha (sales ops)"
    recs = client.get("/api/records", params={"kind": "DNCUpdate"}).json()["records"]
    assert [(x["action"], x["reason"], x["source"]) for x in recs] == [("removed", REASON, "console")]
    assert client.get("/api/retailers/R001/do-not-call").json()["do_not_call"] is False
    assert client.post("/api/text-call/R001", json={"override": True}).status_code == 200
    again = _allow(client).json()
    assert again["changed"] is False and len(client.get("/api/records", params={"kind": "DNCUpdate"}).json()[
        "records"]) == 1


def test_C3_console_can_mark_a_retailer_do_not_call(client: TestClient) -> None:
    """Marking R059 do not call blocks the next text call (403) and lists it under /api/do-not-call."""
    r = _allow(client, "R059", do_not_call=True, reason="Retailer asked on a visit not to be called")
    assert r.status_code == 200 and r.json()["do_not_call"] is True
    assert client.post("/api/text-call/R059").status_code == 403
    listed = client.get("/api/do-not-call").json()["retailers"]
    assert [v["retailer_id"] for v in listed if v["do_not_call"]] == ["R001", "R025", "R059", "R082"]


def test_C3_plan_shows_why_a_retailer_is_on_the_list_and_drops_it_after_unflag(client: TestClient) -> None:
    """Suppressed DO_NOT_CALL rows carry the deciding record; after the unflag R001 is no longer suppressed so."""
    def dnc_rows() -> dict[str, dict]:
        """Suppressed do-not-call rows of the current plan, by retailer.

        Returns:
            Rows keyed by retailer ID.
        """
        windows = client.get("/api/plan").json()["windows"]
        return {s["retailer"]: s for w in windows.values() for s in w["suppressed"] if s["reason"] == "DO_NOT_CALL"}

    assert dnc_rows()["R001"]["dnc"]["source"] == "sheet"
    _allow(client)
    assert "R001" not in dnc_rows()


@pytest.mark.parametrize(("body", "status"), [
    ({"do_not_call": False, "actor": "Asha"}, 422),
    ({"do_not_call": False, "reason": "  ok ", "actor": "Asha"}, 422),
    ({"do_not_call": False, "reason": "x" * 301, "actor": "Asha"}, 422),
    ({"do_not_call": False, "reason": REASON, "actor": "   "}, 422),
    ({"reason": REASON, "actor": "Asha"}, 422),
])
def test_C3_dnc_change_validates_reason_and_actor(client: TestClient, body: dict, status: int) -> None:
    """A missing, too short (after trimming) or too long reason, an empty actor or no decision is refused (422).

    Args:
        client: Test client.
        body: Request body.
        status: Expected status.
    """
    assert client.post("/api/retailers/R001/do-not-call", json=body).status_code == status
    assert client.app.state.live.repo().is_do_not_call("R001")


def test_C3_dnc_change_unknown_retailer_and_cross_origin_are_refused(client: TestClient) -> None:
    """An unknown retailer is 404; a browser request from another site is 403 and changes nothing."""
    r = _allow(client, "R999")
    assert r.status_code == 404 and r.json()["detail"] == {"reason": "unknown_retailer"}
    assert client.get("/api/retailers/R999/do-not-call").status_code == 404
    body = {"do_not_call": False, "reason": REASON, "actor": "Asha"}
    evil = client.post("/api/retailers/R001/do-not-call", json=body, headers={"Origin": "https://evil.example"})
    assert evil.status_code == 403 and client.repo.is_do_not_call("R001")  # type: ignore[attr-defined]
    ok = client.post("/api/retailers/R001/do-not-call", json=body, headers={"Origin": "http://testserver"})
    assert ok.status_code == 200


def test_C3_dnc_change_requires_marico_sign_in(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """With a passcode set, the admin routes answer 401 without the session cookie and work with it."""
    monkeypatch.setenv("CONSOLE_PASSCODE", PASSCODE)
    assert _allow(client).status_code == 401
    assert client.get("/api/do-not-call").status_code == 401
    assert client.get("/api/retailers/R001/do-not-call").status_code == 401
    _login(client)
    assert _allow(client).status_code == 200


def test_C3_unflag_lets_the_phone_ring_and_refreshes_open_consoles(client: TestClient) -> None:
    """R001's phone is refused (403) while listed; after the unflag the console hears the change and can ring it.

    REQ: C-3, E02.
    """
    with client.websocket_connect("/ws/console") as console:
        recv(console)
        with join(client, "R001") as device:
            welcome = recv(device)
            assert welcome["retailer"]["do_not_call"] is True
            device_id = welcome["device_id"]
            assert client.post("/api/live/call", json={"device_id": device_id}).status_code == 403
            assert _allow(client).status_code == 200
            changed = next_event(console, "dnc.changed")
            assert changed["retailer_id"] == "R001" and changed["do_not_call"] is False
            assert next_event(console, "records.changed")["kinds"] == ["DNCUpdate"]
            status = next_event(console, "device.status")
            assert status["device"]["device_id"] == device_id and status["device"]["do_not_call"] is False
            rang = client.post("/api/live/call", json={"device_id": device_id, "override": True})
            assert rang.status_code == 200
