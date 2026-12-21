from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import secrets
import sqlite3
import sys
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import cast

from .agents import redact
from .domain import (
    FINAL_REPORT_STATES,
    Admission,
    Assignment,
    AssignmentStatus,
    Check,
    DigestItem,
    Loop,
    Mandate,
    RepairAction,
    Report,
    ReportFields,
    ReportState,
    RowClaim,
    ScopeClass,
    Stage,
    Strength,
    Ticket,
    TicketStatus,
    Trigger,
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS alerts (
    key TEXT PRIMARY KEY, text TEXT NOT NULL, first_seen REAL NOT NULL, last_seen REAL NOT NULL, notified_at REAL
);
CREATE TABLE IF NOT EXISTS triggers (
    id TEXT PRIMARY KEY, source TEXT NOT NULL, thread TEXT NOT NULL, actor TEXT NOT NULL, text TEXT NOT NULL,
    channel TEXT NOT NULL, addressed INTEGER NOT NULL, is_bot INTEGER NOT NULL,
    admission TEXT NOT NULL, reason TEXT NOT NULL, policy_version TEXT NOT NULL, received_at REAL NOT NULL,
    assessed_at REAL, assessment TEXT
);
CREATE TABLE IF NOT EXISTS tickets (
    id TEXT PRIMARY KEY, goal TEXT NOT NULL, mandate TEXT NOT NULL, channel TEXT NOT NULL,
    status TEXT NOT NULL, created_at REAL NOT NULL, trigger_id TEXT NOT NULL UNIQUE, resumed_at REAL
);
CREATE TABLE IF NOT EXISTS subscriptions (
    thread TEXT NOT NULL, ticket_id TEXT NOT NULL, PRIMARY KEY (thread, ticket_id)
);
CREATE TABLE IF NOT EXISTS assignments (
    id TEXT PRIMARY KEY, ticket_id TEXT NOT NULL, attempt INTEGER NOT NULL, token_hash TEXT NOT NULL,
    status TEXT NOT NULL, pid INTEGER, started_at REAL NOT NULL, ended_at REAL, reaped_at REAL
);
CREATE TABLE IF NOT EXISTS reports (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, assignment_id TEXT NOT NULL, ticket_id TEXT NOT NULL,
    state TEXT NOT NULL, summary TEXT NOT NULL, question TEXT NOT NULL, at REAL NOT NULL, relayed_at REAL
);
CREATE TABLE IF NOT EXISTS inputs (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, ticket_id TEXT NOT NULL, label TEXT NOT NULL, text TEXT NOT NULL,
    trusted INTEGER NOT NULL, delivered_at REAL
);
CREATE TABLE IF NOT EXISTS outbox (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, ticket_id TEXT NOT NULL, channel TEXT NOT NULL, text TEXT NOT NULL,
    sent_at REAL, attempts INTEGER NOT NULL DEFAULT 0, failed_at REAL
);
CREATE TABLE IF NOT EXISTS assessment_failures (
    trigger_id TEXT PRIMARY KEY, failures INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS activities (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, assignment_id TEXT NOT NULL, fingerprint TEXT NOT NULL, at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS watchdog_events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, assignment_id TEXT NOT NULL, ticket_id TEXT NOT NULL,
    verdict TEXT NOT NULL, action TEXT NOT NULL, reason TEXT NOT NULL, at REAL NOT NULL, relayed_at REAL
);
"""
# One work row (an outside task list entry) has one live ticket and a count of failed attempts.
_ROW_STATE = """
CREATE TABLE IF NOT EXISTS row_state (
    row_id TEXT PRIMARY KEY, active_ticket_id TEXT, lease_until REAL, attempts INTEGER NOT NULL DEFAULT 0,
    last_input_sha256 TEXT, last_outcome TEXT, last_ticket_id TEXT, updated_at REAL NOT NULL
)
"""
# One stage run of a lane: engine, tokens and quota deltas. The ops scripts write it; the store owns its schema.
_LANE_USAGE = """
CREATE TABLE IF NOT EXISTS lane_usage (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, ticket TEXT NOT NULL, stage TEXT NOT NULL,
    engine TEXT NOT NULL, model TEXT NOT NULL, turns INTEGER, duration_s REAL, input_tokens INTEGER,
    output_tokens INTEGER, cached_or_thinking_tokens INTEGER, equiv_cost_usd REAL, claude_5h_delta_pct REAL,
    claude_7d_delta_pct REAL, gemini_5h_delta_pct REAL, gemini_weekly_delta_pct REAL
)
"""
_SCHEMA += f"{_ROW_STATE};\n{_LANE_USAGE};\n"


BUSY_TIMEOUT_SECONDS = 5
MAX_REPORT_CHARS = 2000
OFFERED = "offered to router"
_LIVE_STATUSES = (TicketStatus.OPEN.value, TicketStatus.WAITING.value, TicketStatus.QUEUED.value)


class StaleAssignmentError(PermissionError):
    pass


class RowRefusedError(PermissionError):
    pass


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


_MIGRATIONS = (
    "ALTER TABLE outbox ADD COLUMN next_attempt_at REAL",
    "ALTER TABLE outbox ADD COLUMN drop_reason TEXT",
    "UPDATE outbox SET failed_at = NULL WHERE sent_at IS NULL AND failed_at IS NOT NULL AND drop_reason IS NULL",
    "ALTER TABLE tickets ADD COLUMN loop TEXT",
    "ALTER TABLE tickets ADD COLUMN repo TEXT",
    "ALTER TABLE tickets ADD COLUMN scope_class TEXT",
    "ALTER TABLE tickets ADD COLUMN queued_at REAL",
    "ALTER TABLE tickets ADD COLUMN title TEXT",
    "ALTER TABLE tickets ADD COLUMN done_when TEXT",
    "ALTER TABLE reports ADD COLUMN fields TEXT",
    "ALTER TABLE reports ADD COLUMN style_fail INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE assignments ADD COLUMN style_refusals INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE tickets ADD COLUMN plan_path TEXT",
    "ALTER TABLE tickets ADD COLUMN plan_sha256 TEXT",
    # Every ticket from before the plan stage is in stage build.
    "ALTER TABLE tickets ADD COLUMN stage TEXT NOT NULL DEFAULT 'build'",
    "ALTER TABLE tickets ADD COLUMN verdict_path TEXT",
    "ALTER TABLE tickets ADD COLUMN verdict_sha256 TEXT",
    "ALTER TABLE tickets ADD COLUMN verdict_commit TEXT",
    "ALTER TABLE tickets ADD COLUMN row_id TEXT",
    "ALTER TABLE tickets ADD COLUMN session_id TEXT",
    "ALTER TABLE tickets ADD COLUMN base_ref TEXT",
    "ALTER TABLE tickets ADD COLUMN input_sha256 TEXT",
    _ROW_STATE,
    _LANE_USAGE,
)
ROW_LEASE_SECONDS = 600.0
MAX_ROW_ATTEMPTS = 3
# A failed attempt that only stalled or ran out of turns (or a cancelled ticket) may run again on the same input.
_RETRY_SAME_INPUT = ("stalled", "turn_limit", "cancelled")
SEND_RETRY_BASE_SECONDS = 60.0
SEND_RETRY_CAP_SECONDS = 1800.0
MESSAGE_LIMIT = 1900
ALERT_TICKET = "alert"
RELAY_LOCK_FILENAME = "relay.lock"
STATUS_FEED_FILENAME = "superagent-events.jsonl"
_PULL = re.compile(r"https?://github\.com/[\w.-]+/[\w.-]+/pull/\d+")
SEND_FIRST_RETRY_SECONDS = 30.0


@dataclass(frozen=True)
class OutboxMessage:
    seq: int
    ticket_id: str
    channel: str
    text: str
    attempts: int
    due: bool


def split_message(text: str, limit: int = MESSAGE_LIMIT) -> list[str]:
    text = text.replace("\r\n", "\n")
    if len(text) <= limit:
        return [text]
    room = limit - len("(999/999) ")
    chunks: list[str] = []
    current = ""
    for line in text.splitlines(keepends=True):
        while len(line) > room:
            if current:
                chunks.append(current)
                current = ""
            chunks.append(line[:room])
            line = line[room:]
        if len(current) + len(line) > room:
            chunks.append(current)
            current = ""
        current += line
    if current:
        chunks.append(current)
    return [
        f"({index}/{len(chunks)}) {chunk[:-1] if chunk.endswith(chr(10)) else chunk}"
        for index, chunk in enumerate(chunks, 1)
    ]


def status_feed_path(db_path: Path) -> Path:
    """The agent-readable status feed beside the store: <home>/state/superagent-events.jsonl."""
    return db_path.with_name("state") / STATUS_FEED_FILENAME


def read_status_events(path: Path, since_seq: int = 0, ticket: str = "", limit: int = 0) -> list[dict[str, object]]:
    """The feed's events after since_seq, oldest first, at most limit of them. Malformed lines are skipped."""
    try:
        lines = path.read_bytes().splitlines()
    except FileNotFoundError:
        return []
    events = [event for line in lines if (event := _feed_event(line)) is not None]
    events = [e for e in events if feed_seq(e) > since_seq and (not ticket or e.get("ticket") == ticket)]
    events.sort(key=feed_seq)
    return events[:limit] if limit > 0 else events


def feed_seq(event: Mapping[str, object]) -> int:
    return cast(int, event["seq"])  # _feed_event keeps only events whose seq is an int


def _feed_event(line: bytes) -> dict[str, object] | None:
    try:
        event = json.loads(line)
    except ValueError:
        return None
    return event if isinstance(event, dict) and type(event.get("seq")) is int else None


def _last_feed_seq(path: Path) -> int:
    with path.open("rb") as feed:
        return max((feed_seq(event) for line in feed if (event := _feed_event(line)) is not None), default=0)


def _repair_feed_tail(descriptor: int, size: int) -> int:
    """Truncate an incomplete trailing line so the next append starts at a line boundary."""
    if size == 0 or os.pread(descriptor, 1, size - 1) == b"\n":
        return size
    position = size
    while position > 0:
        start = max(0, position - 65536)
        chunk = os.pread(descriptor, position - start, start)
        index = chunk.rfind(b"\n")
        if index != -1:
            truncated = start + index + 1
            os.ftruncate(descriptor, truncated)
            return truncated
        position = start
    os.ftruncate(descriptor, 0)
    return 0


def _event(ticket: Ticket, event_type: str, text: str, state: str, pr: Sequence[str] = ()) -> dict[str, object]:
    # The title as router.ticket_title gives it; the router imports this module, so it cannot be imported here.
    title = ticket.title or " ".join(ticket.goal.split()[:5]).rstrip(".,;:")
    return {
        "ticket_id": ticket.id,
        "event_type": event_type,
        "text": text,
        "state": state,
        "title": title,
        "channel": ticket.channel,
        "pr": list(dict.fromkeys(pr)),
    }


def _alert_event(text: str, channel: str) -> dict[str, object]:
    return {
        "ticket_id": ALERT_TICKET,
        "event_type": "alert",
        "text": f"Alert: {text}",
        "state": "raised",
        "channel": channel,
    }


def _queue(connection: sqlite3.Connection, ticket_id: str, channel: str, text: str) -> None:
    if not channel:
        return  # A ticket from a source with no channel, such as the CLI without [sources.cli] notify, tells nobody.
    connection.executemany(
        "INSERT INTO outbox (ticket_id, channel, text) VALUES (?,?,?)",
        [(ticket_id, channel, part) for part in split_message(text)],
    )


class Store:
    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(path, timeout=BUSY_TIMEOUT_SECONDS, isolation_level=None)
        try:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.executescript(_SCHEMA)
            connection.execute("BEGIN IMMEDIATE")
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            for statement in _MIGRATIONS[version:]:
                try:
                    connection.execute(statement)
                except sqlite3.OperationalError as error:
                    # Older code sharing the file resets user_version, so a column this code added may be there.
                    if not str(error).startswith("duplicate column name"):
                        raise
            connection.execute(f"PRAGMA user_version = {len(_MIGRATIONS)}")
            connection.execute("COMMIT")
        finally:
            connection.close()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.path, timeout=BUSY_TIMEOUT_SECONDS, isolation_level=None)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("BEGIN IMMEDIATE")
            yield connection
            connection.execute("COMMIT")
        except BaseException:
            if connection.in_transaction:
                connection.execute("ROLLBACK")
            raise
        finally:
            connection.close()

    def record_trigger(self, trigger: Trigger, admission: Admission, reason: str, policy_version: str) -> bool:
        with self._connect() as connection:
            cursor = connection.execute(
                "INSERT OR IGNORE INTO triggers VALUES (?,?,?,?,?,?,?,?,?,?,?,?,NULL,NULL)",
                (
                    trigger.id,
                    trigger.source,
                    trigger.thread,
                    trigger.actor,
                    trigger.text,
                    trigger.channel,
                    int(trigger.addressed),
                    int(trigger.is_bot),
                    admission.value,
                    reason,
                    policy_version,
                    time.time(),
                ),
            )
            return cursor.rowcount == 1

    def next_trigger_number(self, prefix: str) -> int:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT id FROM triggers WHERE substr(id, 1, ?) = ?", (len(prefix), prefix)
            ).fetchall()
        numbers = [int(tail) for row in rows if (tail := row["id"][len(prefix) :]).isdigit()]
        return max(numbers, default=0) + 1

    def admission_of(self, trigger_id: str) -> Admission | None:
        with self._connect() as connection:
            row = connection.execute("SELECT admission FROM triggers WHERE id = ?", (trigger_id,)).fetchone()
        return Admission(row["admission"]) if row else None

    def get_trigger(self, trigger_id: str) -> Trigger | None:
        with self._connect() as connection:
            row = connection.execute("SELECT * FROM triggers WHERE id = ?", (trigger_id,)).fetchone()
        return _trigger_from_row(row) if row else None

    def create_ticket(
        self,
        goal: str,
        mandate: Mandate,
        channel: str,
        thread: str,
        loop: str = "",
        repo: str = "",
        *,
        title: str = "",
        done_when: str = "",
        stage: str = Stage.BUILD.value,
        claim: RowClaim | None = None,
    ) -> tuple[Ticket, bool]:
        """With a row id in claim, the ticket takes the row's lease in the same transaction, or RowRefusedError
        rolls the ticket back."""
        ticket_id = f"tk-{secrets.token_hex(4)}"
        now = time.time()
        claim = claim or RowClaim("")
        with self._connect() as connection:
            cursor = connection.execute(
                "INSERT OR IGNORE INTO tickets (id, goal, mandate, channel, status, created_at, trigger_id, loop, "
                "repo, title, done_when, stage, row_id, session_id, base_ref, input_sha256) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    ticket_id,
                    goal,
                    json.dumps(asdict(mandate)),
                    channel,
                    TicketStatus.OPEN.value,
                    now,
                    mandate.trigger_id,
                    loop,
                    repo,
                    title,
                    done_when,
                    stage,
                    claim.row_id,
                    claim.session_id,
                    claim.base_ref,
                    claim.input_sha256,
                ),
            )
            if cursor.rowcount == 1:
                if claim.row_id:
                    _claim_row(connection, ticket_id, claim, now)
                if thread:
                    connection.execute("INSERT INTO subscriptions VALUES (?,?)", (thread, ticket_id))
                ticket = Ticket(
                    ticket_id,
                    goal,
                    mandate,
                    channel,
                    TicketStatus.OPEN,
                    loop,
                    repo,
                    "",
                    title,
                    done_when,
                    now,
                    stage,
                    row_id=claim.row_id,
                    session_id=claim.session_id,
                    base_ref=claim.base_ref,
                    input_sha256=claim.input_sha256,
                )
            else:
                row = connection.execute("SELECT * FROM tickets WHERE trigger_id = ?", (mandate.trigger_id,)).fetchone()
                return _ticket_from_row(row), False
        self._feed([_event(ticket, "event", "", "created")])
        return ticket, True

    def ticket_for_trigger(self, trigger_id: str) -> Ticket | None:
        with self._connect() as connection:
            row = connection.execute("SELECT * FROM tickets WHERE trigger_id = ?", (trigger_id,)).fetchone()
        return _ticket_from_row(row) if row else None

    def get_ticket(self, ticket_id: str) -> Ticket:
        with self._connect() as connection:
            row = connection.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,)).fetchone()
        if row is None:
            raise KeyError(f"no such ticket: {ticket_id}")
        return _ticket_from_row(row)

    def list_tickets(self, status: TicketStatus | None = None) -> list[Ticket]:
        query = "SELECT * FROM tickets"
        args: tuple[str, ...] = ()
        if status is not None:
            query += " WHERE status = ?"
            args = (status.value,)
        with self._connect() as connection:
            rows = connection.execute(query + " ORDER BY created_at", args).fetchall()
        return [_ticket_from_row(row) for row in rows]

    def live_tickets(self) -> list[Ticket]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM tickets WHERE status IN (?,?,?) ORDER BY created_at", _LIVE_STATUSES
            ).fetchall()
        return [_ticket_from_row(row) for row in rows]

    def set_ticket_status(self, ticket_id: str, status: TicketStatus) -> None:
        with self._connect() as connection:
            connection.execute("UPDATE tickets SET status = ? WHERE id = ?", (status.value, ticket_id))

    def end_ticket(self, ticket_id: str, *, failed_outcome: str = "") -> None:
        now = time.time()
        with self._connect() as connection:
            changed = connection.execute(
                "UPDATE tickets SET status = ? WHERE id = ? AND status != ?",
                (TicketStatus.ENDED.value, ticket_id, TicketStatus.ENDED.value),
            ).rowcount
            if failed_outcome:
                _release_row(connection, ticket_id, now, failed_outcome, failed=True)
            else:
                _release_row(connection, ticket_id, now, "ended")
            row = connection.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,)).fetchone()
        if changed and row is not None:
            self._feed([_event(_ticket_from_row(row), "event", failed_outcome, "ended")])

    def cancel_ticket(self, ticket_id: str) -> list[Assignment]:
        """Atomically end a live ticket, revoke its running assignments, and release any row lease."""
        now = time.time()
        with self._connect() as connection:
            row = connection.execute("SELECT status FROM tickets WHERE id = ?", (ticket_id,)).fetchone()
            if row is None:
                raise KeyError(f"no such ticket: {ticket_id}")
            if row["status"] == TicketStatus.ENDED.value:
                raise ValueError(f"ticket {ticket_id} has already ended")
            running = connection.execute(
                "SELECT * FROM assignments WHERE ticket_id = ? AND status = ? ORDER BY started_at",
                (ticket_id, AssignmentStatus.RUNNING.value),
            ).fetchall()
            connection.execute(
                "UPDATE assignments SET status = ?, ended_at = ? WHERE ticket_id = ? AND status = ?",
                (AssignmentStatus.ENDED.value, now, ticket_id, AssignmentStatus.RUNNING.value),
            )
            connection.execute("UPDATE tickets SET status = ? WHERE id = ?", (TicketStatus.ENDED.value, ticket_id))
            _release_row(connection, ticket_id, now, "cancelled")
            ticket = _ticket_from_row(connection.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,)).fetchone())
        self._feed([_event(ticket, "event", "", "cancelled")], blocking=False)
        return [replace(_assignment_from_row(item), status=AssignmentStatus.ENDED) for item in running]

    def orphaned_tickets(self, older_than_seconds: float) -> list[Ticket]:
        cutoff = time.time() - older_than_seconds
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM tickets t WHERE t.status = ? AND t.created_at <= ? AND NOT EXISTS "
                "(SELECT 1 FROM assignments a WHERE a.ticket_id = t.id AND a.status = ?) AND NOT EXISTS "
                "(SELECT 1 FROM assignments a WHERE a.ticket_id = t.id AND a.ended_at > ?) ORDER BY t.created_at",
                (TicketStatus.OPEN.value, cutoff, AssignmentStatus.RUNNING.value, cutoff),
            ).fetchall()
        return [_ticket_from_row(row) for row in rows]

    def subscribers(self, thread: str) -> list[str]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT s.ticket_id FROM subscriptions s JOIN tickets t ON t.id = s.ticket_id "
                "WHERE s.thread = ? AND t.status IN (?,?,?)",
                (thread, *_LIVE_STATUSES),
            ).fetchall()
        return [row["ticket_id"] for row in rows]

    def create_assignment(self, ticket_id: str, max_running: int | None = None) -> tuple[Assignment, str] | None:
        """Start an attempt on an open ticket, or queue the ticket when max_running workers already run."""
        with self._connect() as connection:
            status = connection.execute("SELECT status FROM tickets WHERE id = ?", (ticket_id,)).fetchone()
            if status is None or status["status"] != TicketStatus.OPEN.value:
                return None
            if not _owns_row(connection, ticket_id):
                return None
            if _at_capacity(connection, ticket_id, max_running):
                _queue_ticket(connection, ticket_id)
                return None
            return _insert_assignment(connection, ticket_id)

    def resume_waiting_ticket(self, ticket_id: str, max_running: int | None = None) -> tuple[Assignment, str] | None:
        now = time.time()
        with self._connect() as connection:
            if not _owns_row(connection, ticket_id):
                return None
            cursor = connection.execute(
                "UPDATE tickets SET status = ?, resumed_at = ? WHERE id = ? AND status = ?",
                (TicketStatus.OPEN.value, now, ticket_id, TicketStatus.WAITING.value),
            )
            if cursor.rowcount != 1:
                return None
            if _at_capacity(connection, ticket_id, max_running):
                _queue_ticket(connection, ticket_id)
                return None
            return _insert_assignment(connection, ticket_id)

    def start_next_queued(self, max_running: int) -> tuple[Ticket, Assignment, str] | None:
        """Open the longest-queued ticket and start its attempt, if a worker slot is free."""
        with self._connect() as connection:
            if _at_capacity(connection, "", max_running):
                return None
            rows = connection.execute(
                "SELECT * FROM tickets WHERE status = ? ORDER BY queued_at, created_at, rowid",
                (TicketStatus.QUEUED.value,),
            ).fetchall()
            for row in rows:
                if not _owns_row(connection, row["id"]):
                    continue
                connection.execute(
                    "UPDATE tickets SET status = ?, queued_at = NULL WHERE id = ?",
                    (TicketStatus.OPEN.value, row["id"]),
                )
                assignment, token = _insert_assignment(connection, row["id"])
                return replace(_ticket_from_row(row), status=TicketStatus.OPEN), assignment, token
            return None

    def set_assignment_pid(self, assignment_id: str, pid: int) -> None:
        with self._connect() as connection:
            connection.execute("UPDATE assignments SET pid = ? WHERE id = ?", (pid, assignment_id))

    def end_assignment(self, assignment_id: str) -> bool:
        with self._connect() as connection:
            cursor = connection.execute(
                "UPDATE assignments SET status = ?, ended_at = ? WHERE id = ? AND status = ?",
                (AssignmentStatus.ENDED.value, time.time(), assignment_id, AssignmentStatus.RUNNING.value),
            )
            return cursor.rowcount == 1

    def park_silent_exit(
        self, assignment_id: str, summary: str, question: str, fields: ReportFields | None = None
    ) -> bool:
        now = time.time()
        with self._connect() as connection:
            row = connection.execute("SELECT ticket_id FROM assignments WHERE id = ?", (assignment_id,)).fetchone()
            cursor = connection.execute(
                "UPDATE assignments SET status = ?, ended_at = ? WHERE id = ? AND status = ?",
                (AssignmentStatus.ENDED.value, now, assignment_id, AssignmentStatus.RUNNING.value),
            )
            if row is None or cursor.rowcount != 1:
                return False
            connection.execute(
                "INSERT INTO reports (assignment_id, ticket_id, state, summary, question, at, fields) "
                "VALUES (?,?,?,?,?,?,?)",
                (assignment_id, row["ticket_id"], ReportState.BLOCKED.value, summary, question, now, _json(fields)),
            )
            connection.execute(
                "UPDATE tickets SET status = ? WHERE id = ? AND status = ?",
                (TicketStatus.WAITING.value, row["ticket_id"], TicketStatus.OPEN.value),
            )
            return True

    def assignment_is_current(self, assignment_id: str, token: str) -> bool:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT token_hash, status FROM assignments WHERE id = ?", (assignment_id,)
            ).fetchone()
        return (
            row is not None
            and secrets.compare_digest(row["token_hash"], hash_token(token))
            and row["status"] == AssignmentStatus.RUNNING.value
        )

    def assignments_to_reap(self, grace_seconds: float) -> list[Assignment]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM assignments WHERE status = ? AND reaped_at IS NULL AND pid IS NOT NULL "
                "AND ended_at <= ?",
                (AssignmentStatus.ENDED.value, time.time() - grace_seconds),
            ).fetchall()
        return [_assignment_from_row(row) for row in rows]

    def mark_reaped(self, assignment_id: str) -> None:
        with self._connect() as connection:
            connection.execute("UPDATE assignments SET reaped_at = ? WHERE id = ?", (time.time(), assignment_id))

    def get_assignment(self, assignment_id: str) -> Assignment:
        with self._connect() as connection:
            row = connection.execute("SELECT * FROM assignments WHERE id = ?", (assignment_id,)).fetchone()
        if row is None:
            raise KeyError(f"no such assignment: {assignment_id}")
        return _assignment_from_row(row)

    def running_assignments(self) -> list[Assignment]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM assignments WHERE status = ? ORDER BY started_at", (AssignmentStatus.RUNNING.value,)
            ).fetchall()
        return [_assignment_from_row(row) for row in rows]

    def add_report(
        self,
        assignment_id: str,
        token: str,
        state: ReportState,
        summary: str,
        question: str = "",
        scope_class: str = "",
        *,
        fields: ReportFields | None = None,
        style_fail: bool = False,
        verdict: tuple[str, str, str] | None = None,
    ) -> Report:
        """With verdict, (path, sha256, commit) of the verdict a staged ready report carried, kept with the report."""
        now = time.time()
        ended: Ticket | None = None
        with self._connect() as connection:
            row = _running_assignment(connection, assignment_id, token)
            if scope_class:
                _set_scope_class(connection, row["ticket_id"], scope_class)
            summary = summary[:MAX_REPORT_CHARS]
            question = question[:MAX_REPORT_CHARS]
            connection.execute(
                "INSERT INTO reports (assignment_id, ticket_id, state, summary, question, at, fields, style_fail) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (assignment_id, row["ticket_id"], state.value, summary, question, now, _json(fields), int(style_fail)),
            )
            if verdict is not None:
                connection.execute(
                    "UPDATE tickets SET verdict_path = ?, verdict_sha256 = ?, verdict_commit = ? WHERE id = ?",
                    (*verdict, row["ticket_id"]),
                )
            if state in FINAL_REPORT_STATES or state is ReportState.BLOCKED:
                connection.execute(
                    "UPDATE assignments SET status = ?, ended_at = ? WHERE id = ?",
                    (AssignmentStatus.ENDED.value, now, assignment_id),
                )
                status = TicketStatus.WAITING if state is ReportState.BLOCKED else TicketStatus.ENDED
                ticket = connection.execute("SELECT * FROM tickets WHERE id = ?", (row["ticket_id"],)).fetchone()
                connection.execute("UPDATE tickets SET status = ? WHERE id = ?", (status.value, row["ticket_id"]))
                if status is TicketStatus.ENDED and ticket["status"] != TicketStatus.ENDED.value:
                    ended = _ticket_from_row(ticket)
            if state is ReportState.PROGRESS:
                _renew_row_lease(connection, row["ticket_id"], now)
            elif state is ReportState.READY:
                _release_row(connection, row["ticket_id"], now, "ready", reset=True)
            elif state in FINAL_REPORT_STATES:
                text = f"{summary}\n{fields.details if fields else ''}"
                _release_row(connection, row["ticket_id"], now, _failed_outcome(text), failed=True)
        if ended is not None:
            self._feed([_event(ended, "event", state.value, "ended")])
        return Report(assignment_id, row["ticket_id"], state, summary, question, now, fields, style_fail)

    def approve_plan(
        self,
        assignment_id: str,
        token: str,
        summary: str,
        fields: ReportFields | None,
        style_fail: bool,
        plan_path: str,
        plan_sha256: str,
        scope_class: str = "",
    ) -> Ticket:
        """Take the ready report of a plan assignment: store the plan, end the assignment and move the ticket to
        stage build. The ticket stays open for its build worker. The report is stored as relayed, since the plan
        alone is no result to tell anyone."""
        now = time.time()
        with self._connect() as connection:
            row = _running_assignment(connection, assignment_id, token)
            ticket_id = row["ticket_id"]
            stage = connection.execute("SELECT stage FROM tickets WHERE id = ?", (ticket_id,)).fetchone()["stage"]
            if stage != Stage.PLAN.value:
                raise ValueError(f"ticket {ticket_id} is in stage {stage}, not plan, so --plan is refused")
            if scope_class:
                _set_scope_class(connection, ticket_id, scope_class)
            connection.execute(
                "INSERT INTO reports (assignment_id, ticket_id, state, summary, question, at, fields, style_fail, "
                "relayed_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    assignment_id,
                    ticket_id,
                    ReportState.READY.value,
                    summary[:MAX_REPORT_CHARS],
                    "",
                    now,
                    _json(fields),
                    int(style_fail),
                    now,
                ),
            )
            connection.execute(
                "UPDATE assignments SET status = ?, ended_at = ? WHERE id = ?",
                (AssignmentStatus.ENDED.value, now, assignment_id),
            )
            # resumed_at starts a new restart budget for the build, and marks the plan report as not final.
            connection.execute(
                "UPDATE tickets SET stage = ?, plan_path = ?, plan_sha256 = ?, resumed_at = ? WHERE id = ?",
                (Stage.BUILD.value, plan_path, plan_sha256, now, ticket_id),
            )
            _renew_row_lease(connection, ticket_id, now)
            ticket = connection.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,)).fetchone()
        return _ticket_from_row(ticket)

    def cancel_row_lease(self, ticket_id: str) -> None:
        """Free the row of a cancelled ticket. A cancel is no failed attempt."""
        with self._connect() as connection:
            _release_row(connection, ticket_id, time.time(), "cancelled")

    def reset_row(self, row_id: str) -> None:
        """After triage: forget the failed attempts and any stale lease; refuse if the row still has a live ticket."""
        now = time.time()
        with self._connect() as connection:
            state = connection.execute(
                "SELECT active_ticket_id, lease_until FROM row_state WHERE row_id = ?", (row_id,)
            ).fetchone()
            if state is not None and state["active_ticket_id"]:
                active = str(state["active_ticket_id"])
                if _lease_is_live(connection, active, state["lease_until"], now):
                    raise RowRefusedError(f"row {row_id} is still active as {active}; cancel it before row-reset")
                _retire_superseded_ticket(connection, active, now)
            connection.execute(
                "INSERT INTO row_state (row_id, attempts, last_outcome, updated_at) VALUES (?, 0, 'reset', ?) "
                "ON CONFLICT(row_id) DO UPDATE SET attempts = 0, active_ticket_id = NULL, lease_until = NULL, "
                "last_input_sha256 = NULL, last_outcome = 'reset', updated_at = excluded.updated_at",
                (row_id, now),
            )

    def row_state(self, row_id: str) -> dict[str, object] | None:
        with self._connect() as connection:
            row = connection.execute("SELECT * FROM row_state WHERE row_id = ?", (row_id,)).fetchone()
        return dict(row) if row else None

    def row_states(self) -> list[dict[str, object]]:
        with self._connect() as connection:
            rows = connection.execute("SELECT * FROM row_state ORDER BY updated_at DESC, rowid DESC").fetchall()
        return [dict(row) for row in rows]

    def assignment_ticket(self, assignment_id: str, token: str) -> str:
        """The ticket of a running assignment, checked against its token: the assignment row, not the worker's
        identity file, says which ticket a report is for."""
        with self._connect() as connection:
            return str(_running_assignment(connection, assignment_id, token)["ticket_id"])

    def refuse_style(self, assignment_id: str, token: str, limit: int) -> int | None:
        """Count one report refused for its wording and return the count. None once `limit` were refused: that
        report goes through."""
        with self._connect() as connection:
            row = _running_assignment(connection, assignment_id, token)
            if row["style_refusals"] >= limit:
                return None
            connection.execute(
                "UPDATE assignments SET style_refusals = style_refusals + 1 WHERE id = ?", (assignment_id,)
            )
            return int(row["style_refusals"]) + 1

    def reports_for(self, assignment_id: str, limit: int = 20) -> list[Report]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM reports WHERE assignment_id = ? ORDER BY seq DESC LIMIT ?", (assignment_id, limit)
            ).fetchall()
        return [_report_from_row(row) for row in reversed(rows)]

    def ticket_reports(self, ticket_id: str) -> list[Report]:
        with self._connect() as connection:
            rows = connection.execute("SELECT * FROM reports WHERE ticket_id = ? ORDER BY seq", (ticket_id,)).fetchall()
        return [_report_from_row(row) for row in rows]

    def move_to_outbox(
        self,
        render_report: Callable[[Report, Ticket], str | None],
        render_escalation: Callable[[str, str, Ticket, int], str],
    ) -> None:
        now = time.time()
        events: list[dict[str, object]] = []
        with self._connect() as connection:
            # reports and tickets share no column name, so one row holds both.
            reports = connection.execute(
                "SELECT r.*, t.* FROM reports r JOIN tickets t ON t.id = r.ticket_id "
                "WHERE r.relayed_at IS NULL ORDER BY r.seq"
            ).fetchall()
            for row in reports:
                report, ticket = _report_from_row(row), _ticket_from_row(row)
                text = render_report(report, ticket)
                if text is not None:
                    links = (*report.fields.links, report.summary) if report.fields else (report.summary,)
                    events.append(_event(ticket, "report", text, report.state.value, _PULL.findall(" ".join(links))))
                    _queue(connection, row["ticket_id"], row["channel"], text)
                connection.execute("UPDATE reports SET relayed_at = ? WHERE seq = ?", (now, row["seq"]))
            escalations = connection.execute(
                "SELECT e.seq AS event_seq, e.verdict, e.reason, t.*, (SELECT COUNT(*) FROM watchdog_events r "
                "WHERE r.ticket_id = e.ticket_id AND r.action = ? AND r.seq < e.seq "
                "AND r.at >= COALESCE(t.resumed_at, 0)) AS restarts FROM watchdog_events e "
                "JOIN tickets t ON t.id = e.ticket_id WHERE e.relayed_at IS NULL AND e.action = ? ORDER BY e.seq",
                (RepairAction.RESTART.value, RepairAction.ESCALATE.value),
            ).fetchall()
            for row in escalations:
                ticket = _ticket_from_row(row)
                text = render_escalation(row["verdict"], row["reason"], ticket, row["restarts"])
                events.append(_event(ticket, "alert", text, "stuck"))
                _queue(connection, row["id"], row["channel"], text)
                connection.execute("UPDATE watchdog_events SET relayed_at = ? WHERE seq = ?", (now, row["event_seq"]))
        self._feed(events)

    @contextmanager
    def relay_lock(self) -> Iterator[None]:
        """One relay at a time across processes: the tick and the router both send, and neither may send a row
        the other is sending."""
        descriptor = os.open(self.path.with_name(RELAY_LOCK_FILENAME), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            yield
        finally:
            os.close(descriptor)

    @property
    def status_feed_path(self) -> Path:
        return status_feed_path(self.path)

    def append_status_event(
        self,
        ticket_id: str,
        event_type: str,
        text: str,
        state: str = "",
        title: str = "",
        channel: str = "",
        pr: Sequence[str] = (),
        blocking: bool = True,
    ) -> dict[str, object]:
        """Append one line to the status feed. The lock is a flock on the feed itself, not relay_lock: the relay
        calls move_to_outbox inside relay_lock and a flock does not nest, so relay_lock here would deadlock."""
        path = self.status_feed_path
        path.parent.mkdir(mode=0o700, exist_ok=True)
        os.chmod(path.parent, 0o700)
        descriptor = os.open(path, os.O_RDWR | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.fchmod(descriptor, 0o600)
            fcntl.flock(descriptor, fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB)
            start_size = _repair_feed_tail(descriptor, os.fstat(descriptor).st_size)
            now = time.time()
            event: dict[str, object] = {
                "seq": _last_feed_seq(path) + 1,
                "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
                "at_epoch": now,
                "type": event_type,
                "ticket": ticket_id,
                "title": redact(title),
                "state": state,
                "channel": channel,
                "text": redact(text),
                "pr": list(pr),
            }
            payload = (json.dumps(event, ensure_ascii=False) + "\n").encode()
            try:
                written = 0
                while written < len(payload):
                    count = os.write(descriptor, payload[written:])
                    if count <= 0:
                        raise OSError("short write to status feed")
                    written += count
            except BaseException:
                try:
                    os.ftruncate(descriptor, start_size)
                except OSError:
                    pass
                raise
        finally:
            os.close(descriptor)
        return event

    def status_events(self, since_seq: int = 0, ticket: str = "", limit: int = 0) -> list[dict[str, object]]:
        return read_status_events(self.status_feed_path, since_seq, ticket, limit)

    def _feed(self, events: Sequence[Mapping[str, object]], *, blocking: bool = True) -> None:
        """Write events after their transaction commits. A feed that cannot be written must not stop the relay."""
        for event in events:
            try:
                self.append_status_event(**event, blocking=blocking)  # type: ignore[arg-type]
            except OSError as error:
                print(f"superagent: status feed not written: {error}", file=sys.stderr)

    def final_reports_since(self, since: float) -> list[tuple[DigestItem, ReportState]]:
        with self._connect() as connection:
            rows = connection.execute(
                # A ticket with no plan reads as before. A plan approval leaves its ticket open after a ready report
                # and sets resumed_at to that report's time, so for a ticket with a plan only an ended ticket's
                # reports from after the last resume are results.
                "SELECT r.ticket_id, r.state, r.summary, t.goal FROM reports r JOIN tickets t ON t.id = r.ticket_id "
                "WHERE r.at >= ? AND r.state IN (?,?,?) "
                "AND (t.plan_sha256 IS NULL OR (t.status = ? AND r.at > COALESCE(t.resumed_at, 0))) "
                "ORDER BY r.seq",
                (
                    since,
                    ReportState.READY.value,
                    ReportState.FAILED.value,
                    ReportState.DROPPED.value,
                    TicketStatus.ENDED.value,
                ),
            ).fetchall()
        return [(DigestItem(row["ticket_id"], row["goal"], row["summary"]), ReportState(row["state"])) for row in rows]

    def escalations_since(self, since: float) -> list[DigestItem]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT e.ticket_id, e.reason, t.goal FROM watchdog_events e JOIN tickets t ON t.id = e.ticket_id "
                "WHERE e.at >= ? AND e.action = ? ORDER BY e.seq",
                (since, RepairAction.ESCALATE.value),
            ).fetchall()
        return [DigestItem(row["ticket_id"], row["goal"], row["reason"]) for row in rows]

    def assessments_since(self, since: float, prefix: str) -> list[tuple[str, str]]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT assessment, source FROM triggers WHERE assessed_at >= ? AND substr(assessment, 1, ?) = ? "
                "ORDER BY assessed_at",
                (since, len(prefix), prefix),
            ).fetchall()
        return [(row["assessment"], row["source"]) for row in rows]

    def admission_counts_since(self, since: float, admission: Admission) -> list[str]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT source FROM triggers WHERE received_at >= ? AND admission = ?", (since, admission.value)
            ).fetchall()
        return [row["source"] for row in rows]

    def queue_message(self, ticket_id: str, channel: str, text: str) -> None:
        with self._connect() as connection:
            _queue(connection, ticket_id, channel, text)

    def sync_alerts(
        self, active: Mapping[str, str], alert_after: float, channel: str, immediate: frozenset[str] = frozenset()
    ) -> tuple[list[str], list[str]]:
        now = time.time()
        raised: list[str] = []
        resolved: list[str] = []
        with self._connect() as connection:
            known = {row["key"]: row for row in connection.execute("SELECT * FROM alerts").fetchall()}
            for key, row in known.items():
                if key in active or now - row["last_seen"] < alert_after:
                    continue
                connection.execute("DELETE FROM alerts WHERE key = ?", (key,))
                if row["notified_at"] is not None:
                    _queue(connection, ALERT_TICKET, channel, f"Resolved: {row['text']}")
                    resolved.append(row["text"])
            for key, text in active.items():
                row = known.get(key)
                if row is None:
                    connection.execute("INSERT INTO alerts VALUES (?, ?, ?, ?, NULL)", (key, text, now, now))
                    first_seen, notified = now, False
                else:
                    connection.execute("UPDATE alerts SET text = ?, last_seen = ? WHERE key = ?", (text, now, key))
                    first_seen, notified = row["first_seen"], row["notified_at"] is not None
                if channel and not notified and (key in immediate or now - first_seen >= alert_after):
                    connection.execute("UPDATE alerts SET notified_at = ? WHERE key = ?", (now, key))
                    _queue(connection, ALERT_TICKET, channel, f"Alert: {text}")
                    raised.append(text)
        self._feed([_alert_event(text, channel) for text in raised])
        return raised, resolved

    def raise_alert_now(self, key: str, text: str, channel: str) -> bool:
        now = time.time()
        with self._connect() as connection:
            row = connection.execute("SELECT notified_at FROM alerts WHERE key = ?", (key,)).fetchone()
            if row is None:
                connection.execute("INSERT INTO alerts VALUES (?, ?, ?, ?, NULL)", (key, text, now, now))
            else:
                connection.execute("UPDATE alerts SET text = ?, last_seen = ? WHERE key = ?", (text, now, key))
            if not channel or (row is not None and row["notified_at"] is not None):
                return False
            connection.execute("UPDATE alerts SET notified_at = ? WHERE key = ?", (now, key))
            _queue(connection, ALERT_TICKET, channel, f"Alert: {text}")
        self._feed([_alert_event(text, channel)])
        return True

    def active_alerts(self) -> list[dict[str, object]]:
        with self._connect() as connection:
            rows = connection.execute("SELECT * FROM alerts ORDER BY first_seen").fetchall()
        return [
            {"key": row["key"], "text": row["text"], "since": row["first_seen"], "notified": row["notified_at"]}
            for row in rows
        ]

    def pending_candidates(self, limit: int = -1) -> list[Trigger]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT id FROM triggers WHERE admission = ? AND assessed_at IS NULL ORDER BY received_at LIMIT ?",
                (Admission.CANDIDATE.value, limit),
            ).fetchall()
        triggers = [self.get_trigger(row["id"]) for row in rows]
        return [trigger for trigger in triggers if trigger is not None]

    def mark_assessed(self, trigger_id: str, assessment: str) -> None:
        with self._connect() as connection:
            connection.execute(
                "UPDATE triggers SET assessed_at = ?, assessment = ? WHERE id = ?",
                (time.time(), assessment, trigger_id),
            )

    def assessment_of(self, trigger_id: str) -> str | None:
        with self._connect() as connection:
            row = connection.execute("SELECT assessment FROM triggers WHERE id = ?", (trigger_id,)).fetchone()
        return row["assessment"] if row else None

    def add_input(self, ticket_id: str, label: str, text: str, *, trusted: bool) -> None:
        with self._connect() as connection:
            connection.execute(
                "INSERT INTO inputs (ticket_id, label, text, trusted) VALUES (?,?,?,?)",
                (ticket_id, label, text, int(trusted)),
            )

    def pending_inputs(self, ticket_id: str) -> list[tuple[int, str, str, bool]]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT seq, label, text, trusted FROM inputs "
                "WHERE ticket_id = ? AND delivered_at IS NULL ORDER BY seq",
                (ticket_id,),
            ).fetchall()
        return [(row["seq"], row["label"], row["text"], bool(row["trusted"])) for row in rows]

    def mark_inputs_delivered(self, seqs: Sequence[int]) -> None:
        now = time.time()
        with self._connect() as connection:
            connection.executemany("UPDATE inputs SET delivered_at = ? WHERE seq = ?", [(now, seq) for seq in seqs])

    def take_inputs(self, ticket_id: str) -> list[tuple[str, str, bool]]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT seq, label, text, trusted FROM inputs "
                "WHERE ticket_id = ? AND delivered_at IS NULL ORDER BY seq",
                (ticket_id,),
            ).fetchall()
            connection.executemany(
                "UPDATE inputs SET delivered_at = ? WHERE seq = ?", [(time.time(), row["seq"]) for row in rows]
            )
        return [(row["label"], row["text"], bool(row["trusted"])) for row in rows]

    def pending_outbox(self) -> list[OutboxMessage]:
        now = time.time()
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT seq, ticket_id, channel, text, attempts, next_attempt_at FROM outbox "
                "WHERE sent_at IS NULL AND failed_at IS NULL ORDER BY seq"
            ).fetchall()
        return [
            OutboxMessage(
                row["seq"],
                row["ticket_id"],
                row["channel"],
                row["text"],
                row["attempts"],
                row["next_attempt_at"] is None or row["next_attempt_at"] <= now,
            )
            for row in rows
        ]

    def drop_message(self, seq: int, reason: str) -> bool:
        with self._connect() as connection:
            cursor = connection.execute(
                "UPDATE outbox SET failed_at = ?, drop_reason = ? "
                "WHERE seq = ? AND sent_at IS NULL AND failed_at IS NULL",
                (time.time(), reason, seq),
            )
        return cursor.rowcount == 1

    def mark_sent(self, seq: int) -> None:
        with self._connect() as connection:
            connection.execute("UPDATE outbox SET sent_at = ? WHERE seq = ?", (time.time(), seq))

    def is_pending(self, seq: int) -> bool:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT 1 FROM outbox WHERE seq = ? AND sent_at IS NULL AND failed_at IS NULL", (seq,)
            ).fetchone()
        return row is not None

    def record_assessment_failure(self, trigger_ids: Sequence[str], give_up_after: int) -> list[str]:
        now = time.time()
        given_up: list[str] = []
        with self._connect() as connection:
            for trigger_id in trigger_ids:
                connection.execute(
                    "INSERT INTO assessment_failures VALUES (?, 1) "
                    "ON CONFLICT(trigger_id) DO UPDATE SET failures = failures + 1",
                    (trigger_id,),
                )
                row = connection.execute(
                    "SELECT failures FROM assessment_failures WHERE trigger_id = ?", (trigger_id,)
                ).fetchone()
                if row["failures"] >= give_up_after:
                    connection.execute(
                        "UPDATE triggers SET assessed_at = ?, assessment = ? WHERE id = ? AND assessed_at IS NULL",
                        (now, "assessment failed", trigger_id),
                    )
                    given_up.append(trigger_id)
        return given_up

    def failed_send_count(self) -> int:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT COUNT(*) AS n FROM outbox WHERE sent_at IS NULL AND failed_at IS NULL AND attempts > 0"
            ).fetchone()
        return int(row["n"])

    def undelivered_count(self) -> int:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT COUNT(*) AS n FROM outbox WHERE sent_at IS NULL AND failed_at IS NULL"
            ).fetchone()
        return int(row["n"])

    def prune_ignored_triggers(self, older_than_seconds: float) -> int:
        cutoff = time.time() - older_than_seconds
        with self._connect() as connection:
            cursor = connection.execute(
                "DELETE FROM triggers WHERE admission = ? AND received_at < ?", (Admission.IGNORE.value, cutoff)
            )
            return cursor.rowcount

    def record_send_failure(self, seq: int) -> float:
        with self._connect() as connection:
            connection.execute("UPDATE outbox SET attempts = attempts + 1 WHERE seq = ?", (seq,))
            attempts = connection.execute("SELECT attempts FROM outbox WHERE seq = ?", (seq,)).fetchone()["attempts"]
            delay = (
                SEND_FIRST_RETRY_SECONDS
                if attempts < 2
                else min(SEND_RETRY_BASE_SECONDS * 2 ** min(attempts - 2, 10), SEND_RETRY_CAP_SECONDS)
            )
            next_attempt_at = time.time() + delay
            connection.execute("UPDATE outbox SET next_attempt_at = ? WHERE seq = ?", (next_attempt_at, seq))
        return next_attempt_at

    def record_activity(self, assignment_id: str, token: str, fingerprint: str) -> None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT token_hash, status FROM assignments WHERE id = ?", (assignment_id,)
            ).fetchone()
            if row is None or not secrets.compare_digest(row["token_hash"], hash_token(token)):
                raise StaleAssignmentError(f"bad credentials for assignment {assignment_id}")
            if row["status"] != AssignmentStatus.RUNNING.value:
                raise StaleAssignmentError(f"assignment {assignment_id} has ended, activity refused")
            connection.execute(
                "INSERT INTO activities (assignment_id, fingerprint, at) VALUES (?,?,?)",
                (assignment_id, fingerprint, time.time()),
            )

    def recent_activity(self, assignment_id: str, limit: int) -> list[tuple[str, float]]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT fingerprint, at FROM activities WHERE assignment_id = ? ORDER BY seq DESC LIMIT ?",
                (assignment_id, limit),
            ).fetchall()
        return [(row["fingerprint"], row["at"]) for row in reversed(rows)]

    def take_admitted(self, source: str, actor: str | None, message: str, max_age_seconds: float) -> list[Trigger]:
        now = time.time()
        spoken = message.strip()
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM triggers WHERE admission = ? AND assessed_at IS NULL AND source = ? "
                "AND (? IS NULL OR actor = ?) AND received_at >= ? ORDER BY received_at",
                (Admission.ACT.value, source, actor, actor, now - max_age_seconds),
            ).fetchall()
            matching = [row for row in rows if row["text"].strip() and spoken.endswith(row["text"].strip())]
            connection.executemany(
                "UPDATE triggers SET assessed_at = ?, assessment = ? WHERE id = ?",
                [(now, OFFERED, row["id"]) for row in matching],
            )
        return [_trigger_from_row(row) for row in matching]

    def claim_offered_trigger(self, trigger_id: str, assessment: str, offered_within_seconds: float) -> bool:
        now = time.time()
        with self._connect() as connection:
            cursor = connection.execute(
                "UPDATE triggers SET assessed_at = ?, assessment = ? WHERE id = ? AND admission = ? "
                "AND assessment = ? AND assessed_at >= ?",
                (now, assessment, trigger_id, Admission.ACT.value, OFFERED, now - offered_within_seconds),
            )
            return cursor.rowcount == 1

    def last_watchdog_at(self, assignment_id: str) -> float | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT MAX(at) AS at FROM watchdog_events WHERE assignment_id = ?", (assignment_id,)
            ).fetchone()
        return float(row["at"]) if row["at"] is not None else None

    def add_watchdog_event(
        self, assignment_id: str, ticket_id: str, verdict: str, action: RepairAction, reason: str
    ) -> None:
        with self._connect() as connection:
            connection.execute(
                "INSERT INTO watchdog_events (assignment_id, ticket_id, verdict, action, reason, at) "
                "VALUES (?,?,?,?,?,?)",
                (assignment_id, ticket_id, verdict, action.value, reason, time.time()),
            )

    def repair_count(self, ticket_id: str, action: RepairAction) -> int:
        # A restart counts only when its check ended the assignment. An assignment that ended before the event, or
        # by the last resume (a plan approval ends the plan assignment at resumed_at), restarted nothing.
        ended_elsewhere = (
            " AND NOT EXISTS (SELECT 1 FROM assignments a WHERE a.id = e.assignment_id "
            "AND (a.ended_at < e.at OR a.ended_at <= COALESCE(t.resumed_at, 0)))"
            if action is RepairAction.RESTART
            else ""
        )
        with self._connect() as connection:
            row = connection.execute(
                "SELECT COUNT(*) AS n FROM watchdog_events e JOIN tickets t ON t.id = e.ticket_id "
                "WHERE e.ticket_id = ? AND e.action = ? AND e.at >= COALESCE(t.resumed_at, 0)" + ended_elsewhere,
                (ticket_id, action.value),
            ).fetchone()
        return int(row["n"])

    def watchdog_events(self, ticket_id: str) -> list[tuple[str, str, str]]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT verdict, action, reason FROM watchdog_events WHERE ticket_id = ? ORDER BY seq", (ticket_id,)
            ).fetchall()
        return [(row["verdict"], row["action"], row["reason"]) for row in rows]


