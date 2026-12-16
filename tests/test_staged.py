"""The loop staged: its build worker is a script, and its ready report needs an approving verdict for the head
commit of its pull request."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
from dataclasses import asdict
from pathlib import Path

import pytest

from superagent import cli, reporting
from superagent.config import ConfigError, parse_config
from superagent.domain import (
    Assignment,
    AssignmentStatus,
    Loop,
    Mandate,
    RepairAction,
    ReportFields,
    ReportState,
    Strength,
    Ticket,
    TicketStatus,
    Trigger,
    Verdict,
)
from superagent.gate import parse_rules
from superagent.reporting import identity_from_workdir, submit_report
from superagent.router import Router, route_loop
from superagent.runtime import Runtime, open_runtime
from superagent.store import _MIGRATIONS, _SCHEMA, Store
from superagent.watchdog import Judgement, apply_repair
from superagent.worker import IDENTITY_FILENAME, SubprocessBackend, render_brief

from .conftest import RULES, FakeBackend
from .test_plan_stage import (
    PLAN_WORKER,
    ROOT,
    current_workdir,
    marker_argv,
    report,
    request,
    wait_for,
    wait_until,
    write_home,
)

COMMIT = "0123456789abcdef" * 2 + "01234567"
OTHER_COMMIT = "f" * 40
PULL = "https://forge.example/example-org/example-repo/pull/7"
OUTCOME = "The pull request is ready."
STAGED_TOML = '[staged]\nargv = ["builder", "{brief}"]\n'


def head_argv(code: str) -> list[str]:
    """A head command: argv[1] is the link, and code prints or fails."""
    return [sys.executable, "-c", f"import sys, time; link = sys.argv[1]; {code}", "{link}"]


PRINTS_COMMIT = head_argv(f"print('  {COMMIT}\\n' if link == {PULL!r} else 'wrong link')")


# Config.


def test_a_staged_table_parses() -> None:
    config = parse_config(STAGED_TOML + 'head_argv = ["forge", "head", "{link}"]\n')
    assert config.staged_argv == ("builder", "{brief}")
    assert config.staged_head_argv == ("forge", "head", "{link}")
    assert (parse_config("").staged_argv, parse_config("").staged_head_argv) == ((), ())


def test_a_bad_staged_table_is_refused() -> None:
    with pytest.raises(ConfigError, match=r"unknown keys in \[staged\]"):
        parse_config(STAGED_TOML + "model = 'x'\n")
    for bad in ('argv = ["builder"]', "argv = []", 'argv = "builder {brief}"'):
        with pytest.raises(ConfigError, match=r"\[staged\] argv"):
            parse_config(f"[staged]\n{bad}\n")
    for bad in ('head_argv = ["forge"]', 'head_argv = "forge {link}"', "head_argv = []"):
        with pytest.raises(ConfigError, match=r"\[staged\] head_argv"):
            parse_config(STAGED_TOML + f"{bad}\n")


def test_plan_loops_accept_staged() -> None:
    assert parse_config('[plan]\nargv = ["p", "{brief}"]\nloops = ["staged"]\n').plan_loops == ("staged",)


def test_route_loop_keeps_staged_and_its_forced_loop() -> None:
    assert route_loop("staged", "a task") is Loop.STAGED
    assert route_loop("staged", "fix CMPY-12") is Loop.KASTLE_BUILD


# Launch.

MANDATE = Mandate("v1", "a task", Strength.EXPLICIT, "alice", "chat", "t1")


def a_ticket(loop: str, stage: str = "build") -> Ticket:
    return Ticket("tk-1", "a task", MANDATE, "chat:1", TicketStatus.OPEN, loop, stage=stage)


def an_assignment() -> Assignment:
    return Assignment("as-1", "tk-1", 1, AssignmentStatus.RUNNING, None, 0.0)


def backend(tmp_path: Path, staged: bool = True) -> SubprocessBackend:
    return SubprocessBackend(
        marker_argv("ran-worker"),
        tmp_path / "workers",
        plan_argv=marker_argv("ran-plan"),
        staged_argv=marker_argv("ran-staged") if staged else (),
    )


def test_a_staged_build_ticket_starts_the_staged_argv(tmp_path: Path) -> None:
    backend(tmp_path).start(a_ticket("staged"), an_assignment(), "token")
    workdir = tmp_path / "workers" / "tk-1" / "as-1"
    assert wait_for(workdir / "ran-staged") == render_brief(a_ticket("staged"))
    assert not (workdir / "ran-worker").exists()
    identity = json.loads((workdir / IDENTITY_FILENAME).read_text())
    assert (identity["loop"], identity["stage"], identity["ticket"]) == ("staged", "build", "tk-1")
    assert (workdir / "worker.log").is_file()


def test_another_loop_starts_the_worker_argv_and_a_staged_plan_starts_the_plan_argv(tmp_path: Path) -> None:
    backend(tmp_path).start(a_ticket("build-loop"), an_assignment(), "token")
    workdir = tmp_path / "workers" / "tk-1" / "as-1"
    wait_for(workdir / "ran-worker")
    assert not (workdir / "ran-staged").exists()
    backend(tmp_path / "plan").start(a_ticket("staged", "plan"), an_assignment(), "token")
    workdir = tmp_path / "plan" / "workers" / "tk-1" / "as-1"
    wait_for(workdir / "ran-plan")
    assert not (workdir / "ran-staged").exists()


def test_a_staged_ticket_with_no_staged_argv_ends_as_a_failure(tmp_path: Path) -> None:
    runtime = open_runtime(write_home(tmp_path, ""))
    ticket, _ = runtime.store.create_ticket("a task", MANDATE, "chat:1", "", "staged")
    assert runtime.router.start_worker(ticket, end_on_failure=True) is None
    assert runtime.store.get_ticket(ticket.id).status is TicketStatus.ENDED
    [failed] = runtime.store.ticket_reports(ticket.id)
    assert failed.state is ReportState.FAILED
    assert "no [staged] argv is configured" in failed.summary


def staged_home(tmp_path: Path, head: list[str] | None = None, max_running: int = 4) -> Runtime:
    table = f"[staged]\nargv = {json.dumps(marker_argv('ran-staged'))}\n"
    if head is not None:
        table += f"head_argv = {json.dumps(head)}\n"
    worker = f"{json.dumps(marker_argv('ran-worker'))}\nmax_running = {max_running}"
    return open_runtime(write_home(tmp_path, table, worker))


def staged_ticket(runtime: Runtime, n: int = 1) -> tuple[str, Path]:
    ticket_id = request(runtime.router, n, "staged")
    workdir = current_workdir(runtime, ticket_id)
    wait_for(workdir / "ran-staged")
    return ticket_id, workdir


def test_a_watchdog_restart_of_a_staged_ticket_uses_the_staged_argv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = staged_home(tmp_path)
    ticket_id, first = staged_ticket(runtime)
    monkeypatch.setattr(runtime.router.backend, "stop", lambda assignment: None)
    [assignment] = runtime.store.running_assignments()
    judgement = Judgement(Verdict.STUCK, "last 3 reports are identical")
    apply_repair(RepairAction.RESTART, runtime.router, runtime.store.get_ticket(ticket_id), assignment, judgement)
    second = current_workdir(runtime, ticket_id)
    assert second != first
    wait_for(second / "ran-staged")
    assert not (second / "ran-worker").exists()


def test_a_queued_staged_ticket_starts_the_staged_argv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runtime = staged_home(tmp_path, max_running=1)
    first = request(runtime.router, 1, "build-loop")
    wait_for(current_workdir(runtime, first) / "ran-worker")
    second = request(runtime.router, 2, "staged")
    assert runtime.store.get_ticket(second).status is TicketStatus.QUEUED
    assert report(monkeypatch, current_workdir(runtime, first), "--state", "dropped") == 0
    runtime.router.start_queued()
    workdir = current_workdir(runtime, second)
    wait_for(workdir / "ran-staged")
    assert not (workdir / "ran-worker").exists()


# Ingest.


def ingest(home: Path, *extra: str, text: str = "please tidy the readme") -> int:
    return cli.main(
        ["--home", str(home), "ingest", "--source", "chat", "--thread", "chat:dm", "--actor", "alice"]
        + ["--text", text, "--addressed", *extra]
    )


def test_ingest_with_loop_staged_opens_a_staged_ticket(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    runtime = staged_home(tmp_path)
    assert ingest(runtime.home, "--loop", "staged") == 0
    [ticket_id] = json.loads(capsys.readouterr().out)["tickets"]
    assert runtime.store.get_ticket(ticket_id).loop == "staged"
    wait_for(current_workdir(runtime, ticket_id) / "ran-staged")


def test_ingest_without_loop_defaults_to_staged(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    runtime = staged_home(tmp_path)
    assert ingest(runtime.home) == 0
    [ticket_id] = json.loads(capsys.readouterr().out)["tickets"]
    assert runtime.store.get_ticket(ticket_id).loop == "staged"
    wait_for(current_workdir(runtime, ticket_id) / "ran-staged")


def test_ingest_with_loop_staged_still_runs_the_forced_loop(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    loops = []
    for index, goal in enumerate(
        ("please fix CMPY-12", "please tidy the readme of kastle-mobile", "please tidy the readme")
    ):
        (home := tmp_path / str(index)).mkdir()  # its own home: a second ingest on one thread is a follow-up
        runtime = staged_home(home)
        assert ingest(runtime.home, "--loop", "staged", text=goal) == 0
        [ticket_id] = json.loads(capsys.readouterr().out)["tickets"]
        loops.append(runtime.store.get_ticket(ticket_id).loop)
    assert loops == ["kastle-build-loop", "kastle-build-loop", "staged"]


@pytest.mark.parametrize("goal", ["please fix CMPY-12", "please tidy the readme of kastle-mobile"])
def test_ingest_without_loop_keeps_the_forced_loop(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], goal: str
) -> None:
    runtime = staged_home(tmp_path)
    assert ingest(runtime.home, text=goal) == 0
    [ticket_id] = json.loads(capsys.readouterr().out)["tickets"]
    assert runtime.store.get_ticket(ticket_id).loop == "kastle-build-loop"


def table_counts(store: Store) -> list[int]:
    with sqlite3.connect(store.path) as connection:
        counts = [connection.execute(f"SELECT COUNT(*) FROM {name}").fetchone()[0] for name in ("triggers", "tickets")]
    connection.close()
    return counts


def test_the_router_refuses_an_unknown_loop_before_any_write(store: Store) -> None:
    backend = FakeBackend()
    router = Router(store, parse_rules(RULES), backend)
    trigger = Trigger("t1", "chat", "", "alice", "please tidy the readme", "chat:dm", True)
    with pytest.raises(ValueError, match="no-such-loop"):
        router.ingest(trigger, loop="no-such-loop")
    assert table_counts(store) == [0, 0]
    assert backend.started == []


def test_ingest_with_an_unknown_loop_writes_nothing(tmp_path: Path) -> None:
    runtime = staged_home(tmp_path)
    with pytest.raises(SystemExit) as exit_info:
        ingest(runtime.home, "--loop", "no-such-loop")
    assert exit_info.value.code == 2
    assert table_counts(runtime.store) == [0, 0]


# Report.


def verdict_file(workdir: Path, ticket_id: str, name: str = "verdict.json", **changes: object) -> Path:
    data: dict[str, object] = {
        "ticket": ticket_id,
        "commit": COMMIT,
        "verdict": "approve",
        "gate": {"exit": 0, "commit": COMMIT},
        "findings": [{"severity": "minor", "text": "a typo"}],
    }
    data.update(changes)
    path = workdir / name
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def ready(monkeypatch: pytest.MonkeyPatch, workdir: Path, *extra: str, links: tuple[str, ...] = (PULL,)) -> int:
    link_args = [arg for link in links for arg in ("--links", link)]
    return report(monkeypatch, workdir, "--state", "ready", "--outcome", OUTCOME, *link_args, *extra)


def style_refusals(runtime: Runtime) -> list[int]:
    with sqlite3.connect(runtime.store.path) as connection:
        rows = connection.execute("SELECT style_refusals FROM assignments ORDER BY started_at").fetchall()
    connection.close()
    return [row[0] for row in rows]


def assert_nothing_changed(runtime: Runtime, ticket_id: str, workdir: Path) -> None:
    ticket = runtime.store.get_ticket(ticket_id)
    assert (ticket.status, ticket.verdict_path, ticket.verdict_sha256, ticket.verdict_commit) == (
        TicketStatus.OPEN,
        "",
        "",
        "",
    )
    assert current_workdir(runtime, ticket_id) == workdir
    assert runtime.store.ticket_reports(ticket_id) == []
    assert all(count == 0 for count in style_refusals(runtime))


def refused(
    runtime: Runtime,
    ticket_id: str,
    workdir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    *extra: str,
    links: tuple[str, ...] = (PULL,),
) -> str:
    before = db_dump(runtime)
    assert ready(monkeypatch, workdir, *extra, links=links) == 1
    error = json.loads(capsys.readouterr().err)["error"]
    assert error.endswith("report refused")
    assert_nothing_changed(runtime, ticket_id, workdir)
    assert db_dump(runtime) == before  # no row anywhere changed: the refusal comes before every write
    return str(error)


def db_dump(runtime: Runtime) -> list[str]:
    connection = sqlite3.connect(runtime.store.path)
    try:
        return list(connection.iterdump())
    finally:
        connection.close()


def test_a_ready_report_with_no_verdict_is_refused_and_changes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    runtime = staged_home(tmp_path)
    ticket_id, workdir = staged_ticket(runtime)
    assert "--verdict" in refused(runtime, ticket_id, workdir, monkeypatch, capsys)
    # The superagent_report tool shares submit_report, so it is refused the same way.
    with pytest.raises(ValueError, match="--verdict"):
        submit_report(identity_from_workdir(workdir), ReportState.READY, "", fields=ReportFields(outcome=OUTCOME))
    assert_nothing_changed(runtime, ticket_id, workdir)


def test_an_identity_naming_another_ticket_is_refused_and_changes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    runtime = staged_home(tmp_path)
    ticket_id, workdir = staged_ticket(runtime)
    other_id = request(runtime.router, 2, "claude-assisted-loop")  # a ticket on another loop, so no verdict rule
    assert runtime.store.get_ticket(other_id).loop != Loop.STAGED
    data = json.loads((workdir / IDENTITY_FILENAME).read_text(encoding="utf-8"))
    forged = runtime.home / "workers" / other_id / workdir.name
    forged.mkdir(parents=True)
    (forged / IDENTITY_FILENAME).write_text(json.dumps({**data, "ticket": other_id}), encoding="utf-8")
    before = db_dump(runtime)
    assert ready(monkeypatch, forged) == 1
    error = json.loads(capsys.readouterr().err)["error"]
    assert error == f"the identity names ticket {other_id}, but the assignment is of {ticket_id}, report refused"
    assert_nothing_changed(runtime, ticket_id, workdir)
    assert db_dump(runtime) == before


def test_an_identity_naming_its_own_ticket_reports_normally(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    runtime = staged_home(tmp_path)
    ticket_id, workdir = staged_ticket(runtime)
    assert report(monkeypatch, workdir, "--state", "progress", "--outcome", "The build is halfway.") == 0
    assert json.loads(capsys.readouterr().out)["reported"] == "progress"
    assert [r.state for r in runtime.store.ticket_reports(ticket_id)] == [ReportState.PROGRESS]


def test_an_unusable_verdict_file_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    runtime = staged_home(tmp_path)
    ticket_id, workdir = staged_ticket(runtime)
    (workdir / "list.json").write_text("[1, 2]", encoding="utf-8")
    (workdir / "broken.json").write_text("{", encoding="utf-8")
    # A bare nested list: refused as "JSON object" whether json.loads recurses out or parses it.
    (workdir / "deep.json").write_text("[" * 100_000 + "]" * 100_000, encoding="utf-8")
    for name, rule in (
        ("missing.json", "cannot read"),
        ("list.json", "JSON object"),
        ("broken.json", "JSON object"),
        ("deep.json", "JSON object"),
    ):
        assert rule in refused(runtime, ticket_id, workdir, monkeypatch, capsys, "--verdict", name)


@pytest.mark.parametrize(
    ("changes", "rule"),
    [
        ({"ticket": "tk-other"}, "ticket"),
        ({"commit": COMMIT[:12]}, "40 lowercase hex"),
        ({"commit": COMMIT.upper()}, "40 lowercase hex"),
        ({"verdict": "rework"}, "approve"),
        ({"gate": {"exit": 1, "commit": COMMIT}}, "exit 0"),
        ({"gate": {"exit": False, "commit": COMMIT}}, "exit 0"),
        ({"gate": {"exit": True, "commit": COMMIT}}, "exit 0"),
        ({"gate": {"exit": "0", "commit": COMMIT}}, "exit 0"),
        ({"gate": {"exit": 0, "commit": OTHER_COMMIT}}, "gate commit"),
        ({"gate": "passed"}, "exit 0"),
        ({"findings": [{"severity": "blocking", "text": "no tests"}]}, "blocking"),
        ({"findings": "none"}, "findings"),
    ],
)
def test_each_rule_of_the_verdict_refuses_the_report(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    changes: dict[str, object],
    rule: str,
) -> None:
    runtime = staged_home(tmp_path)
    ticket_id, workdir = staged_ticket(runtime)
    path = verdict_file(workdir, ticket_id, **changes)
    error = refused(runtime, ticket_id, workdir, monkeypatch, capsys, "--verdict", str(path))
    assert rule in error
    assert error.count(". ") == 0  # one sentence


def test_a_wrong_plan_sha256_is_refused_and_the_right_one_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    runtime = staged_home(tmp_path)
    ticket_id, workdir = staged_ticket(runtime)
    with sqlite3.connect(runtime.store.path) as connection:
        connection.execute("UPDATE tickets SET plan_sha256 = ? WHERE id = ?", ("ab" * 32, ticket_id))
    connection.close()
    for plan in ({}, {"plan_sha256": "cd" * 32}):
        path = verdict_file(workdir, ticket_id, **plan)
        assert "plan_sha256" in refused(runtime, ticket_id, workdir, monkeypatch, capsys, "--verdict", str(path))
    path = verdict_file(workdir, ticket_id, plan_sha256="ab" * 32)
    assert ready(monkeypatch, workdir, "--verdict", str(path)) == 0


def test_a_gate_exit_of_zero_as_a_float_is_accepted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runtime = staged_home(tmp_path)
    ticket_id, workdir = staged_ticket(runtime)
    path = verdict_file(workdir, ticket_id, gate={"exit": 0.0, "commit": COMMIT})
    assert ready(monkeypatch, workdir, "--verdict", str(path)) == 0
    assert runtime.store.get_ticket(ticket_id).verdict_commit == COMMIT


def test_the_verdict_refusal_comes_before_the_style_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    runtime = staged_home(tmp_path)
    ticket_id, workdir = staged_ticket(runtime)
    long_outcome = " ".join(["word"] * 40)  # over the outcome limit, so the style check alone would refuse it
    before = db_dump(runtime)
    assert report(monkeypatch, workdir, "--state", "ready", "--outcome", long_outcome, "--links", PULL) == 1
    error = json.loads(capsys.readouterr().err)["error"]
    assert "--verdict" in error
    assert style_refusals(runtime) == [0]
    assert_nothing_changed(runtime, ticket_id, workdir)
    assert db_dump(runtime) == before


def test_the_style_check_refuses_the_same_outcome_once_the_verdict_passes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    runtime = staged_home(tmp_path, PRINTS_COMMIT)
    ticket_id, workdir = staged_ticket(runtime)
    long_outcome = " ".join(["word"] * 40)
    path = verdict_file(workdir, ticket_id)
    args = ["--state", "ready", "--outcome", long_outcome, "--links", PULL, "--verdict", str(path)]
    assert report(monkeypatch, workdir, *args) == 1
    error = json.loads(capsys.readouterr().err)["error"]
    assert "--verdict" not in error and "words; the limit is" in error  # past the verdict, stopped by style
    assert style_refusals(runtime) == [1]
    ticket = runtime.store.get_ticket(ticket_id)
    assert (ticket.status, ticket.verdict_commit) == (TicketStatus.OPEN, "")
    assert runtime.store.ticket_reports(ticket_id) == []


def test_verdict_on_a_staged_ticket_in_stage_plan_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    plan = f'[plan]\nargv = {json.dumps(marker_argv("ran-plan"))}\nloops = ["staged"]\n\n'
    staged = f"[staged]\nargv = {json.dumps(marker_argv('ran-staged'))}\n"
    runtime = open_runtime(write_home(tmp_path, plan + staged, json.dumps(marker_argv("ran-worker"))))
    ticket_id = request(runtime.router, 1, "staged")
    workdir = current_workdir(runtime, ticket_id)
    wait_for(workdir / "ran-plan")
    (workdir / "plan.md").write_text("# Plan\n", encoding="utf-8")
    path = verdict_file(workdir, ticket_id)
    before = db_dump(runtime)
    args = ["--state", "ready", "--outcome", OUTCOME, "--plan", "plan.md", "--verdict", str(path)]
    assert report(monkeypatch, workdir, *args) == 1
    assert "--verdict goes only with" in capsys.readouterr().err
    ticket = runtime.store.get_ticket(ticket_id)
    assert (ticket.stage, ticket.plan_path, ticket.verdict_commit) == ("plan", "", "")
    assert db_dump(runtime) == before


def test_the_head_timeout_is_30_seconds() -> None:
    assert reporting.HEAD_TIMEOUT_SECONDS == 30


def test_a_ready_report_with_no_link_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    runtime = staged_home(tmp_path)
    ticket_id, workdir = staged_ticket(runtime)
    path = verdict_file(workdir, ticket_id)
    assert "link" in refused(runtime, ticket_id, workdir, monkeypatch, capsys, "--verdict", str(path), links=())


@pytest.mark.parametrize(
    ("head", "rule"),
    [
        (head_argv(f"print({OTHER_COMMIT!r})"), "printed"),
        (head_argv("sys.exit(1)"), "exited 1"),
        (head_argv("time.sleep(10)"), "seconds"),
        (["/no/such/head-command", "{link}"], "could not run"),
    ],
)
def test_a_head_argv_that_does_not_confirm_the_commit_refuses_the_report(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    head: list[str],
    rule: str,
) -> None:
    monkeypatch.setattr(reporting, "HEAD_TIMEOUT_SECONDS", 1)
    runtime = staged_home(tmp_path, head)
    ticket_id, workdir = staged_ticket(runtime)
    path = verdict_file(workdir, ticket_id)
    error = refused(runtime, ticket_id, workdir, monkeypatch, capsys, "--verdict", str(path))
    assert "head_argv" in error and rule in error


def test_a_good_verdict_is_accepted_ends_the_ticket_and_is_stored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    runtime = staged_home(tmp_path, PRINTS_COMMIT)
    ticket_id, workdir = staged_ticket(runtime)
    path = verdict_file(workdir, ticket_id)
    assert ready(monkeypatch, workdir, "--verdict", "verdict.json", links=(PULL, "https://example.com/ci/1")) == 0
    assert json.loads(capsys.readouterr().out)["reported"] == "ready"
    ticket = runtime.store.get_ticket(ticket_id)
    assert ticket.status is TicketStatus.ENDED
    assert ticket.verdict_path == str(path.resolve())
    assert ticket.verdict_sha256 == hashlib.sha256(path.read_bytes()).hexdigest()
    assert ticket.verdict_commit == COMMIT
    assert [r.state for r in runtime.store.ticket_reports(ticket_id)] == [ReportState.READY]
    assert runtime.router.status() == []  # ended
    assert COMMIT in runtime.router.details(ticket_id)


def test_status_shows_the_verdict_commit_of_a_live_ticket(store: Store) -> None:
    router = Router(store, parse_rules(RULES), FakeBackend())
    ticket, _ = store.create_ticket("a task", MANDATE, "chat:1", "", "staged")
    assert "verdict_commit" not in router.status()[0]
    with sqlite3.connect(store.path) as connection:
        connection.execute("UPDATE tickets SET verdict_commit = ? WHERE id = ?", (COMMIT, ticket.id))
    connection.close()
    assert router.status()[0]["verdict_commit"] == COMMIT


def test_verdict_on_another_loop_or_state_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    runtime = staged_home(tmp_path)
    ticket_id = request(runtime.router, 1, "claude-assisted-loop")
    workdir = current_workdir(runtime, ticket_id)
    path = verdict_file(workdir, ticket_id)
    error = refused(runtime, ticket_id, workdir, monkeypatch, capsys, "--verdict", str(path))
    assert "--verdict goes only with" in error
    staged_id, staged_dir = staged_ticket(runtime, 2)
    path = verdict_file(staged_dir, staged_id)
    assert report(monkeypatch, staged_dir, "--state", "progress", "--outcome", OUTCOME, "--verdict", str(path)) == 1
    assert "--verdict goes only with" in capsys.readouterr().err
    assert_nothing_changed(runtime, staged_id, staged_dir)


@pytest.mark.parametrize("state", ["progress", "blocked", "failed", "dropped"])
def test_a_staged_ticket_needs_no_verdict_for_any_other_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    runtime = staged_home(tmp_path)
    ticket_id, workdir = staged_ticket(runtime)
    question = ["--question", "Which branch should it use?"] if state == "blocked" else []
    assert report(monkeypatch, workdir, "--state", state, "--outcome", "It stopped early.", *question) == 0
    assert [r.state.value for r in runtime.store.ticket_reports(ticket_id)] == [state]


# Store.

SCHEMA_VERSION_BEFORE_VERDICT = 15


def test_the_verdict_columns_follow_schema_version_15() -> None:
    assert _MIGRATIONS[SCHEMA_VERSION_BEFORE_VERDICT : SCHEMA_VERSION_BEFORE_VERDICT + 3] == (
        "ALTER TABLE tickets ADD COLUMN verdict_path TEXT",
        "ALTER TABLE tickets ADD COLUMN verdict_sha256 TEXT",
        "ALTER TABLE tickets ADD COLUMN verdict_commit TEXT",
    )


def test_a_store_at_the_old_schema_migrates_and_keeps_its_tickets(tmp_path: Path) -> None:
    path = tmp_path / "superagent.db"
    with sqlite3.connect(path) as connection:
        connection.executescript(_SCHEMA)
        for statement in _MIGRATIONS[:SCHEMA_VERSION_BEFORE_VERDICT]:
            connection.execute(statement)
        connection.execute(
            "INSERT INTO tickets (id, goal, mandate, channel, status, created_at, trigger_id, loop, plan_sha256) "
            "VALUES ('tk-old', 'g', ?, 'chat:1', 'open', 0, 't0', 'build-loop', 'ab')",
            (json.dumps(asdict(MANDATE)),),
        )
        connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION_BEFORE_VERDICT}")
    connection.close()
    old = Store(path).get_ticket("tk-old")
    assert (old.loop, old.plan_sha256, old.stage) == ("build-loop", "ab", "build")
    assert (old.verdict_path, old.verdict_sha256, old.verdict_commit) == ("", "", "")
    assert sqlite3.connect(path).execute("PRAGMA user_version").fetchone()[0] == len(_MIGRATIONS)


# End to end: plan stage, approved plan, staged build, ready with a verdict, as real processes.

STAGED_WORKER = """
import json, sys
from pathlib import Path
sys.path.insert(0, {root!r})
from superagent import cli
from superagent.reporting import identity_from_workdir
identity = identity_from_workdir(Path.cwd())
_, _, section = Path(sys.argv[1]).read_text(encoding="utf-8").partition("## Approved plan\\n")
digest = section.splitlines()[1].removeprefix("sha256: ")
commit = {commit!r}
Path("verdict.json").write_text(json.dumps({{
    "ticket": identity.ticket_id, "commit": commit, "verdict": "approve", "plan_sha256": digest,
    "gate": {{"exit": 0, "commit": commit}}, "findings": [],
}}), encoding="utf-8")
code = cli.main(["report", "--state", "ready", "--outcome", "The pull request is ready.",
                 "--links", {pull!r}, "--verdict", "verdict.json"])
