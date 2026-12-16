"""The row ledger: one live ticket per work row, a renewable lease, and a cap of 3 failed attempts."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path

import pytest

from superagent import cli
from superagent.domain import Loop, ReportFields, ReportState, TicketStatus, Trigger
from superagent.gate import Rules
from superagent.reporting import WorkerIdentity, submit_report
from superagent.router import Outcome, Router
from superagent.runtime import open_runtime
from superagent.store import (
    _MIGRATIONS,
    _SCHEMA,
    MAX_ROW_ATTEMPTS,
    ROW_LEASE_SECONDS,
    RowRefusedError,
    StaleAssignmentError,
    Store,
)

from .conftest import FakeBackend
from .test_plan_stage import marker_argv, write_home

SHA_A = "a" * 64
SHA_B = "b" * 64


def ingest(router: Router, n: int, row_id: str = "row-1", sha: str = "", force: bool = False) -> tuple[Outcome, str]:
    trigger = Trigger(f"t{n}", "chat", "", "alice", f"task number {n}", "chat:dm", True)
    disposition = router.ingest(
        trigger,
        loop="build-loop",
        row_id=row_id,
        session_id=f"s{n}",
        base_ref="main",
        input_sha256=sha,
        force_same_input=force,
    )
    return disposition.outcome, disposition.ticket_ids[0] if disposition.ticket_ids else disposition.reason


def running(store: Store, backend: FakeBackend, ticket_id: str) -> tuple[str, str]:
    [(assignment, token)] = [(a, t) for tk, a, t in backend.started if tk == ticket_id]
    assert store.get_assignment(assignment).status.value == "running"
    return assignment, token


def fail(store: Store, backend: FakeBackend, ticket_id: str, summary: str = "the tests failed") -> None:
    store.add_report(*running(store, backend, ticket_id), ReportState.FAILED, summary)


def row(store: Store, row_id: str = "row-1") -> dict[str, object]:
    state = store.row_state(row_id)
    assert state is not None
    return state


# 1. An existing store gains the new columns and tables on open.


def test_a_store_from_before_the_row_ledger_gains_its_columns_and_tables(tmp_path: Path) -> None:
    path = tmp_path / "superagent.db"
    old = _MIGRATIONS.index("ALTER TABLE tickets ADD COLUMN row_id TEXT")
    connection = sqlite3.connect(path)
    connection.executescript(_SCHEMA + "DROP TABLE row_state; DROP TABLE lane_usage;")
    for statement in _MIGRATIONS[:old]:
        connection.execute(statement)
    connection.execute(f"PRAGMA user_version = {old}")
    connection.execute(
        "INSERT INTO tickets (id, goal, mandate, channel, status, created_at, trigger_id) VALUES (?,?,?,?,?,?,?)",
        ("tk-old", "a task", json.dumps(MANDATE), "chat:dm", "open", 1.0, "t0"),
    )
    connection.commit()
    connection.close()
    store = Store(path)
    Store(path)  # a second open changes nothing
    ticket = store.get_ticket("tk-old")
    assert (ticket.row_id, ticket.session_id, ticket.base_ref, ticket.input_sha256) == ("", "", "", "")
    with sqlite3.connect(path) as connection:
        tables = {name for (name,) in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        usage = [column[1] for column in connection.execute("PRAGMA table_info(lane_usage)")]
        version = connection.execute("PRAGMA user_version").fetchone()[0]
    connection.close()
    assert {"row_state", "lane_usage"} <= tables
    assert usage[:5] == ["seq", "ts", "ticket", "stage", "engine"] and usage[-1] == "gemini_weekly_delta_pct"
    assert version == len(_MIGRATIONS)


MANDATE = {
    "policy_version": "v1",
    "scope": "a task",
    "strength": "explicit",
    "actor": "alice",
    "source": "chat",
    "trigger_id": "t0",
}


# 2. One live ticket per row, even when two ingests race.


def test_a_second_ingest_for_a_live_row_is_refused_and_opens_no_ticket(router: Router, store: Store) -> None:
    outcome, ticket_id = ingest(router, 1, sha=SHA_A)
    assert outcome is Outcome.DISPATCHED
    ticket = store.get_ticket(ticket_id)
    assert (ticket.row_id, ticket.session_id, ticket.base_ref, ticket.input_sha256) == ("row-1", "s1", "main", SHA_A)
    state = row(store)
    assert state["active_ticket_id"] == ticket_id and state["last_input_sha256"] is None
    assert float(state["lease_until"]) > time.time() + ROW_LEASE_SECONDS - 60  # type: ignore[arg-type]
    outcome, reason = ingest(router, 2)
    assert outcome is Outcome.REFUSED
    assert reason == f"row row-1 is already active as {ticket_id}"
    assert store.ticket_for_trigger("t2") is None
    assert store.assessment_of("t2") == f"refused: {reason}"
    assert ingest(router, 3, row_id="row-2")[0] is Outcome.DISPATCHED  # another row is free


def test_racing_ingests_for_one_row_open_one_ticket(store: Store, rules: Rules, backend: FakeBackend) -> None:
    outcomes: list[Outcome] = []

    def one(n: int) -> None:
        outcomes.append(ingest(Router(Store(store.path), rules, backend), n)[0])

    threads = [threading.Thread(target=one, args=(n,)) for n in range(1, 7)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(outcomes) == sorted([Outcome.DISPATCHED] + [Outcome.REFUSED] * 5)
    assert len(store.list_tickets()) == 1


def test_an_ended_ticket_frees_its_row(router: Router, store: Store) -> None:
    _, first = ingest(router, 1)
    store.end_ticket(first)  # ended outside a report, as the watchdog does
    outcome, second = ingest(router, 2)
    assert outcome is Outcome.DISPATCHED
    assert row(store)["active_ticket_id"] == second and row(store)["attempts"] == 0


def test_an_expired_lease_with_no_running_worker_frees_its_row(router: Router, store: Store) -> None:
    _, first = ingest(router, 1)
    with sqlite3.connect(store.path) as connection:
        connection.execute("UPDATE row_state SET lease_until = 1")
    connection.close()
    assert ingest(router, 2)[0] is Outcome.REFUSED  # its worker still runs
    for assignment in store.running_assignments():
        store.end_assignment(assignment.id)
    outcome, replacement = ingest(router, 3)
    assert outcome is Outcome.DISPATCHED
    # Superseded ticket is ended atomically so watchdog orphan recovery cannot restart it alongside replacement.
    assert store.get_ticket(first).status is TicketStatus.ENDED
    assert store.orphaned_tickets(0.0) == []
    assert store.create_assignment(first) is None
    assert row(store)["active_ticket_id"] == replacement


def test_row_bearing_ingest_on_shared_thread_does_not_pass_through(router: Router, store: Store) -> None:
    t1 = Trigger("th1", "chat", "shared-thread", "alice", "first task", "chat:dm", True)
    d1 = router.ingest(t1, loop="build-loop", row_id="row-1")
    assert d1.outcome is Outcome.DISPATCHED
    t2 = Trigger("th2", "chat", "shared-thread", "alice", "second task", "chat:dm", True)
    d2 = router.ingest(t2, loop="build-loop", row_id="row-1")
    assert d2.outcome is Outcome.REFUSED
    t3 = Trigger("th3", "chat", "shared-thread", "alice", "other row task", "chat:dm", True)
    d3 = router.ingest(t3, loop="build-loop", row_id="row-2")
    assert d3.outcome is Outcome.DISPATCHED
    assert row(store, "row-2")["active_ticket_id"] == d3.ticket_ids[0]


# 3. Progress renews the lease, and a cancel frees the row without counting an attempt.


def test_progress_renews_the_lease_and_cancel_frees_the_row(router: Router, store: Store, backend: FakeBackend) -> None:
    _, ticket_id = ingest(router, 1)
    assignment, token = running(store, backend, ticket_id)
    with sqlite3.connect(store.path) as connection:
        connection.execute("UPDATE row_state SET lease_until = 1")
    connection.close()
    store.add_report(assignment, token, ReportState.PROGRESS, "half way")
    assert float(row(store)["lease_until"]) > time.time() + ROW_LEASE_SECONDS - 60  # type: ignore[arg-type]
    router.cancel(ticket_id, "an operator")
    with pytest.raises(StaleAssignmentError):
        store.add_report(assignment, token, ReportState.FAILED, "late failure after cancel")
    state = row(store)
    assert (state["active_ticket_id"], state["lease_until"], state["attempts"]) == (None, None, 0)
    assert (state["last_outcome"], state["last_ticket_id"]) == ("cancelled", ticket_id)
    assert ingest(router, 2)[0] is Outcome.DISPATCHED


# 4. The same input as a failed attempt is refused, except after a stall or a turn limit, or when forced.


def test_the_same_input_as_a_failed_attempt_is_refused(router: Router, store: Store, backend: FakeBackend) -> None:
    _, first = ingest(router, 1, sha=SHA_A)
    fail(store, backend, first)
    assert (row(store)["attempts"], row(store)["last_outcome"], row(store)["last_input_sha256"]) == (1, "failed", SHA_A)
    outcome, reason = ingest(router, 2, sha=SHA_A)
    assert outcome is Outcome.REFUSED
    assert reason == f"same input as failed attempt 1 ({first}): change the ticket/base or pass --force-same-input"
    outcome, third = ingest(router, 3, sha=SHA_B)
    assert outcome is Outcome.DISPATCHED
    # Until third finishes, last_input_sha256 stays paired with first's failed outcome.
    assert row(store)["last_input_sha256"] == SHA_A
    fail(store, backend, third)
    assert row(store)["last_input_sha256"] == SHA_B


def test_an_expired_second_claim_does_not_mark_its_input_failed(
    router: Router, store: Store, backend: FakeBackend
) -> None:
    _, first = ingest(router, 1, sha=SHA_A)
    fail(store, backend, first)
    _, second = ingest(router, 2, sha=SHA_B)
    for assignment in store.running_assignments():
        store.end_assignment(assignment.id)
    with sqlite3.connect(store.path) as connection:
        connection.execute("UPDATE row_state SET lease_until = 1")
    connection.close()
    assert ingest(router, 3, sha=SHA_A)[0] is Outcome.REFUSED
    assert ingest(router, 4, sha=SHA_B)[0] is Outcome.DISPATCHED


def test_the_same_input_is_forced_through(router: Router, store: Store, backend: FakeBackend) -> None:
    _, first = ingest(router, 1, sha=SHA_A)
    fail(store, backend, first)
    assert ingest(router, 2, sha=SHA_A, force=True)[0] is Outcome.DISPATCHED


def test_cancelling_a_second_attempt_does_not_block_its_input(
    router: Router, store: Store, backend: FakeBackend
) -> None:
    _, first = ingest(router, 1, sha=SHA_A)
    fail(store, backend, first)
    _, second = ingest(router, 2, sha=SHA_B)
    router.cancel(second, "an operator")
    assert ingest(router, 3, sha=SHA_A)[0] is Outcome.REFUSED
    assert ingest(router, 4, sha=SHA_B)[0] is Outcome.DISPATCHED


@pytest.mark.parametrize(
    ("summary", "outcome"),
    [
        ("The worker ran out of turns.", "turn_limit"),
        ("turn_limit hit", "turn_limit"),
        ("oversized_or_stuck", "turn_limit"),
        ("the worker stalled", "stalled"),
        ("The worker ran out of time.", "stalled"),
        ("gate timeout", "stalled"),
    ],
)
def test_a_stall_or_a_turn_limit_may_retry_with_the_same_input(
    router: Router, store: Store, backend: FakeBackend, summary: str, outcome: str
) -> None:
    _, first = ingest(router, 1, sha=SHA_A)
    fail(store, backend, first, summary)
    assert row(store)["last_outcome"] == outcome
    assert ingest(router, 2, sha=SHA_A)[0] is Outcome.DISPATCHED


# 5. Three failed attempts stop the row until row-reset; a ready report resets the count.


def identity(store: Store, backend: FakeBackend, ticket_id: str) -> WorkerIdentity:
    assignment, token = running(store, backend, ticket_id)
    return WorkerIdentity(assignment, token, ticket_id, store.path, 1)


FAILED = ReportFields(outcome="The tests failed.")


def test_three_failed_attempts_stop_the_row(router: Router, store: Store, backend: FakeBackend) -> None:
    tickets = []
    for n in range(1, MAX_ROW_ATTEMPTS + 1):
        _, ticket_id = ingest(router, n, sha=f"{n:064x}")
        tickets.append(ticket_id)
        answer = submit_report(identity(store, backend, ticket_id), ReportState.FAILED, "", fields=FAILED)
        assert answer["row_attempts"] == n
    outcome, reason = ingest(router, 9, sha=SHA_B)
    assert outcome is Outcome.REFUSED
    assert reason == (
        f"row row-1 reached 3 failed attempts (last ticket {tickets[-1]}); run superagent row-reset row-1 after triage"
    )
    assert ingest(router, 10, sha=SHA_B, force=True)[0] is Outcome.REFUSED  # force skips only the same-input rule
    store.reset_row("row-1")
    assert ingest(router, 11, sha=SHA_B)[0] is Outcome.DISPATCHED


def test_a_ready_report_resets_the_attempts(router: Router, store: Store, backend: FakeBackend) -> None:
    _, first = ingest(router, 1, sha=SHA_A)
    fail(store, backend, first)
    _, second = ingest(router, 2, sha=SHA_B)
    answer = submit_report(
        identity(store, backend, second), ReportState.READY, "", fields=ReportFields(outcome="The fix is merged.")
    )
    assert answer["row_attempts"] == 0
    state = row(store)
    assert (state["active_ticket_id"], state["lease_until"], state["attempts"]) == (None, None, 0)
    assert (state["last_outcome"], state["last_ticket_id"]) == ("ready", second)


def test_a_report_on_a_ticket_with_no_row_says_zero_attempts(
    router: Router, store: Store, backend: FakeBackend
) -> None:
    _, ticket_id = ingest(router, 1, row_id="")
    answer = submit_report(identity(store, backend, ticket_id), ReportState.FAILED, "", fields=FAILED)
    assert answer["row_attempts"] == 0
    assert store.row_states() == []


def test_the_row_cli_commands(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    home = write_home(tmp_path, "", json.dumps(marker_argv("ran-worker")))
    base = ["--home", str(home)]
    ingest_args = ["ingest", "--source", "chat", "--thread", "", "--actor", "alice", "--addressed"]
    row_args = ["--loop", "build-loop", "--row-id", "row-1", "--session-id", "s1", "--base-ref", "main"]
    assert cli.main([*base, *ingest_args, "--text", "task one", "--id", "c1", *row_args]) == 0
    first = json.loads(capsys.readouterr().out)
    assert first["outcome"] == "dispatched"
    assert cli.main([*base, *ingest_args, "--text", "task two", "--id", "c2", *row_args, "--force-same-input"]) == 0
    second = json.loads(capsys.readouterr().out)
    assert second == {
        "trigger": "c2",
        "outcome": "refused",
        "reason": f"row row-1 is already active as {first['tickets'][0]}",
        "tickets": [],
    }
    assert cli.main([*base, "row-state", "row-1"]) == 0
    assert json.loads(capsys.readouterr().out)["active_ticket_id"] == first["tickets"][0]
    assert cli.main([*base, "row-state", "nope"]) == 0
    assert json.loads(capsys.readouterr().out) is None
    assert cli.main([*base, "row-reset", "row-1"]) == 1
    assert "still active" in json.loads(capsys.readouterr().err)["error"]
    with pytest.raises(RowRefusedError, match="still active"):
        open_runtime(home).store.reset_row("row-1")
    assert cli.main([*base, "cancel", first["tickets"][0]]) == 0
    capsys.readouterr()
    assert cli.main([*base, "row-reset", "row-1"]) == 0
    assert json.loads(capsys.readouterr().out) == {"row_id": "row-1", "attempts": 0}
    assert cli.main([*base, "row-reset", "row-2"]) == 0  # an unknown row is created
    capsys.readouterr()
    assert cli.main([*base, "row-state"]) == 0
    states = json.loads(capsys.readouterr().out)
    assert [state["row_id"] for state in states] == ["row-2", "row-1"]
    assert {state["last_outcome"] for state in states} == {"reset"}
    assert all(state["active_ticket_id"] is None for state in states)


def test_worker_only_runtime_falls_back_to_claude_assisted_default_loop(tmp_path: Path) -> None:
    home = write_home(tmp_path, "", json.dumps(marker_argv("ran-worker")))
    runtime = open_runtime(home)
    assert runtime.router.default_loop is Loop.CLAUDE_ASSISTED
    disposition = runtime.router.ingest(Trigger("gh1", "chat", "", "alice", "fix bug", "chat:dm", True))
    assert runtime.store.get_ticket(disposition.ticket_ids[0]).loop == Loop.CLAUDE_ASSISTED.value
