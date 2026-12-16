from __future__ import annotations

import hashlib
import json
import logging
import re
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from .config import DB_FILENAME, WORKDIRS_DIRNAME, load_config
from .domain import HUMAN_FACING_REPORT_STATES, Check, Loop, ReportFields, ReportState, Stage, Ticket
from .store import MAX_REPORT_CHARS, StaleAssignmentError, Store
from .style import Problem, check_field
from .worker import IDENTITY_FILENAME, worker_env

logger = logging.getLogger(__name__)

# A worker may rewrite a refused report twice. The third goes through, with only code-written text in chat.
MAX_STYLE_REFUSALS = 2
MAX_CHANGES = 3
OUTCOME_WORDS = 20
CHANGE_WORDS = 15
QUESTION_WORDS = 25
TOPIC_WORDS = 4
CHECK_NAME_WORDS = 5
MAX_LIST_ITEMS = 20
# [staged] head_argv must print the head commit of the pull request within this many seconds.
HEAD_TIMEOUT_SECONDS = 30
_COMMIT = re.compile(r"[0-9a-f]{40}")


@dataclass(frozen=True)
class WorkerIdentity:
    assignment_id: str
    token: str
    ticket_id: str
    db_path: Path
    attempt: int


class NotAWorkerError(RuntimeError):
    pass


class StyleError(ValueError):
    pass


def identity_from_workdir(workdir: Path) -> WorkerIdentity:
    try:
        data = json.loads((workdir / IDENTITY_FILENAME).read_text(encoding="utf-8"))
        assignment_id, ticket_id, token, attempt = data["assignment"], data["ticket"], data["token"], data["attempt"]
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise NotAWorkerError(f"{workdir} is not a superagent worker directory: {error}") from error
    in_place = len(workdir.parents) >= 3 and workdir.parents[1].name == WORKDIRS_DIRNAME
    if not in_place or workdir.name != assignment_id or workdir.parent.name != ticket_id:
        raise NotAWorkerError(f"{workdir} does not match the identity it holds")
    return WorkerIdentity(assignment_id, token, ticket_id, workdir.parents[2] / DB_FILENAME, int(attempt))


def submit_report(
    identity: WorkerIdentity,
    state: ReportState,
    summary: str,
    question: str = "",
    scope_class: str = "",
    fields: ReportFields | None = None,
    plan: Path | None = None,
    verdict: Path | None = None,
) -> dict[str, object]:
    fields = fields or ReportFields()
    if summary and not fields.details:
        fields = replace(fields, details=summary)  # summary is the old name of details (tuning plan A.1)
    store = Store(identity.db_path)
    # Every refusal comes before the style check and before any write, so it changes nothing.
    try:
        ticket_id = store.assignment_ticket(identity.assignment_id, identity.token)
    except StaleAssignmentError:
        # An ended assignment cannot write anything: Store.add_report runs the same _running_assignment check
        # inside its transaction, so this report still ends as StaleAssignmentError. Choosing the rules from the
        # identity keeps the plan and verdict refusals in the wording their callers read (sa-plan's refusal_of).
        # Only this path falls back: a live assignment of another ticket is refused just below.
        ticket_id = identity.ticket_id
    if ticket_id != identity.ticket_id:
        raise ValueError(
            f"the identity names ticket {identity.ticket_id}, but the assignment is of {ticket_id}, report refused"
        )
    ticket = store.get_ticket(ticket_id)
    approving = state is ReportState.READY and ticket.stage == Stage.PLAN
    if plan is not None and not approving:
        raise ValueError("--plan goes only with a ready report from a plan assignment, report refused")
    plan_path, plan_sha256 = _read_plan(plan) if approving else ("", "")
    # A staged ticket ends ready only with an approving verdict for the head commit of its pull request.
    staged_ready = state is ReportState.READY and ticket.loop == Loop.STAGED and ticket.stage == Stage.BUILD
    if verdict is not None and not staged_ready:
        raise ValueError("--verdict goes only with a ready report from a staged build assignment, report refused")
    checked = _check_verdict(identity, ticket, verdict, fields.links) if staged_ready else None
    problems = check_report(state, fields, question) if state in HUMAN_FACING_REPORT_STATES else []
    if problems:
        refusals = store.refuse_style(identity.assignment_id, identity.token, MAX_STYLE_REFUSALS)
        if refusals is not None:
            last = (
                " This is the last try: the next report goes through as it is."
                if refusals == MAX_STYLE_REFUSALS
                else ""
            )
            raise StyleError(
                f"Report refused, Leo would read it in chat. {' '.join(problems)} Fix each point and report again."
                f"{last}"
            )
        logger.warning(
            "style_fail: %s %s reported %s with: %s",
            identity.ticket_id,
            identity.assignment_id,
            state.value,
            " ".join(problems),
        )
    machine_text = "\n".join(part for part in (fields.outcome, fields.details) if part)
    if approving:
        ticket = store.approve_plan(
            identity.assignment_id,
            identity.token,
            machine_text,
            fields,
            bool(problems),
            plan_path,
            plan_sha256,
            scope_class,
        )
        # A local import: runtime imports router, and router must not load with this module.
        from .runtime import open_runtime

        try:
            open_runtime(identity.db_path.parent).router.start_worker(ticket)
        except Exception:  # the plan is stored: the watchdog's orphan repair starts the build later
            logger.exception("the plan of %s is approved but its build did not start, the watchdog retries", ticket.id)
        # Inputs that wait belong to the build worker, so this report takes none.
        return {"reported": state.value, "inputs": [], "stage": ticket.stage}
    store.add_report(
        identity.assignment_id,
        identity.token,
        state,
        machine_text,
        question,
        scope_class,
        fields=fields,
        style_fail=bool(problems),
        verdict=checked,
    )
    inputs = [
        {"from": label, "from_allowed_person": trusted, "content": text}
        for label, text, trusted in store.take_inputs(identity.ticket_id)
    ]
    row = store.row_state(ticket.row_id) if ticket.row_id else None
    # sa-plan and sa-build read this to stop at MAX_ROW_ATTEMPTS failed attempts.
    result: dict[str, object] = {"reported": state.value, "inputs": inputs}
    result["row_attempts"] = row["attempts"] if row else 0
    if scope_class:
        result["scope_class"] = store.get_ticket(identity.ticket_id).scope_class
    return result