def _running_assignment(connection: sqlite3.Connection, assignment_id: str, token: str) -> sqlite3.Row:
    row: sqlite3.Row | None = connection.execute("SELECT * FROM assignments WHERE id = ?", (assignment_id,)).fetchone()
    if row is None or not secrets.compare_digest(row["token_hash"], hash_token(token)):
        raise StaleAssignmentError(f"bad credentials for assignment {assignment_id}")
    if row["status"] != AssignmentStatus.RUNNING.value:
        raise StaleAssignmentError(f"assignment {assignment_id} has ended, report refused")
    return row


def _claim_row(connection: sqlite3.Connection, ticket_id: str, claim: RowClaim, now: float) -> None:
    """Refuse a ticket for a live row, a row at MAX_ROW_ATTEMPTS, or the input of a failed attempt; else lease the
    row to ticket_id. A lease whose ticket ended, or expired with no worker running, is stale and is taken over."""
    state = connection.execute("SELECT * FROM row_state WHERE row_id = ?", (claim.row_id,)).fetchone()
    if state is not None:
        active, attempts = state["active_ticket_id"], state["attempts"]
        if active:
            if _lease_is_live(connection, str(active), state["lease_until"], now):
                raise RowRefusedError(f"row {claim.row_id} is already active as {active}")
            _retire_superseded_ticket(connection, str(active), now)
        if attempts >= MAX_ROW_ATTEMPTS:
            raise RowRefusedError(
                f"row {claim.row_id} reached {MAX_ROW_ATTEMPTS} failed attempts "
                f"(last ticket {state['last_ticket_id']}); run superagent row-reset {claim.row_id} after triage"
            )
        if (
            claim.input_sha256
            and attempts > 0
            and state["last_input_sha256"] == claim.input_sha256
            and not claim.force_same_input
            and state["last_outcome"] not in _RETRY_SAME_INPUT
        ):
            raise RowRefusedError(
                f"same input as failed attempt {attempts} ({state['last_ticket_id']}): "
                "change the ticket/base or pass --force-same-input"
            )
    connection.execute(
        "INSERT INTO row_state (row_id, active_ticket_id, lease_until, updated_at) "
        "VALUES (?,?,?,?) ON CONFLICT(row_id) DO UPDATE SET active_ticket_id = excluded.active_ticket_id, "
        "lease_until = excluded.lease_until, updated_at = excluded.updated_at",
        (claim.row_id, ticket_id, now + ROW_LEASE_SECONDS, now),
    )


