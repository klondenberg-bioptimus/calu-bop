"""Sessions take part in ARC: two scripted sessions chat through one in-memory store.

Each session is a real `Session` with the scripted runner (`calu.claude.fake_runner`) and
the rule-based fake checkers. The two share a `MemoryArcStore`, whose callbacks stand for
PostgreSQL's notifications (`arc_message`, `arc_changed`). Nothing leaves `tmp_path`, and
no model or database is used.
"""

from pathlib import Path
from typing import Any

import anyio
import pytest

from calu.arc.link import NEW
from calu.arc.memory import MemoryArcStore
from calu.arc.model import Wake
from calu.claude.runner import Fork
from calu.protocol.messages import ArcMessage, ChatSendParams, TurnResult, UserInput
from calu.session import Session
from calu.session.arc_link import ARC_LABEL
from tests.unit.helpers import Recorder, make_session

pytestmark = pytest.mark.anyio


def joined(
    tmp_path: Path, name: str, turns: list[list[dict[str, Any]]], store: MemoryArcStore
) -> tuple[Session, Recorder]:
    """Build a session in its own directory whose ARC link uses `store`.

    The store's callbacks make the session read its channels, as the notifications do.
    """
    directory = tmp_path / name
    directory.mkdir()
    session, rec, _ = make_session(directory, turns)
    session.arc.store = store
    store.on_message(lambda _channel, _message: session.arc_changed())
    store.on_changed(session.arc_changed)
    return session, rec


async def until(condition: Any, what: str, timeout: float = 5) -> None:
    """Wait until `condition()` holds; raise TimeoutError if it is still false after `timeout` s.

    The error's message is `what`, so a failing test says which wait it was.
    """
    try:
        with anyio.fail_after(timeout):
            while not condition():
                await anyio.sleep(0.01)
    except TimeoutError as exc:
        raise TimeoutError(f"still false after {timeout} s: {what}") from exc


def entries(session: Session) -> list[str]:
    """The summaries of the ARC entries in the session's chat log, oldest first."""
    turns = [
        *session.context.turns,
        *([session.context.current] if session.context.current else []),
    ]
    return [step.summary for turn in turns for step in turn.steps if step.tool_name == ARC_LABEL]


async def test_an_agents_line_reaches_an_idle_session_that_wakes_for_all(tmp_path: Path):
    store = MemoryArcStore()
    backend, backend_rec = joined(
        tmp_path, "backend", [[{"text": "Done.\n/arc #dev I have pushed to main"}]], store
    )
    frontend, frontend_rec = joined(tmp_path, "frontend", [[{"text": "I will pull it."}]], store)
    sent: ArcMessage | None = None
    async with anyio.create_task_group() as tg:
        await backend.start(tg, session_id="conv-a")
        await frontend.start(tg, session_id="conv-b")
        await store.join("#dev", "backend", by="cli:kai", conversation="conv-a")
        await store.join("#dev", "frontend", by="cli:kai", conversation="conv-b", wake="all")

        await backend.send_chat(ChatSendParams(text="Push your change and tell the others."))
        (posted,) = await backend_rec.wait_for(ArcMessage)
        sent = posted
        assert (posted.channel, posted.nick, posted.text, posted.own) == (
            "#dev",
            "backend",
            "I have pushed to main",
            True,
        )
        # The idle frontend session started a turn of its own for the line.
        await frontend_rec.wait_for(TurnResult)
        await until(lambda: frontend_rec.of(ArcMessage), "frontend shows the line")
        await backend.stop()
        await frontend.stop()

    # The line reached Claude as a message not from the user, with the channel's notes.
    (note,) = [e for e in frontend_rec.of(UserInput) if e.source != "user"]
    assert 'You are in the chat channel #dev as "frontend"' in note.text
    assert NEW + "\n#dev <backend, an agent> I have pushed to main" in note.text
    (shown,) = frontend_rec.of(ArcMessage)
    assert (shown.nick, shown.sender, shown.own) == ("backend", "agent", False)

    # Both chat logs hold the line as an ARC entry, never as the user's words.
    (posted,) = entries(backend)
    assert posted.startswith("In the ARC channel #dev Claude, this session's agent, wrote: ")
    (received,) = entries(frontend)
    assert received.startswith("In the ARC channel #dev the agent backend wrote: ")
    turns = [*frontend.context.turns, *filter(None, [frontend.context.current])]
    assert all("I have pushed to main" not in text for t in turns for text in t.user_inputs)

    # The line counts as read: a new run of frontend is not told it again.
    (member,) = await store.memberships("conv-b")
    assert sent is not None and member.read_through == sent.id


