from __future__ import annotations

import argparse
import json
import stat
from pathlib import Path

import pytest

from superagent.cli import main, run_events
from superagent.domain import Mandate, ReportFields, ReportState, Strength
from superagent.router import _render_escalation, _render_report
from superagent.store import Store

PR = "https://github.com/Rhyzome-Limited/marIA/pull/161"


def ticket(store: Store, channel: str = "telegram:83341977", trigger: str = "t1") -> str:
    mandate = Mandate("v1", "fix the login bug", Strength.EXPLICIT, "83341977", "telegram", trigger)
    created, _ = store.create_ticket("fix the login bug", mandate, channel, "", title="[marIA-383] login bug")
    return created.id


def ready(store: Store, ticket_id: str) -> None:
    started = store.create_assignment(ticket_id)
    assert started is not None
    assignment, token = started
    fields = ReportFields(outcome="The login works again.", links=(PR,), next_for_leo="Review and merge PR #161")
    store.add_report(assignment.id, token, ReportState.READY, "PR opened", fields=fields)


def relay(store: Store) -> None:
    store.move_to_outbox(_render_report, _render_escalation)


def outbox_count(store: Store) -> int:
    with store._connect() as connection:
        return int(connection.execute("SELECT COUNT(*) FROM outbox").fetchone()[0])


def reports(store: Store) -> list[dict[str, object]]:
    return [event for event in store.status_events() if event["type"] == "report"]


def test_a_ready_report_appends_one_report_event_with_its_text_and_pr(tmp_path: Path) -> None:
    store = Store(tmp_path / "superagent.db")
    ticket_id = ticket(store)
    ready(store, ticket_id)
    relay(store)
    relay(store)  # a second relay sends nothing new and writes nothing new
    [event] = reports(store)
    with store._connect() as connection:
        queued = "".join(row[0] for row in connection.execute("SELECT text FROM outbox ORDER BY seq"))
    assert event["ticket"] == ticket_id and event["state"] == "ready" and event["channel"] == "telegram:83341977"
    assert event["text"] == queued and event["pr"] == [PR] and event["title"] == "[marIA-383] login bug"
    assert store.status_feed_path == tmp_path / "state" / "superagent-events.jsonl"
    assert stat.S_IMODE(store.status_feed_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(store.status_feed_path.parent.stat().st_mode) == 0o700


def test_a_ticket_with_no_channel_still_reaches_the_feed(tmp_path: Path) -> None:
    store = Store(tmp_path / "superagent.db")
    ticket_id = ticket(store, channel="")
    ready(store, ticket_id)
    relay(store)
    assert outbox_count(store) == 0
    [event] = reports(store)
    assert event["ticket"] == ticket_id and event["state"] == "ready" and event["channel"] == ""


def test_seq_increases_and_survives_a_malformed_line(tmp_path: Path) -> None:
    store = Store(tmp_path / "superagent.db")
    first = store.append_status_event("tk-1", "event", "one")
    store.status_feed_path.open("a").write('{"seq": "x"}\nnot json at all\n')
    second = store.append_status_event("tk-2", "event", "two")
    assert (first["seq"], second["seq"]) == (1, 2)
    assert [event["text"] for event in store.status_events()] == ["one", "two"]
    assert [event["seq"] for event in store.status_events(since_seq=1)] == [2]
    assert [event["ticket"] for event in store.status_events(ticket="tk-1")] == ["tk-1"]
    assert len(store.status_events(limit=1)) == 1


def test_ending_and_cancelling_a_ticket_append_one_event_each(tmp_path: Path) -> None:
    store = Store(tmp_path / "superagent.db")
    ended, cancelled = ticket(store, trigger="t1"), ticket(store, trigger="t2")
    store.end_ticket(ended, failed_outcome="stalled")
    store.end_ticket(ended)  # already ended: no second event
    store.cancel_ticket(cancelled)
    changes = [(e["ticket"], e["state"]) for e in store.status_events() if e["type"] == "event"]
    assert changes == [(ended, "created"), (cancelled, "created"), (ended, "ended"), (cancelled, "cancelled")]


def test_a_final_report_ends_the_ticket_in_the_feed(tmp_path: Path) -> None:
    store = Store(tmp_path / "superagent.db")
    ticket_id = ticket(store)
    ready(store, ticket_id)
    assert [(e["type"], e["state"]) for e in store.status_events()] == [("event", "created"), ("event", "ended")]


def test_cli_events_json_prints_the_feed_and_since_filters(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    store = Store(tmp_path / "superagent.db")
    for text in ("one", "two", "three"):
        store.append_status_event("tk-1", "event", text)
    written = [json.loads(line) for line in store.status_feed_path.read_text().splitlines()]
    assert main(["--home", str(tmp_path), "events", "--json"]) == 0
    assert [json.loads(line) for line in capsys.readouterr().out.splitlines()] == written
    assert main(["--home", str(tmp_path), "events", "--json", "--since", "2"]) == 0
    assert [json.loads(line)["text"] for line in capsys.readouterr().out.splitlines()] == ["three"]
    assert main(["--home", str(tmp_path), "events", "--limit", "1"]) == 0
    [line] = capsys.readouterr().out.splitlines()
    assert line.startswith("#1 ") and " event tk-1 " in line and line.endswith("— one")


def test_follow_prints_an_event_added_in_its_window_then_returns(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    store = Store(tmp_path / "superagent.db")
    store.append_status_event("tk-1", "event", "before")
    now = [0.0]

    def sleep(seconds: float) -> None:
        if now[0] == 0.0:
            store.append_status_event("tk-1", "report", "during", state="ready")
        now[0] += seconds

    args = argparse.Namespace(since=1, ticket="", limit=0, follow=0.3, json=True)
    assert run_events(args, store.status_feed_path, clock=lambda: now[0], sleep=sleep) == 0
    assert [json.loads(line)["text"] for line in capsys.readouterr().out.splitlines()] == ["during"]
    assert now[0] == pytest.approx(0.3)