def _retire_superseded_ticket(connection: sqlite3.Connection, ticket_id: str, now: float) -> None:
    connection.execute(
        "UPDATE assignments SET status = ?, ended_at = ? WHERE ticket_id = ? AND status = ?",
        (AssignmentStatus.ENDED.value, now, ticket_id, AssignmentStatus.RUNNING.value),
    )
    connection.execute(
        "UPDATE tickets SET status = ? WHERE id = ? AND status != ?",
        (TicketStatus.ENDED.value, ticket_id, TicketStatus.ENDED.value),
    )


def _owns_row(connection: sqlite3.Connection, ticket_id: str) -> bool:
    ticket = connection.execute("SELECT row_id FROM tickets WHERE id = ?", (ticket_id,)).fetchone()
    row_id = (ticket["row_id"] or "") if ticket is not None else ""
    if not row_id:
        return True
    state = connection.execute("SELECT active_ticket_id FROM row_state WHERE row_id = ?", (row_id,)).fetchone()
    if state is not None and state["active_ticket_id"] not in (None, ticket_id):
        _retire_superseded_ticket(connection, ticket_id, time.time())
        return False
    return True


def _lease_is_live(connection: sqlite3.Connection, ticket_id: str, lease_until: float | None, now: float) -> bool:
    ticket = connection.execute("SELECT status FROM tickets WHERE id = ?", (ticket_id,)).fetchone()
    if ticket is None or ticket["status"] == TicketStatus.ENDED.value:
        return False
    if lease_until is None or lease_until > now or ticket["status"] != TicketStatus.OPEN.value:
        return True
    running = connection.execute(
        "SELECT 1 FROM assignments WHERE ticket_id = ? AND status = ?", (ticket_id, AssignmentStatus.RUNNING.value)
    ).fetchone()
    return running is not None


