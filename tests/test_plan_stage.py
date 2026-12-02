"""The plan stage: a separate plan worker runs first, and the build starts only from an approved plan."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path

import pytest

from superagent import cli
from superagent.config import ConfigError, parse_config
from superagent.domain import (
    Assignment,
    AssignmentStatus,
    Check,
    Mandate,
    RepairAction,
    Report,
    ReportFields,
    ReportState,
    Strength,
    Ticket,
    TicketStatus,
    Trigger,
    Verdict,
)
from superagent.gate import Rules
from superagent.reporting import identity_from_workdir, submit_report
from superagent.router import Outcome, Router
from superagent.runtime import Runtime, open_runtime
from superagent.store import _MIGRATIONS, _SCHEMA, Store
from superagent.watchdog import Judgement, WatchdogPolicy, apply_repair, check_once
from superagent.worker import (
    IDENTITY_FILENAME,
    SubprocessBackend,
    render_brief,
    render_plan_brief,
    write_identity,
)

from .conftest import FakeBackend

PLAN_TOML = '[plan]\nargv = ["planner", "{brief}"]\n'


# Step 1: config.


def test_a_plan_table_parses() -> None:
    config = parse_config(PLAN_TOML + 'loops = ["claude-assisted-loop", "build-loop"]\n')
    assert config.plan_argv == ("planner", "{brief}")
    assert config.plan_loops == ("claude-assisted-loop", "build-loop")


def test_plan_loops_default_to_claude_assisted() -> None:
    assert parse_config(PLAN_TOML).plan_loops == ("claude-assisted-loop",)


def test_no_plan_table_gives_no_plan_argv() -> None:
    config = parse_config("")
    assert config.plan_argv == ()


def test_an_unknown_plan_key_is_refused() -> None:
    with pytest.raises(ConfigError, match=r"unknown keys in \[plan\]"):
        parse_config(PLAN_TOML + "model = 'x'\n")


def test_a_plan_argv_without_brief_is_refused() -> None:
    for bad in ('argv = ["planner"]', "argv = []", 'argv = "planner {brief}"', 'argv = ["planner", 3, "{brief}"]'):
        with pytest.raises(ConfigError, match=r"\[plan\] argv"):
            parse_config(f"[plan]\n{bad}\n")


def test_a_bad_plan_loop_is_refused() -> None:
    for bad in ('["no-such-loop"]', '"claude-assisted-loop"', "[1]"):
        with pytest.raises(ConfigError, match=r"\[plan\] loops"):
            parse_config(PLAN_TOML + f"loops = {bad}\n")


# Step 2: the migration and the stage column.

SCHEMA_VERSION_BEFORE_PLAN = 12
MANDATE = Mandate("v1", "a task", Strength.EXPLICIT, "alice", "chat", "t1")


def test_the_stage_column_is_the_last_migration() -> None:
    assert len(_MIGRATIONS) == SCHEMA_VERSION_BEFORE_PLAN + 6
    assert _MIGRATIONS[SCHEMA_VERSION_BEFORE_PLAN : SCHEMA_VERSION_BEFORE_PLAN + 3] == (
        "ALTER TABLE tickets ADD COLUMN plan_path TEXT",
        "ALTER TABLE tickets ADD COLUMN plan_sha256 TEXT",
        "ALTER TABLE tickets ADD COLUMN stage TEXT NOT NULL DEFAULT 'build'",
    )
    # The verdict columns of the loop staged come after them.
    assert _MIGRATIONS[-3:] == (
        "ALTER TABLE tickets ADD COLUMN verdict_path TEXT",
        "ALTER TABLE tickets ADD COLUMN verdict_sha256 TEXT",
        "ALTER TABLE tickets ADD COLUMN verdict_commit TEXT",
    )


def test_the_migration_keeps_old_tickets_in_stage_build(tmp_path: Path) -> None:
    path = tmp_path / "superagent.db"
    with sqlite3.connect(path) as connection:
        connection.executescript(_SCHEMA)
        for statement in _MIGRATIONS[:SCHEMA_VERSION_BEFORE_PLAN]:
            connection.execute(statement)
        connection.execute(
            "INSERT INTO tickets (id, goal, mandate, channel, status, created_at, trigger_id) "
            "VALUES ('tk-old', 'g', ?, 'chat:1', 'open', 0, 't0')",
            (json.dumps(asdict(MANDATE)),),
        )
        connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION_BEFORE_PLAN}")
    connection.close()
    old = Store(path).get_ticket("tk-old")
    assert (old.stage, old.plan_path, old.plan_sha256) == ("build", "", "")
    columns = {row[1] for row in sqlite3.connect(path).execute("PRAGMA table_info(tickets)")}
    assert {"stage", "plan_path", "plan_sha256"} <= columns
    assert sqlite3.connect(path).execute("PRAGMA user_version").fetchone()[0] == len(_MIGRATIONS)


def test_a_reset_version_keeps_tickets_and_their_stage(tmp_path: Path) -> None:
    path = tmp_path / "superagent.db"
    store = Store(path)
    built, _ = store.create_ticket("old work", MANDATE, "chat:1", "")
    planned, _ = store.create_ticket("new work", replace(MANDATE, trigger_id="t2"), "chat:1", "", stage="plan")
    with sqlite3.connect(path) as connection:
        connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION_BEFORE_PLAN}")
    connection.close()
    reopened = Store(path)
    assert reopened.get_ticket(built.id).stage == "build"
    assert (planned.stage, reopened.get_ticket(planned.id).stage) == ("plan", "plan")


# Step 3: a new ticket starts in stage plan only when its loop is in [plan] loops.

PLAN_LOOPS = frozenset({"claude-assisted-loop"})


@dataclass
class StageBackend(FakeBackend):
    stages: list[str] = field(default_factory=list)

    def start(self, ticket: Ticket, assignment: Assignment, token: str, context: str = "") -> int:
        self.stages.append(ticket.stage)
        return super().start(ticket, assignment, token, context)


def request(router: Router, n: int, loop: str = "claude-assisted-loop", text: str = "") -> str:
    """One person asks, the gate admits it, the router dispatches it. Returns the ticket id."""
    words = text or f"task number {n}"
    trigger = Trigger(f"t{n}", "chat", "", "alice", words, "chat:dm", True)
    assert router.ingest(trigger, auto_dispatch=False).outcome is Outcome.ADMITTED
    router.store.take_admitted("chat", "alice", words, 600)
    return router.dispatch(f"t{n}", words, loop).id


def test_a_ticket_whose_loop_is_in_plan_loops_starts_in_stage_plan(store: Store, rules: Rules) -> None:
    backend = StageBackend()
    router = Router(store, rules, backend, plan_loops=PLAN_LOOPS)
    ticket = request(router, 1)
    assert store.get_ticket(ticket).stage == "plan"
    assert backend.stages == ["plan"]


def test_a_ticket_whose_loop_is_not_in_plan_loops_starts_in_stage_build(store: Store, rules: Rules) -> None:
    backend = StageBackend()
    router = Router(store, rules, backend, plan_loops=PLAN_LOOPS)
    ticket = request(router, 1, "build-loop")
    assert store.get_ticket(ticket).stage == "build"
    assert backend.stages == ["build"]


def test_with_no_plan_loops_every_ticket_starts_in_stage_build(store: Store, rules: Rules) -> None:
    backend = StageBackend()
    router = Router(store, rules, backend)
    ticket = request(router, 1)
    assert store.get_ticket(ticket).stage == "build"
    assert backend.stages == ["build"]


def test_a_start_reads_the_stage_from_the_store_not_from_a_stale_ticket(store: Store, rules: Rules) -> None:
    backend = StageBackend()
    router = Router(store, rules, backend, plan_loops=PLAN_LOOPS)
    ticket_id = request(router, 1)
    stale = store.get_ticket(ticket_id)
    with sqlite3.connect(store.path) as connection:
        connection.execute("UPDATE tickets SET stage = 'build' WHERE id = ?", (ticket_id,))
    connection.close()
    router.start_worker(stale)
    assert backend.stages == ["plan", "build"]


def write_home(tmp_path: Path, plan: str, worker_argv: str = '["worker", "{brief}"]') -> Path:
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    (home / "superagent.toml").write_text(
        f'[sources.chat]\npolicy = "explicit_only"\nallow = ["alice"]\n\n[worker]\nargv = {worker_argv}\n\n{plan}',
        encoding="utf-8",
    )
    return home


def test_the_runtime_turns_the_plan_stage_on_only_with_a_plan_argv(tmp_path: Path) -> None:
    runtime = open_runtime(write_home(tmp_path, PLAN_TOML))
    assert runtime.router.plan_loops == PLAN_LOOPS
    assert runtime.router.backend.plan_argv == ["planner", "{brief}"]  # type: ignore[attr-defined]
    runtime = open_runtime(write_home(tmp_path, '[plan]\nloops = ["build-loop"]\n'))
    assert runtime.router.plan_loops == frozenset()
    runtime = open_runtime(write_home(tmp_path, ""))
    assert runtime.router.plan_loops == frozenset()


# Step 4: the plan assignment runs [plan] argv with the plan brief, and its identity names the stage.

GOAL = "Add a --dry-run flag to the deploy script.\n  Keep   the spacing."


def a_ticket(stage: str, loop: str = "claude-assisted-loop") -> Ticket:
    return Ticket("tk-1", GOAL, MANDATE, "chat:1", TicketStatus.OPEN, loop, stage=stage)


def an_assignment() -> Assignment:
    return Assignment("as-1", "tk-1", 1, AssignmentStatus.RUNNING, None, 0.0)


def test_the_plan_brief_holds_the_task_unchanged_the_rules_and_the_earlier_block() -> None:
    brief = render_plan_brief(a_ticket("plan"), "the last worker asked: which flag name?")
    assert f"## Task\n{GOAL}\n" in brief
    assert "- Write a plan and a mandate for this task" in brief
    assert "- Report through the report command" in brief and "--plan" in brief
    assert "- Change no file of the repository." in brief
    assert brief.endswith("## Earlier on this task\nthe last worker asked: which flag name?\n")
    assert "Earlier on this task" not in render_plan_brief(a_ticket("plan"))


def test_the_identity_names_the_stage_only_when_one_is_given(tmp_path: Path) -> None:
    write_identity(tmp_path, "tk-1", "as-1", "secret", 1, "claude-assisted-loop", "/sa/home", stage="plan")
    assert json.loads((tmp_path / IDENTITY_FILENAME).read_text())["stage"] == "plan"
    write_identity(tmp_path, "tk-1", "as-1", "secret", 1, "claude-assisted-loop", "/sa/home")
    assert "stage" not in json.loads((tmp_path / IDENTITY_FILENAME).read_text())


def marker_argv(name: str) -> list[str]:
    """A worker that writes its name and the brief it got to a marker file in its own directory."""
    code = f"import pathlib, sys; pathlib.Path({name!r}).write_text(pathlib.Path(sys.argv[1]).read_text())"
    return [sys.executable, "-c", code, "{brief}"]


def wait_for(path: Path, timeout: float = 30) -> str:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if path.is_file() and (text := path.read_text(encoding="utf-8")):
            return text
        time.sleep(0.02)
    raise AssertionError(f"{path} never appeared")


def test_a_plan_ticket_starts_the_plan_argv_not_the_worker_argv(tmp_path: Path) -> None:
    backend = SubprocessBackend(marker_argv("ran-worker"), tmp_path / "workers", plan_argv=marker_argv("ran-plan"))
    backend.start(a_ticket("plan"), an_assignment(), "token")
    workdir = tmp_path / "workers" / "tk-1" / "as-1"
    assert wait_for(workdir / "ran-plan") == render_plan_brief(a_ticket("plan"))
    assert not (workdir / "ran-worker").exists()
    identity = json.loads((workdir / IDENTITY_FILENAME).read_text())
    assert (identity["stage"], identity["loop"], identity["attempt"]) == ("plan", "claude-assisted-loop", 1)
    assert (workdir / "worker.log").is_file()


def test_a_build_ticket_starts_the_worker_argv(tmp_path: Path) -> None:
    backend = SubprocessBackend(marker_argv("ran-worker"), tmp_path / "workers", plan_argv=marker_argv("ran-plan"))
    backend.start(a_ticket("build"), an_assignment(), "token")
    workdir = tmp_path / "workers" / "tk-1" / "as-1"
    assert wait_for(workdir / "ran-worker") == render_brief(a_ticket("build"))
    assert not (workdir / "ran-plan").exists()
    assert json.loads((workdir / IDENTITY_FILENAME).read_text())["stage"] == "build"


def test_a_plan_ticket_with_no_plan_argv_does_not_start(tmp_path: Path) -> None:
    backend = SubprocessBackend(marker_argv("ran-worker"), tmp_path / "workers")
    with pytest.raises(OSError, match=r"\[plan\] argv"):
        backend.start(a_ticket("plan"), an_assignment(), "token")


# Step 5: reports from a plan assignment, through the report command.

OUTCOME = "The plan for the flag is written."


def plan_home(tmp_path: Path, max_running: int = 4) -> Runtime:
    worker = json.dumps(marker_argv("ran-worker"))
    plan = f"[plan]\nargv = {json.dumps(marker_argv('ran-plan'))}\n"
    home = write_home(tmp_path, plan, f"{worker}\nmax_running = {max_running}")
    return open_runtime(home)


def plan_ticket(runtime: Runtime, n: int = 1) -> tuple[str, Path]:
    """A ticket in stage plan and the directory of its running plan assignment."""
    ticket_id = request(runtime.router, n)
    workdir = current_workdir(runtime, ticket_id)
    wait_for(workdir / "ran-plan")
    return ticket_id, workdir


def current_workdir(runtime: Runtime, ticket_id: str) -> Path:
    [assignment] = [a for a in runtime.store.running_assignments() if a.ticket_id == ticket_id]
    return runtime.home / "workers" / ticket_id / assignment.id


def report(monkeypatch: pytest.MonkeyPatch, workdir: Path, *args: str) -> int:
    monkeypatch.chdir(workdir)
    return cli.main(["report", *args])


def style_refusals(runtime: Runtime) -> list[int]:
    with sqlite3.connect(runtime.store.path) as connection:
        rows = connection.execute("SELECT style_refusals FROM assignments ORDER BY started_at").fetchall()
    connection.close()
    return [row[0] for row in rows]


def assert_nothing_changed(runtime: Runtime, ticket_id: str, workdir: Path) -> None:
    ticket = runtime.store.get_ticket(ticket_id)
    assert (ticket.stage, ticket.status, ticket.plan_path, ticket.plan_sha256) == ("plan", TicketStatus.OPEN, "", "")
    assert current_workdir(runtime, ticket_id) == workdir
    assert runtime.store.ticket_reports(ticket_id) == []
    assert style_refusals(runtime) == [0]


def test_a_ready_report_with_no_usable_plan_file_is_refused_and_changes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    runtime = plan_home(tmp_path)
    ticket_id, workdir = plan_ticket(runtime)
    (workdir / "empty.md").write_text("", encoding="utf-8")
    (workdir / "blank.md").write_text(" \n\t\n", encoding="utf-8")
    for plan in ([], ["--plan", "missing.md"], ["--plan", "empty.md"], ["--plan", "blank.md"], ["--plan", "."]):
        assert report(monkeypatch, workdir, "--state", "ready", "--outcome", OUTCOME, *plan) == 1
        assert "plan" in capsys.readouterr().err
        assert_nothing_changed(runtime, ticket_id, workdir)
    assert not list((runtime.home / "workers" / ticket_id).glob("*/ran-worker"))


def test_plan_is_refused_on_any_other_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runtime = plan_home(tmp_path)
    ticket_id, workdir = plan_ticket(runtime)
    (workdir / "plan.md").write_text("# Plan\n", encoding="utf-8")
    for state in ("progress", "blocked", "failed", "dropped"):
        args = ["--state", state, "--outcome", OUTCOME, "--question", "Which name?", "--plan", "plan.md"]
        assert report(monkeypatch, workdir, *args) == 1
        assert_nothing_changed(runtime, ticket_id, workdir)


def test_plan_is_refused_on_a_build_ticket(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runtime = plan_home(tmp_path)
    ticket_id = request(runtime.router, 1, "build-loop")
    workdir = current_workdir(runtime, ticket_id)
    (workdir / "plan.md").write_text("# Plan\n", encoding="utf-8")
    assert report(monkeypatch, workdir, "--state", "ready", "--outcome", OUTCOME, "--plan", "plan.md") == 1
    ticket = runtime.store.get_ticket(ticket_id)
    assert (ticket.stage, ticket.status, ticket.plan_path) == ("build", TicketStatus.OPEN, "")
    assert runtime.store.ticket_reports(ticket_id) == []


def test_the_store_refuses_to_approve_a_plan_on_a_build_ticket(store: Store) -> None:
    ticket, _ = store.create_ticket("build work", MANDATE, "chat:1", "")
    store.set_ticket_status(ticket.id, TicketStatus.OPEN)
    created = store.create_assignment(ticket.id)
    assert created is not None
    assignment, token = created
    with pytest.raises(ValueError, match="not plan"):
        store.approve_plan(assignment.id, token, OUTCOME, ReportFields(outcome=OUTCOME), False, "/p.md", "ab" * 32)
    assert store.get_assignment(assignment.id).status is AssignmentStatus.RUNNING
    assert store.ticket_reports(ticket.id) == []
    after = store.get_ticket(ticket.id)
    assert (after.stage, after.plan_path, after.plan_sha256) == ("build", "", "")


def test_ready_with_a_plan_stores_it_even_when_the_build_does_not_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = plan_home(tmp_path)
    ticket_id, workdir = plan_ticket(runtime)
    plan = workdir / "plan.md"
    plan.write_text("# Plan\n", encoding="utf-8")

    def broken(home: Path) -> Runtime:
        raise RuntimeError("no runtime")

    monkeypatch.setattr("superagent.runtime.open_runtime", broken)
    identity = identity_from_workdir(workdir)
    result = submit_report(identity, ReportState.READY, "", fields=ReportFields(outcome=OUTCOME), plan=plan)
    assert result == {"reported": "ready", "inputs": [], "stage": "build"}
    ticket = runtime.store.get_ticket(ticket_id)
    assert ticket.plan_path == str(plan.resolve())
    assert ticket.plan_sha256 == hashlib.sha256(plan.read_bytes()).hexdigest()
    assert (ticket.stage, ticket.status) == ("build", TicketStatus.OPEN)
    assert runtime.store.get_assignment(workdir.name).status is AssignmentStatus.ENDED


def test_ready_with_a_plan_stores_it_and_starts_the_build_with_no_done_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = plan_home(tmp_path)
    ticket_id, workdir = plan_ticket(runtime)
    plan = workdir / "plan.md"
    plan.write_text("# Plan\n1. Add the flag.\n", encoding="utf-8")
    assert report(monkeypatch, workdir, "--state", "ready", "--outcome", OUTCOME, "--plan", "plan.md") == 0
    ticket = runtime.store.get_ticket(ticket_id)
    assert (ticket.stage, ticket.status) == ("build", TicketStatus.OPEN)
    assert ticket.plan_path == str(plan.resolve())
    assert ticket.plan_sha256 == hashlib.sha256(plan.read_bytes()).hexdigest()
    build = current_workdir(runtime, ticket_id)
    assert build != workdir
    assert runtime.store.get_assignment(workdir.name).status is AssignmentStatus.ENDED
    wait_for(build / "ran-worker")
    assert not (build / "ran-plan").exists()
    assert json.loads((build / IDENTITY_FILENAME).read_text())["stage"] == "build"
    assert [text for _, _, text in runtime.router.relay() if text.startswith("✅ Done")] == []
    assert runtime.store.final_reports_since(0) == []


def test_blocked_then_an_answer_starts_a_second_plan_assignment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = plan_home(tmp_path)
    ticket_id, workdir = plan_ticket(runtime)
    args = ["--state", "blocked", "--outcome", "The flag name is open.", "--question", "Should it be --dry-run?"]
    assert report(monkeypatch, workdir, *args) == 0
    assert runtime.store.get_ticket(ticket_id).status is TicketStatus.WAITING
    assert any("Needs you" in text for _, _, text in runtime.router.relay())
    runtime.router.ingest(Trigger("t2", "chat", "", "alice", "yes, --dry-run", "chat:dm", True), auto_dispatch=False)
    runtime.store.take_admitted("chat", "alice", "yes, --dry-run", 600)
    assert runtime.router.forward("t2", ticket_id).status is TicketStatus.OPEN
    second = current_workdir(runtime, ticket_id)
    assert second != workdir
    assert "yes, --dry-run" in wait_for(second / "ran-plan")
    assert not (second / "ran-worker").exists()
    identity = json.loads((second / IDENTITY_FILENAME).read_text())
    assert (identity["stage"], identity["attempt"]) == ("plan", 2)
    assert runtime.store.get_ticket(ticket_id).stage == "plan"


def test_failed_ends_the_ticket_and_tells_the_owner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runtime = plan_home(tmp_path)
    ticket_id, workdir = plan_ticket(runtime)
    assert report(monkeypatch, workdir, "--state", "failed", "--outcome", "No plan fits this task.") == 0
    ticket = runtime.store.get_ticket(ticket_id)
    assert (ticket.status, ticket.stage) == (TicketStatus.ENDED, "plan")
    assert runtime.store.running_assignments() == []
    assert any(text.startswith("❌ Failed") for _, _, text in runtime.router.relay())


def test_progress_from_a_plan_assignment_changes_no_stage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runtime = plan_home(tmp_path)
    ticket_id, workdir = plan_ticket(runtime)
    assert report(monkeypatch, workdir, "--state", "progress", "--outcome", "Reading the script.") == 0
    assert runtime.store.get_ticket(ticket_id).stage == "plan"
    assert current_workdir(runtime, ticket_id) == workdir


def test_ready_at_max_running_queues_the_build(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runtime = plan_home(tmp_path, max_running=1)
    ticket_id, workdir = plan_ticket(runtime)
    busy = request(runtime.router, 2, "build-loop")
    runtime.store.set_ticket_status(busy, TicketStatus.OPEN)
    assert runtime.store.create_assignment(busy) is not None
    (workdir / "plan.md").write_text("# Plan\n", encoding="utf-8")
    assert report(monkeypatch, workdir, "--state", "ready", "--outcome", OUTCOME, "--plan", "plan.md") == 0
    ticket = runtime.store.get_ticket(ticket_id)
    assert (ticket.status, ticket.stage) == (TicketStatus.QUEUED, "build")
    assert [a.ticket_id for a in runtime.store.running_assignments()] == [busy]
    [assignment] = runtime.store.running_assignments()
    runtime.store.end_assignment(assignment.id)
    runtime.router.start_queued()
    wait_for(current_workdir(runtime, ticket_id) / "ran-worker")


def test_ready_with_a_plan_keeps_the_scope_class_of_a_kastle_build_ticket(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan = f'[plan]\nargv = {json.dumps(marker_argv("ran-plan"))}\nloops = ["kastle-build-loop"]\n'
    runtime = open_runtime(write_home(tmp_path, plan, json.dumps(marker_argv("ran-worker"))))
    ticket_id = request(runtime.router, 1, "kastle-build-loop")
    workdir = current_workdir(runtime, ticket_id)
    wait_for(workdir / "ran-plan")
    (workdir / "plan.md").write_text("# Plan\n", encoding="utf-8")
    args = ["--state", "ready", "--outcome", OUTCOME, "--plan", "plan.md", "--scope-class", "leo-gated"]
    assert report(monkeypatch, workdir, *args) == 0
    ticket = runtime.store.get_ticket(ticket_id)
    assert (ticket.scope_class, ticket.stage) == ("leo-gated", "build")


def test_ready_with_a_plan_and_a_scope_class_off_kastle_build_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = plan_home(tmp_path)
    ticket_id, workdir = plan_ticket(runtime)
    (workdir / "plan.md").write_text("# Plan\n", encoding="utf-8")
    args = ["--state", "ready", "--outcome", OUTCOME, "--plan", "plan.md", "--scope-class", "in-scope"]
    assert report(monkeypatch, workdir, *args) == 1
    assert runtime.store.get_assignment(workdir.name).status is AssignmentStatus.RUNNING
    assert_nothing_changed(runtime, ticket_id, workdir)


# Step 6: the build brief of a ticket with an approved plan.


def approved_section(path: Path) -> str:
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    return (
        "## Approved plan\n"
        f"Path: {path.resolve()}\n"
        f"sha256: {digest}\n"
        "Build from this plan. Do not write another plan. Do not ask for plan approval.\n"
    )


def test_after_ready_the_build_brief_holds_the_approved_plan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runtime = plan_home(tmp_path)
    ticket_id, workdir = plan_ticket(runtime)
    plan = workdir / "plan.md"
    plan.write_bytes("# Plan\n1. Add the flag — with care.\n".encode())
    assert report(monkeypatch, workdir, "--state", "ready", "--outcome", OUTCOME, "--plan", "plan.md") == 0
    brief = wait_for(current_workdir(runtime, ticket_id) / "ran-worker")
    assert f"\n\n{approved_section(plan)}" in brief
    assert brief.index("## Rules") < brief.index("## Approved plan") < brief.index("## Earlier on this task")


def test_the_section_sits_between_the_rules_and_the_earlier_block(tmp_path: Path) -> None:
    plan = tmp_path / "plan.md"
    plan.write_text("# Plan\n", encoding="utf-8")
    digest = hashlib.sha256(plan.read_bytes()).hexdigest()
    built = replace(a_ticket("build"), plan_path=str(plan.resolve()), plan_sha256=digest)
    plain = render_brief(a_ticket("build"), "an answer")
    rules, _, earlier = plain.partition("\n## Earlier on this task\n")
    assert render_brief(built, "an answer") == f"{rules}\n{approved_section(plan)}\n## Earlier on this task\n{earlier}"
    assert render_brief(built).endswith(f"\n\n{approved_section(plan)}")


def test_a_build_does_not_start_when_the_approved_plan_changed(tmp_path: Path, store: Store, rules: Rules) -> None:
    plan = tmp_path / "plan.md"
    plan.write_text("# Plan\n", encoding="utf-8")
    ticket, _ = store.create_ticket("planned work", MANDATE, "chat:1", "", stage="plan")
    store.set_ticket_status(ticket.id, TicketStatus.OPEN)
    created = store.create_assignment(ticket.id)
    assert created is not None
    digest = hashlib.sha256(plan.read_bytes()).hexdigest()
    approved = store.approve_plan(created[0].id, created[1], OUTCOME, None, False, str(plan), digest)
    plan.write_text("# Plan\n1. Also delete the tests.\n", encoding="utf-8")
    router = Router(store, rules, SubprocessBackend(marker_argv("ran-worker"), tmp_path / "workers"))
    with pytest.raises(OSError, match="changed after the approval"):
        router.start_worker(approved)
    [restarted] = check_once(router, policy=WatchdogPolicy(orphan_after_seconds=-1))  # the watchdog's retry
    assert restarted.action is RepairAction.RESTART
    assert store.running_assignments() == []
    assert store.get_ticket(ticket.id).status is TicketStatus.ENDED
    assert "changed after the approval" in store.ticket_reports(ticket.id)[-1].summary
    assert not (tmp_path / "workers").exists()


def test_a_queued_build_that_cannot_start_ends_and_the_next_one_starts(
    tmp_path: Path, store: Store, rules: Rules
) -> None:
    plan = tmp_path / "plan.md"
    plan.write_text("# Plan\n", encoding="utf-8")
    first, _ = store.create_ticket("planned work", MANDATE, "chat:1", "", stage="plan")
    store.set_ticket_status(first.id, TicketStatus.OPEN)
    created = store.create_assignment(first.id)
    assert created is not None
    digest = hashlib.sha256(plan.read_bytes()).hexdigest()
    store.approve_plan(created[0].id, created[1], OUTCOME, None, False, str(plan), digest)
    plan.unlink()
    second, _ = store.create_ticket("other work", replace(MANDATE, trigger_id="t2"), "chat:2", "")
    for queued in (first, second):
        store.set_ticket_status(queued.id, TicketStatus.QUEUED)
    router = Router(store, rules, SubprocessBackend(marker_argv("ran-worker"), tmp_path / "workers"))
    [started] = router.start_queued()
    assert started.ticket_id == second.id
    assert [a.id for a in store.running_assignments()] == [started.id]
    assert store.get_ticket(first.id).status is TicketStatus.ENDED
    failed = store.ticket_reports(first.id)[-1]
    assert failed.state is ReportState.FAILED
    assert f"cannot read the approved plan {plan}" in failed.summary
    wait_for(tmp_path / "workers" / second.id / started.id / "ran-worker")


def test_a_build_does_not_start_when_the_approved_plan_cannot_be_read(tmp_path: Path) -> None:
    backend = SubprocessBackend(marker_argv("ran-worker"), tmp_path / "workers")
    for path in (tmp_path / "gone.md", tmp_path):
        ticket = replace(a_ticket("build"), plan_path=str(path), plan_sha256="ab" * 32)
        with pytest.raises(OSError, match="cannot read the approved plan"):
            backend.start(ticket, an_assignment(), "token")
    assert not (tmp_path / "workers").exists()


# Step 7: the report command takes every field the superagent_report tool takes.


def build_ticket(tmp_path: Path) -> tuple[Runtime, str, Path]:
    runtime = plan_home(tmp_path)
    ticket_id = request(runtime.router, 1, "build-loop")
    return runtime, ticket_id, current_workdir(runtime, ticket_id)


def test_every_new_option_reaches_the_report(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runtime, ticket_id, workdir = build_ticket(tmp_path)
    args = [
        "--state",
        "progress",
        "--outcome",
        "The flag works.",
        "--changes",
        "Added the flag.",
        "--changes",
        "Wrote a test.",
        "--checks",
        "unit tests=pass",
        "--checks",
        "lint=fail",
        "--checks",
        "a=b=false",
        "--links",
        "https://github.com/o/r/pull/7",
        "--lessons",
        "one",
        "--lessons",
        "two",
        "--lessons",
        "three",
        "--next-for-leo",
        "Review the pull request.",
        "--topic",
        "deploy flag",
        "--approve",
    ]
    assert report(monkeypatch, workdir, *args) == 0
    assert runtime.store.ticket_reports(ticket_id)[-1].fields == ReportFields(
        outcome="The flag works.",
        changes=("Added the flag.", "Wrote a test."),
        checks=(Check("unit tests", True), Check("lint", False), Check("a=b", False)),
        links=("https://github.com/o/r/pull/7",),
        next_for_leo="Review the pull request.",
        topic="deploy flag",
        lessons=("one", "two"),
        approve=True,
    )


def test_a_bad_check_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runtime, ticket_id, workdir = build_ticket(tmp_path)
    for bad in ("lint", "lint=maybe", "=pass", "lint=True"):
        assert report(monkeypatch, workdir, "--state", "progress", "--outcome", "Linted.", "--checks", bad) == 1
    assert runtime.store.ticket_reports(ticket_id) == []


def test_the_style_check_applies_to_the_new_fields(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runtime, ticket_id, workdir = build_ticket(tmp_path)
    changes = [arg for n in range(4) for arg in ("--changes", f"Change number {n}.")]
    assert report(monkeypatch, workdir, "--state", "ready", "--outcome", "The flag works.", *changes) == 1
    long_topic = ["--topic", "a topic of far too many words"]
    assert report(monkeypatch, workdir, "--state", "ready", "--outcome", "The flag works.", *long_topic) == 1
    assert runtime.store.ticket_reports(ticket_id) == []
    assert style_refusals(runtime) == [2]


def test_the_tool_and_the_command_share_one_mapping() -> None:
    from superagent import plugin, reporting

    assert plugin.report_fields is reporting.report_fields
    assert plugin._text is reporting._text and plugin._texts is reporting._texts
    assert plugin.MAX_LIST_ITEMS == reporting.MAX_LIST_ITEMS


# Step 8: the status reply and the watchdog.


def test_the_status_reply_shows_a_plan_ticket_as_planning(store: Store, rules: Rules) -> None:
    router = Router(store, rules, StageBackend(), plan_loops=PLAN_LOOPS)
    request(router, 1)
    request(router, 2, "build-loop")
    assert [line["stage"] for line in router.status()] == ["plan", "build"]
    assert router.command_reply("status") == (
        "2 tickets running. None needs you.\n• task number 1: planning for 0 min.\n• task number 2: running for 0 min."
    )


def test_a_watchdog_restart_of_a_plan_assignment_starts_stage_plan_again(store: Store, rules: Rules) -> None:
    backend = StageBackend()
    router = Router(store, rules, backend, plan_loops=PLAN_LOOPS)
    ticket_id = request(router, 1)
    [assignment] = store.running_assignments()
    judgement = Judgement(Verdict.STUCK, "last 3 reports are identical")
    apply_repair(RepairAction.RESTART, router, store.get_ticket(ticket_id), assignment, judgement)
    assert backend.stages == ["plan", "plan"]
    assert backend.stopped == [assignment.id]
    [restarted] = store.running_assignments()
    assert (restarted.attempt, store.get_ticket(ticket_id).stage) == (2, "plan")


def test_a_restart_recorded_after_the_plan_approval_leaves_the_build_its_restart(store: Store, rules: Rules) -> None:
    backend = StageBackend()
    router = Router(store, rules, backend, plan_loops=PLAN_LOOPS)
    ticket_id = request(router, 1)
    [(_, plan_id, token)] = backend.started
    store.add_report(plan_id, token, ReportState.PROGRESS, "Planning.")

    class ApprovingJudge:
        """Approves the plan while the check judges it, so the check records a restart for an ended assignment."""

        def judge(self, goal: str, reports: tuple[Report, ...]) -> Judgement:
            router.start_worker(store.approve_plan(plan_id, token, OUTCOME, None, False, "/p.md", "ab" * 32))
            return Judgement(Verdict.DRIFTING, "the plan drifts")

    [late] = check_once(router, ApprovingJudge(), WatchdogPolicy(nudge_budget=0))
    assert (late.assignment_id, late.action) == (plan_id, RepairAction.RESTART)
    assert backend.stopped == [] and backend.stages == ["plan", "build"]
    assert store.repair_count(ticket_id, RepairAction.RESTART) == 0
    backend.alive = False
    [build_restart] = check_once(router)
    assert build_restart.action is RepairAction.RESTART
    assert store.repair_count(ticket_id, RepairAction.RESTART) == 1
    [escalated] = check_once(router)
    assert escalated.action is RepairAction.ESCALATE


# Step 9: end to end, a scripted plan worker and then a scripted build worker, as real processes.

ROOT = Path(__file__).resolve().parent.parent

PLAN_WORKER = """
import sys, time
from pathlib import Path
sys.path.insert(0, {root!r})
from superagent import cli
from superagent.domain import ReportFields, ReportState
from superagent.reporting import identity_from_workdir, submit_report
identity = identity_from_workdir(Path.cwd())
home = identity.db_path.parent
assert "You are a plan worker" in Path(sys.argv[1]).read_text(encoding="utf-8")
submit_report(identity, ReportState.PROGRESS, "", fields=ReportFields(outcome="Planning."))
deadline = time.time() + 90
while not (home / "release-plan").exists() and time.time() < deadline:
    time.sleep(0.05)
