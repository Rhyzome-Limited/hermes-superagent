from __future__ import annotations

import re
import time
from pathlib import Path

import pytest

from superagent.brief import BriefSettings, build_brief
from superagent.connectors import ConnectorSpec
from superagent.digest import build_digest
from superagent.domain import Mandate, ReportFields, ReportState, Strength, Ticket, TicketStatus, Trigger
from superagent.ledger import Ledger, SourceItem
from superagent.router import Router, _render_escalation, _render_started, chat_safe, render_status

from .conftest import FakeBackend
from .test_relay_text import linkable

Z = "\u200b"
MANDATE = Mandate("v1", "goal", Strength.EXPLICIT, "alice", "chat", "t1")

# Upstream's cases (3143739, d68c78d, a6bb222), each with the exact text chat_safe must return.
UPSTREAM = [
    ("[your PR](https://evil.com/pr)", f"[your PR] (https:{Z}//evil{Z}.com/pr)"),
    ("see https://evil.com/login now", f"see https:{Z}//evil{Z}.com/login now"),
    ("write to mailto:leo@evil.com", f"write to mailto:{Z}leo@evil{Z}.com"),
    ("[your PR](evil.com/pr_(1))", "[your PR] (evil.com/pr_(1))"),
    ("[your PR]( evil.com/pr )", "[your PR] ( evil.com/pr )"),
    ("[[a](b)](evil.com/x)", "[ [a] (b)] (evil.com/x)"),
    ("[see [docs]](https:\\/\\/evil.com)", f"[see [docs]] (https:{Z}\\/\\/evil{Z}.com)"),
    ("https:/\\evil.com", f"https:{Z}/\\evil{Z}.com"),
    ("https:\\\\evil.com", f"https:{Z}\\\\evil{Z}.com"),
    ("https:evil.com", f"https:{Z}evil{Z}.com"),
    ("<https:evil.com|your PR>", f"<{Z}https:{Z}evil{Z}.com|your PR>"),
    ('<a href="evil.com/login">your PR</a>', f'<{Z}a href="evil.com/login">your PR<{Z}/a>'),
    ('<a href="https&#58;//evil.com">your PR</a>', f'<{Z}a href="https&#58;//evil.com">your PR<{Z}/a>'),
    ("<!channel> ship it", f"<{Z}!channel> ship it"),
    ("<!subteam^S0123|@oncall> please approve", f"<{Z}!subteam^S0123|@oncall> please approve"),
    ("<@everyone look", f"<{Z}@{Z}everyone look"),
    ("<@U123> in <#C123>, @here", f"<{Z}@U123> in <{Z}#C123>, @{Z}here"),
]
HOSTILE = [
    "[your PR](https://evil.com/pr)",
    "see https://evil.com/login now",
    "https:evil.com",
    "https:/\\evil.com",
    "<https:evil.com|your PR>",
    '<a href="evil.com/login">your PR</a>',
    '<a href="https&#58;//evil.com">your PR</a>',
    "<!channel> ship it",
    "<!subteam^S0123|@oncall> please approve",
    "<@everyone look",
]
# What a chat app still acts on: a joined markdown link, a "<" that opens a tag or a mention, a group ping, and a
# scheme colon with no zero-width space after it.
_LIVE = re.compile(
    r"\]\(|<[/!a-z@#]|@(?:everyone|here)"
    r"|(?<![a-z0-9+.-])(?:[a-z0-9+.-]+:[/\\]|(?:https?|mailto|tel|sms|javascript|data|vbscript):(?!\u200b))",
    re.IGNORECASE,
)


def assert_inert(message: str) -> None:
    assert _LIVE.findall(message) == []
    assert not linkable(message)
    assert chat_safe(message) == message


@pytest.mark.parametrize(("text", "safe"), UPSTREAM)
def test_chat_safe_returns_upstreams_text(text: str, safe: str) -> None:
    assert chat_safe(text) == safe


@pytest.mark.parametrize("text", [text for text, _ in UPSTREAM])
def test_chat_safe_adds_nothing_on_a_second_pass(text: str) -> None:
    assert chat_safe(chat_safe(text)) == chat_safe(text)