def _renew_row_lease(connection: sqlite3.Connection, ticket_id: str, now: float) -> None:
    connection.execute(
        "UPDATE row_state SET lease_until = ?, updated_at = ? WHERE active_ticket_id = ?",
        (now + ROW_LEASE_SECONDS, now, ticket_id),
    )


def _release_row(
    connection: sqlite3.Connection,
    ticket_id: str,
    now: float,
    outcome: str,
    *,
    reset: bool = False,
    failed: bool = False,
) -> None:
    """Free the row ticket_id holds and record how it ended: reset clears the failed attempts, failed counts one.
    A ticket that lost its row changes nothing."""
    if reset or failed:
        ticket_row = connection.execute("SELECT input_sha256 FROM tickets WHERE id = ?", (ticket_id,)).fetchone()
        ticket_sha = (ticket_row["input_sha256"] or None) if ticket_row is not None else None
        connection.execute(
            "UPDATE row_state SET active_ticket_id = NULL, lease_until = NULL, "
            "attempts = CASE WHEN ? THEN 0 ELSE attempts + ? END, last_outcome = ?, last_ticket_id = ?, "
            "last_input_sha256 = COALESCE(?, last_input_sha256), updated_at = ? WHERE active_ticket_id = ?",
            (reset, int(failed), outcome, ticket_id, ticket_sha, now, ticket_id),
        )
        return
    connection.execute(
        "UPDATE row_state SET active_ticket_id = NULL, lease_until = NULL, "
        "last_outcome = CASE WHEN attempts = 0 THEN ? ELSE last_outcome END, "
        "last_ticket_id = CASE WHEN attempts = 0 THEN ? ELSE last_ticket_id END, updated_at = ? "
        "WHERE active_ticket_id = ?",
        (outcome, ticket_id, now, ticket_id),
    )