Path("plan.md").write_text("# Plan\\n1. Add the flag.\\n", encoding="utf-8")
sys.exit(cli.main(["report", "--state", "ready", "--outcome", "The plan is written.", "--plan", "plan.md"]))
"""

BUILD_WORKER = """
import hashlib, sys, time
from pathlib import Path
sys.path.insert(0, {root!r})
from superagent.domain import ReportFields, ReportState
from superagent.reporting import identity_from_workdir, submit_report
identity = identity_from_workdir(Path.cwd())
home = identity.db_path.parent
_, _, section = Path(sys.argv[1]).read_text(encoding="utf-8").partition("## Approved plan\\n")
lines = section.splitlines()
path, digest = lines[0].removeprefix("Path: "), lines[1].removeprefix("sha256: ")
ok = hashlib.sha256(Path(path).read_bytes()).hexdigest() == digest and lines[2].startswith("Build from this plan.")
(home / "build-started.tmp").write_text("ok" if ok else "bad", encoding="utf-8")
(home / "build-started.tmp").replace(home / "build-started")
deadline = time.time() + 90
while not (home / "release-build").exists() and time.time() < deadline:
    time.sleep(0.05)
state = ReportState.READY if ok else ReportState.FAILED
submit_report(identity, state, "", fields=ReportFields(outcome="Finished the flag."))
"""


def wait_until(done: Callable[[], bool], timeout: float = 60) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if done():
            return
        time.sleep(0.02)
    raise AssertionError("timed out")


def test_a_scripted_plan_worker_then_a_scripted_build_worker(tmp_path: Path) -> None:
    scripts = {}
    for name, code in (("plan.py", PLAN_WORKER), ("build.py", BUILD_WORKER)):
        scripts[name] = tmp_path / name
        scripts[name].write_text(code.format(root=str(ROOT)), encoding="utf-8")
    worker = json.dumps([sys.executable, str(scripts["build.py"]), "{brief}"])
    plan = f"[plan]\nargv = {json.dumps([sys.executable, str(scripts['plan.py']), '{brief}'])}\n"
    runtime = open_runtime(write_home(tmp_path, plan, worker))
    home = runtime.home
    ticket_id = request(runtime.router, 1)
    wait_until(lambda: [r.state for r in runtime.store.ticket_reports(ticket_id)] == [ReportState.PROGRESS])
    assert runtime.store.get_ticket(ticket_id).stage == "plan"
    assert len(list((home / "workers" / ticket_id).iterdir())) == 1
    assert not (home / "build-started").exists()
    assert "planning for" in (runtime.router.command_reply("status") or "")

    (home / "release-plan").touch()
    started = home / "build-started"
    wait_until(lambda: started.is_file() and started.read_text(encoding="utf-8") in ("ok", "bad"))
    assert (home / "build-started").read_text(encoding="utf-8") == "ok"
    ticket = runtime.store.get_ticket(ticket_id)
    assert (ticket.stage, ticket.status) == ("build", TicketStatus.OPEN)
    assert Path(ticket.plan_path).parent.parent == home / "workers" / ticket_id
    [build] = runtime.store.running_assignments()
    assert build.attempt == 2
    wait_until(lambda: runtime.store.get_assignment(build.id).pid is not None)

    check_once(runtime.router, None, WatchdogPolicy(reap_grace_seconds=0))
    current = runtime.store.get_assignment(build.id)
    assert (current.ticket_id, current.attempt) == (ticket_id, build.attempt)
    assert runtime.router.backend.is_alive(current)
    assert runtime.store.get_assignment(build.id).status is AssignmentStatus.RUNNING

    (home / "release-build").touch()
    wait_until(lambda: runtime.store.get_ticket(ticket_id).status is TicketStatus.ENDED)
    assert [r.state for r in runtime.store.ticket_reports(ticket_id)] == [
        ReportState.PROGRESS,
        ReportState.READY,
        ReportState.READY,
    ]
    done = [text for _, _, text in runtime.router.relay() if text.startswith("✅ Done")]
    assert len(done) == 1 and "Finished the flag." in done[0]
    [(item, state)] = runtime.store.final_reports_since(0)
    assert (item.ticket_id, state, item.text) == (ticket_id, ReportState.READY, "Finished the flag.")