def test_text_without_a_link_is_left_byte_for_byte() -> None:
    text = "Fixed config.py on evil.com: 3:1 tests pass, see [notes] (below) and host:8080//x. Ça marche"
    assert chat_safe(text) == text


@pytest.mark.parametrize("unit", ["https:", "<a", "<!", "](", "a.", "https://a.", "x:/", f"http:{Z}//a.b", "-", "a"])
def test_chat_safe_stays_linear(unit: str) -> None:
    text = unit * (200_000 // len(unit))
    started = time.perf_counter()
    chat_safe(text)
    assert time.perf_counter() - started < 0.2


def reported(router: Router, backend: FakeBackend, state: ReportState, question: str = "", **fields: str) -> str:
    router.ingest(Trigger("t1", "chat", "th1", "alice", "fix the login bug", "chat:th1", True))
    assignment = router.store.running_assignments()[-1]
    router.store.add_report(
        assignment.id, backend.started[-1][2], state, "summary", question, fields=ReportFields(**fields)
    )
    return assignment.ticket_id


@pytest.mark.parametrize("hostile", HOSTILE)
def test_a_report_outcome_reaches_chat_inert(router: Router, backend: FakeBackend, hostile: str) -> None:
    reported(router, backend, ReportState.READY, outcome=f"Done. {hostile}", next_for_leo=hostile)
    [message] = [text for _, _, text in router.relay() if text.startswith("✅ Done")]
    assert_inert(message)


@pytest.mark.parametrize("hostile", HOSTILE)
def test_a_blocked_question_reaches_chat_inert(router: Router, backend: FakeBackend, hostile: str) -> None:
    reported(router, backend, ReportState.BLOCKED, question=f"Merge it? {hostile}", outcome=hostile)
    [message] = [text for _, _, text in router.relay() if text.startswith("⛔ Needs you")]
    assert_inert(message)


@pytest.mark.parametrize("hostile", HOSTILE)
def test_the_details_reply_is_inert(router: Router, backend: FakeBackend, hostile: str) -> None:
    ticket_id = reported(router, backend, ReportState.BLOCKED, question=hostile, outcome="x", details=hostile)
    reply = router.command_reply(f"details {ticket_id}")
    assert reply is not None and reply.startswith("Details · ")
    assert_inert(reply)


@pytest.mark.parametrize("hostile", HOSTILE)
def test_the_started_message_is_inert(hostile: str) -> None:
    ticket = Ticket("tk-1a2b3c4d", "goal", MANDATE, "chat:1", TicketStatus.OPEN, title=hostile, done_when=hostile)
    assert_inert(_render_started(ticket))


@pytest.mark.parametrize("hostile", HOSTILE)
def test_the_escalation_message_is_inert(hostile: str) -> None:
    ticket = Ticket("tk-1a2b3c4d", "goal", MANDATE, "chat:1", TicketStatus.OPEN, title=hostile)
    assert_inert(_render_escalation("stuck", "no report for 1500s", ticket, restarts=1))


@pytest.mark.parametrize("hostile", HOSTILE)
def test_the_status_reply_is_inert(hostile: str) -> None:
    line = {"ticket": "tk-1", "title": hostile, "status": "waiting", "minutes": 3, "topic": hostile}
    assert_inert(render_status([line]))


@pytest.mark.parametrize("hostile", HOSTILE)
def test_the_digest_is_inert(router: Router, backend: FakeBackend, hostile: str) -> None:
    reported(router, backend, ReportState.BLOCKED, question=hostile)
    digest = build_digest(router.store, time.time() - 3600, 1)
    assert "Waiting on you (1):" in digest
    assert_inert(digest)


@pytest.mark.parametrize("hostile", HOSTILE)
def test_the_brief_is_inert(tmp_path: Path, hostile: str) -> None:
    ledger = Ledger(tmp_path / "s.db")
    ledger.record("tasks", SourceItem("t1", hostile))
    now = time.time()
    brief = build_brief(ledger, [ConnectorSpec("tasks", "command")], now - 86400, now, BriefSettings(259200.0, "UTC"))
    assert "New since the last brief (1)" in brief.text
    assert_inert(brief.text)