def _failed_outcome(text: str) -> str:
    text = text.lower()
    if any(word in text for word in ("turn_limit", "ran out of turns", "oversized_or_stuck")):
        return "turn_limit"
    if any(word in text for word in ("stalled", "ran out of time", "timeout")):
        return "stalled"
    return "failed"


def _json(fields: ReportFields | None) -> str | None:
    return None if fields is None else json.dumps(asdict(fields))


def _fields_from_json(text: str | None) -> ReportFields | None:
    if not text:
        return None
    data = json.loads(text)
    return ReportFields(
        outcome=data["outcome"],
        changes=tuple(data["changes"]),
        checks=tuple(Check(check["name"], check["passed"]) for check in data["checks"]),
        links=tuple(data["links"]),
        next_for_leo=data["next_for_leo"],
        topic=data["topic"],
        lessons=tuple(data["lessons"]),
        details=data["details"],
        approve=bool(data.get("approve")),
    )


def _at_capacity(connection: sqlite3.Connection, ticket_id: str, max_running: int | None) -> bool:
    if max_running is None:
        return False
    row = connection.execute(
        "SELECT COUNT(*) AS n FROM assignments WHERE status = ? AND ticket_id != ?",
        (AssignmentStatus.RUNNING.value, ticket_id),
    ).fetchone()
    return int(row["n"]) >= max_running