def _read_plan(plan: Path | None) -> tuple[str, str]:
    """The absolute path and sha256 of the plan file, read here so the worker cannot misstate either."""
    if plan is None:
        raise ValueError("a ready report from a plan assignment needs --plan <file>, report refused")
    path = plan.resolve()
    try:
        data = path.read_bytes()
    except OSError as error:
        raise ValueError(f"cannot read the plan file {path}: {error.strerror}, report refused") from error
    if not data.strip():
        raise ValueError(f"the plan file {path} is empty, report refused")
    return str(path), hashlib.sha256(data).hexdigest()


def _check_verdict(
    identity: WorkerIdentity, ticket: Ticket, verdict: Path | None, links: tuple[str, ...]
) -> tuple[str, str, str]:
    """The absolute path, sha256 and commit of an approving verdict, read here so the worker cannot misstate them.
    Each refusal names its rule in one sentence."""
    if verdict is None:
        raise ValueError("a ready report from a staged build needs --verdict <file>, report refused")
    path = verdict.resolve()
    try:
        raw = path.read_bytes()
    except OSError as error:
        raise ValueError(f"cannot read the verdict file {path}: {error.strerror}, report refused") from error
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):  # RecursionError: nested too deep
        data = None
    if not isinstance(data, dict):
        raise ValueError(f"the verdict file {path} must hold one JSON object, report refused")
    commit, gate, findings = data.get("commit"), data.get("gate"), data.get("findings")
    if data.get("ticket") != ticket.id:
        raise ValueError(f"the verdict names another ticket than {ticket.id}, report refused")
    if not isinstance(commit, str) or not _COMMIT.fullmatch(commit):
        raise ValueError("the verdict commit must be 40 lowercase hex characters, report refused")
    if data.get("verdict") != "approve":
        raise ValueError('the verdict must be "approve", report refused')
    if ticket.plan_sha256 and data.get("plan_sha256") != ticket.plan_sha256:
        raise ValueError("the verdict plan_sha256 differs from the approved plan of this ticket, report refused")
    exit_code = gate.get("exit") if isinstance(gate, dict) else None
    if isinstance(exit_code, bool) or exit_code != 0:
        raise ValueError("the verdict gate must be an object with exit 0, report refused")
    if gate.get("commit") != commit:  # type: ignore[union-attr]
        raise ValueError("the verdict gate commit differs from the verdict commit, report refused")
    if not isinstance(findings, list):
        raise ValueError("the verdict findings must be a list, report refused")
    if any(isinstance(item, dict) and item.get("severity") == "blocking" for item in findings):
        raise ValueError("the verdict holds a blocking finding, report refused")
    if not links:
        raise ValueError("a ready report from a staged build needs a link to its pull request first, report refused")
    head_argv = load_config(identity.db_path.parent).staged_head_argv
    if head_argv:
        _check_head(head_argv, links[0], commit)
    return str(path), hashlib.sha256(raw).hexdigest(), commit