Path("exit-code").write_text(str(code), encoding="utf-8")
"""


def test_a_scripted_plan_then_a_staged_build_ends_ready_with_a_verdict(tmp_path: Path) -> None:
    plan_script, staged_script = tmp_path / "plan.py", tmp_path / "staged.py"
    plan_script.write_text(PLAN_WORKER.format(root=str(ROOT)), encoding="utf-8")
    staged_script.write_text(STAGED_WORKER.format(root=str(ROOT), commit=COMMIT, pull=PULL), encoding="utf-8")
    tables = (
        f'[plan]\nargv = {json.dumps([sys.executable, str(plan_script), "{brief}"])}\nloops = ["staged"]\n\n'
        f"[staged]\nargv = {json.dumps([sys.executable, str(staged_script), '{brief}'])}\n"
        f"head_argv = {json.dumps(PRINTS_COMMIT)}\n"
    )
    runtime = open_runtime(write_home(tmp_path, tables, json.dumps(marker_argv("ran-worker"))))
    home = runtime.home
    (home / "release-plan").touch()
    ticket_id = request(runtime.router, 1, "staged")
    assert runtime.store.get_ticket(ticket_id).stage == "plan"
    wait_until(lambda: runtime.store.get_ticket(ticket_id).status is TicketStatus.ENDED)
    ticket = runtime.store.get_ticket(ticket_id)
    assert (ticket.loop, ticket.stage, ticket.verdict_commit) == ("staged", "build", COMMIT)
    assert [r.state for r in runtime.store.ticket_reports(ticket_id)] == [
        ReportState.PROGRESS,
        ReportState.READY,
        ReportState.READY,
    ]
    [build_dir] = [d for d in (home / "workers" / ticket_id).iterdir() if (d / "verdict.json").is_file()]
    exit_code = build_dir / "exit-code"
    # The worker ends the ticket inside its report and writes exit-code after, so wait for the whole file.
    wait_until(lambda: exit_code.is_file() and exit_code.read_text(encoding="utf-8") != "")
    assert exit_code.read_text(encoding="utf-8") == "0"
    assert not (build_dir / "ran-worker").exists()
    assert ticket.verdict_path == str((build_dir / "verdict.json").resolve())