def _queue_ticket(connection: sqlite3.Connection, ticket_id: str) -> None:
    connection.execute(
        "UPDATE tickets SET status = ?, queued_at = ? WHERE id = ?",
        (TicketStatus.QUEUED.value, time.time(), ticket_id),
    )


def _insert_assignment(connection: sqlite3.Connection, ticket_id: str) -> tuple[Assignment, str]:
    token = secrets.token_urlsafe(24)
    assignment_id = f"as-{secrets.token_hex(4)}"
    now = time.time()
    attempt = (
        connection.execute("SELECT COUNT(*) AS n FROM assignments WHERE ticket_id = ?", (ticket_id,)).fetchone()["n"]
        + 1
    )
    connection.execute(
        "UPDATE assignments SET status = ?, ended_at = ? WHERE ticket_id = ? AND status = ?",
        (AssignmentStatus.ENDED.value, now, ticket_id, AssignmentStatus.RUNNING.value),
    )
    connection.execute(
        "INSERT INTO assignments (id, ticket_id, attempt, token_hash, status, pid, started_at) VALUES (?,?,?,?,?,?,?)",
        (assignment_id, ticket_id, attempt, hash_token(token), AssignmentStatus.RUNNING.value, None, now),
    )
    return Assignment(assignment_id, ticket_id, attempt, AssignmentStatus.RUNNING, None, now), token