def _check_head(head_argv: tuple[str, ...], link: str, commit: str) -> None:
    """[staged] head_argv, run with {link} in the worker environment, must print the verdict commit."""
    argv = [part.replace("{link}", link) for part in head_argv]
    try:
        done = subprocess.run(
            argv,
            env=worker_env(),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=HEAD_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as error:
        raise ValueError(f"[staged] head_argv ran past {HEAD_TIMEOUT_SECONDS} seconds, report refused") from error
    except OSError as error:
        raise ValueError(f"[staged] head_argv could not run: {error.strerror}, report refused") from error
    if done.returncode != 0:
        raise ValueError(f"[staged] head_argv exited {done.returncode}, report refused")
    if done.stdout.strip() != commit:
        printed = done.stdout.strip()[:80]
        raise ValueError(f"[staged] head_argv printed {printed!r}, not the verdict commit, report refused")


def check_report(state: ReportState, fields: ReportFields, question: str) -> list[str]:
    """Every field that reaches chat, by the A.2 rules and its own limit. Lessons and details never reach chat."""
    problems: list[Problem] = []
    if not fields.outcome.strip():
        problems.append(Problem("missing", "outcome is missing. Write what is true now in plain words, max 20 words."))
    problems += check_field("outcome", fields.outcome, OUTCOME_WORDS)
    if len(fields.changes) > MAX_CHANGES:
        problems.append(Problem("items", f"changes has {len(fields.changes)} items; the limit is {MAX_CHANGES}."))
    for change in fields.changes:
        problems += check_field("a change", change, CHANGE_WORDS)
    for check in fields.checks:
        problems += check_field("a check name", check.name, CHECK_NAME_WORDS)
    problems += check_field("next_for_leo", fields.next_for_leo, OUTCOME_WORDS)
    problems += check_field("topic", fields.topic, TOPIC_WORDS)
    if state is ReportState.BLOCKED:
        if not question.strip():
            problems.append(Problem("missing", "question is missing. Ask the one decision Leo must make."))
        problems += check_field("question", question, QUESTION_WORDS)
    return [_sentence(problem.message) for problem in problems]


def _sentence(text: str) -> str:
    return text if text.endswith(".") else f"{text}."


def report_fields(args: Mapping[str, Any]) -> ReportFields:
    """Schema v2 from a tool call. Text is capped; a bad checks list is refused, so the worker fixes it."""
    checks = args.get("checks") or []
    if not isinstance(checks, list) or not all(isinstance(item, Mapping) and "name" in item for item in checks):
        raise ValueError('checks must be a list of {"name": "...", "passed": true or false}')
    return ReportFields(
        outcome=_text(args.get("outcome")),
        changes=_texts(args.get("changes")),
        checks=tuple(Check(_text(item["name"]), item.get("passed") is True) for item in checks[:MAX_LIST_ITEMS]),
        links=_texts(args.get("links")),
        next_for_leo=_text(args.get("next_for_leo")),
        topic=_text(args.get("topic")),
        lessons=_texts(args.get("lessons"))[:2],
        details=_text(args.get("details")),
        approve=args.get("approve") is True,
    )


def _text(value: object) -> str:
    return str(value or "")[:MAX_REPORT_CHARS]


def _texts(value: object) -> tuple[str, ...]:
    items = [value] if isinstance(value, str) else value if isinstance(value, list) else []
    return tuple(text for item in items[:MAX_LIST_ITEMS] if (text := _text(item).strip()))


def record_tool_activity(identity: WorkerIdentity, tool_name: str, args: object, result: object) -> None:
    payload = json.dumps([tool_name, args, str(result)], sort_keys=True, default=str)
    fingerprint = hashlib.sha256(payload.encode()).hexdigest()[:16]
    Store(identity.db_path).record_activity(identity.assignment_id, identity.token, fingerprint)