async def test_a_message_waits_for_the_next_checked_tool_call_when_wake_is_off(tmp_path: Path):
    store = MemoryArcStore()
    turns: list[list[dict[str, Any]]] = [
        [{"tool": "Bash", "input": {"command": "make"}, "result": "ok"}, {"text": "Built."}]
    ]
    session, rec = joined(tmp_path, "s", turns, store)
    async with anyio.create_task_group() as tg:
        await session.start(tg, session_id="conv-a")
        await store.join("#dev", "backend", by="cli:kai", conversation="conv-a", wake="off")
        kai = await store.join("#dev", "kai", by="cli:kai", user_name="kai", wake="off")
        await store.post(kai.id, "backend: rebase before you go on")
        await anyio.sleep(0.2)
        assert rec.of(TurnResult) == []  # off: even a person's message starts no turn

        await session.send_chat(ChatSendParams(text="Build it."))
        await rec.wait_for(TurnResult)
        await until(lambda: rec.of(ArcMessage), "the line is shown")
        await session.stop()

    (note,) = [e for e in rec.of(UserInput) if e.source != "user"]
    assert "#dev <kai, a person> backend: rebase before you go on" in note.text
    # kai's join is an event of the channel: it travels with the same note.
    assert [(m.kind, m.text) for m in rec.of(ArcMessage)] == [
        ("join", "joined"),
        ("say", "backend: rebase before you go on"),
    ]
    event, line = entries(session)
    assert event.startswith("In the ARC channel #dev the person kai caused the event: ")
    assert line.startswith("In the ARC channel #dev the person kai wrote: ")


async def test_a_mention_wakes_and_agents_wake_each_other_only_so_often(tmp_path: Path):
    store = MemoryArcStore()
    session, rec = joined(tmp_path, "s", [[{"text": "Ok."}]] * 6, store)
    session.config.arc.wake_turns = 2
    async with anyio.create_task_group() as tg:
        await session.start(tg, session_id="conv-a")
        await store.join("#dev", "backend", by="cli:kai", conversation="conv-a")
        other = await store.join("#dev", "frontend", by="cli:kai", conversation="conv-b")

        await store.post(other.id, "the build is green")  # no mention: nothing starts
        await anyio.sleep(0.2)
        assert rec.of(TurnResult) == []
        for n in range(3):
            await store.post(other.id, f"@backend question {n}")
            await anyio.sleep(0.3)
        # Two turns, then the limit; the third mention waits for the next turn.
        assert len(rec.of(TurnResult)) == 2
        await session.send_chat(ChatSendParams(text="Go on."))
        await rec.wait_for(TurnResult, 3)
        await session.stop()


async def test_a_person_joins_the_session_in_from_its_chat_and_a_fork_follows(tmp_path: Path):
    store = MemoryArcStore()
    session, _rec = joined(tmp_path, "proj", [[{"text": "Hi."}], [{"text": "Hi again."}]], store)
    async with anyio.create_task_group() as tg:
        await session.start(tg, session_id="conv-a")
        result = await session.arc_command("join #dev as backend wake all", "vscode")
        assert (result.ok, result.text) == (True, "This session is in #dev as backend, wake all")
        refused = await session.arc_command("join #dev", "vscode")
        assert not refused.ok and "already" in refused.text
        await session.stop()

        # A fork of the conversation joins the channel under a numbered nick.
        await session.start(tg, resume_id="conv-a", fork=Fork(), session_id="conv-fork")
        await until(lambda: len(store.people) == 2, "the fork joined")
        await session.stop()

    (origin, fork) = await store.members("#dev")
    assert (origin.conversation, fork.conversation, fork.nick, fork.wake) == (
        "conv-a",
        "conv-fork",
        "backend-2",
        "all",
    )
    assert fork.joined_by == "fork:conv-a"


async def test_a_subagents_text_is_not_read_for_arc_lines(tmp_path: Path):
    store = MemoryArcStore()
    turns: list[list[dict[str, Any]]] = [
        [
            {
                "agent": {
                    "description": "helper",
                    "actions": [{"text": "/arc #dev I am a subagent"}],
                }
            },
            {"text": "Done."},
        ]
    ]
    session, rec = joined(tmp_path, "s", turns, store)
    async with anyio.create_task_group() as tg:
        await session.start(tg, session_id="conv-a")
        await store.join("#dev", "backend", by="cli:kai", conversation="conv-a", wake="off")
        await session.send_chat(ChatSendParams(text="Delegate it."))
        await rec.wait_for(TurnResult)
        await anyio.sleep(0.1)
        await session.stop()
    assert [line.kind for line in store.lines] == ["join"]
    assert rec.of(ArcMessage) == []


@pytest.mark.parametrize("wake", ["off", "mention", "all"])
async def test_without_a_store_a_session_runs_as_before(tmp_path: Path, wake: Wake):
    session, rec, _ = make_session(tmp_path, [[{"text": "/arc #dev hello"}]])
    result = None
    async with anyio.create_task_group() as tg:
        await session.start(tg, session_id="conv-a")
        await session.send_chat(ChatSendParams(text="Hi"))
        await rec.wait_for(TurnResult)
        result = await session.arc_command(f"join #dev wake {wake}", "vscode")
        await session.stop()
    assert result is not None and not result.ok and "not available" in result.text
    assert rec.of(ArcMessage) == []