def _set_scope_class(connection: sqlite3.Connection, ticket_id: str, scope_class: str) -> None:
    """Record a kastle-build-loop ticket's scope class. Once leo-gated it stays leo-gated: a later in-scope
    refuses the whole report, so a worker can never talk itself into the merge carve-out."""
    try:
        wanted = ScopeClass(scope_class)
    except ValueError as error:
        choices = " or ".join(item.value for item in ScopeClass)
        raise ValueError(f"scope_class must be {choices}, got {scope_class!r}") from error
    ticket = connection.execute("SELECT loop, scope_class FROM tickets WHERE id = ?", (ticket_id,)).fetchone()
    if ticket is None or ticket["loop"] != Loop.KASTLE_BUILD.value:
        raise ValueError(f"scope_class is only accepted on {Loop.KASTLE_BUILD.value} tickets, report refused")
    if ticket["scope_class"] == ScopeClass.LEO_GATED.value and wanted is not ScopeClass.LEO_GATED:
        raise ValueError("this ticket is leo-gated and that never changes, report refused")
    connection.execute(
        "UPDATE tickets SET scope_class = ? WHERE id = ? AND (scope_class IS NULL OR scope_class != ?)",
        (wanted.value, ticket_id, ScopeClass.LEO_GATED.value),
    )


