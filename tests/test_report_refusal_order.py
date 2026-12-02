"""A report from an assignment that has ended keeps the plan and verdict refusals its caller reads: the ended check
must not come first and change their wording. ops/bin/sa-plan reads the plan refusal with refusal_of()."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from superagent.domain import ReportFields, ReportState
from superagent.reporting import identity_from_workdir, submit_report
from superagent.runtime import Runtime
from superagent.store import StaleAssignmentError

from .test_plan_stage import plan_home, plan_ticket, report
from .test_staged import OUTCOME, db_dump, ready, staged_home, staged_ticket


def end(runtime: Runtime, workdir: Path) -> None:
    assert runtime.store.end_assignment(workdir.name)


def cli_error(capsys: pytest.CaptureFixture[str]) -> str:
    return str(json.loads(capsys.readouterr().err)["error"])


def test_an_ended_plan_assignment_still_gets_the_plan_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    runtime = plan_home(tmp_path)
    _, workdir = plan_ticket(runtime)
    end(runtime, workdir)
    before = db_dump(runtime)
    assert report(monkeypatch, workdir, "--state", "ready", "--outcome", OUTCOME) == 1
    error = cli_error(capsys)
    assert "needs --plan" in error and not error.startswith("Report refused")
    with pytest.raises(ValueError, match="needs --plan") as raised:
        submit_report(identity_from_workdir(workdir), ReportState.READY, "", fields=ReportFields(outcome=OUTCOME))
    assert not isinstance(raised.value, StaleAssignmentError)
    assert db_dump(runtime) == before


def test_an_ended_plan_assignment_with_a_plan_still_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = plan_home(tmp_path)
    _, workdir = plan_ticket(runtime)
    (workdir / "plan.md").write_text("1. Add the flag.\n", encoding="utf-8")
    end(runtime, workdir)
    before = db_dump(runtime)
    with pytest.raises(StaleAssignmentError, match="has ended"):
        report(monkeypatch, workdir, "--state", "ready", "--outcome", OUTCOME, "--plan", "plan.md")
    assert db_dump(runtime) == before


def test_an_ended_staged_build_assignment_still_gets_the_verdict_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    runtime = staged_home(tmp_path)
    _, workdir = staged_ticket(runtime)
    end(runtime, workdir)
    before = db_dump(runtime)
    assert ready(monkeypatch, workdir) == 1
    error = cli_error(capsys)
    assert "needs --verdict" in error and not error.startswith("Report refused")
    with pytest.raises(ValueError, match="needs --verdict") as raised:
        submit_report(identity_from_workdir(workdir), ReportState.READY, "", fields=ReportFields(outcome=OUTCOME))
    assert not isinstance(raised.value, StaleAssignmentError)
    assert db_dump(runtime) == before