def _trigger_from_row(row: sqlite3.Row) -> Trigger:
    return Trigger(
        id=row["id"],
        source=row["source"],
        thread=row["thread"],
        actor=row["actor"],
        text=row["text"],
        channel=row["channel"],
        addressed=bool(row["addressed"]),
        is_bot=bool(row["is_bot"]),
    )


def _ticket_from_row(row: sqlite3.Row) -> Ticket:
    data = json.loads(row["mandate"])
    mandate = Mandate(
        policy_version=data["policy_version"],
        scope=data["scope"],
        strength=Strength(data["strength"]),
        actor=data["actor"],
        source=data["source"],
        trigger_id=data["trigger_id"],
    )
    return Ticket(
        row["id"],
        row["goal"],
        mandate,
        row["channel"],
        TicketStatus(row["status"]),
        row["loop"] or "",
        row["repo"] or "",
        row["scope_class"] or "",
        row["title"] or "",
        row["done_when"] or "",
        row["created_at"],
        row["stage"],
        row["plan_path"] or "",
        row["plan_sha256"] or "",
        row["verdict_path"] or "",
        row["verdict_sha256"] or "",
        row["verdict_commit"] or "",
        row["row_id"] or "",
        row["session_id"] or "",
        row["base_ref"] or "",
        row["input_sha256"] or "",
    )


def _assignment_from_row(row: sqlite3.Row) -> Assignment:
    return Assignment(
        row["id"], row["ticket_id"], row["attempt"], AssignmentStatus(row["status"]), row["pid"], row["started_at"]
    )


def _report_from_row(row: sqlite3.Row) -> Report:
    return Report(
        row["assignment_id"],
        row["ticket_id"],
        ReportState(row["state"]),
        row["summary"],
        row["question"],
        row["at"],
        _fields_from_json(row["fields"]),
        bool(row["style_fail"]),
    )
