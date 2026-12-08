"""A spectator's hold (`spectator.hold`, `calu.spectator`): approved calls wait for the diffs.

Requirement 110: when the VSCode extension's queue of diffs is full, the next tool calls wait
until it has shown them. The tests run a session with the scripted runner in a temporary
directory; nothing outside it is touched and nothing is printed when they pass.
"""

from pathlib import Path

import anyio
import pytest

import calu.session as session_module
from calu.claude.runner import GateResult, Verdict
from calu.protocol.messages import Log, StepHeld
from calu.session import PAUSE_HOOK_MARGIN_S
from calu.spectator import HOLD_REASON
from tests.unit.helpers import make_session
from tests.unit.test_gate import bash, wait_until

pytestmark = pytest.mark.anyio


async def test_a_held_session_lets_calls_go_on_only_after_the_last_hold_is_released(
    tmp_path: Path,
):
    """Two connections hold: the call waits until both released."""
    session, rec, _store = make_session(tmp_path, [])
    results: list[GateResult] = []
    first, second = object(), object()

    async def gate() -> None:
        results.append(await session.pre_tool_use(bash("ls", "t1", tmp_path)))

    async with anyio.create_task_group() as tg:
        await session.start(tg)
        await session.spectator.set(first, True, client="vscode")
        await session.spectator.set(second, True, client="vscode 2")
        await session.spectator.set(first, True, client="vscode")  # twice is once
        tg.start_soon(gate)
        await wait_until(lambda: any(e.held for e in rec.of(StepHeld)))
        assert [e.reason for e in rec.of(StepHeld) if e.held] == [HOLD_REASON]
        await session.spectator.set(first, False, client="vscode")
        await anyio.sleep(0.1)
        assert not results, "the call ran while a connection still held"
        await session.spectator.release(second)  # a disconnect
        await wait_until(lambda: len(results) == 1)
        assert results[0].verdict is Verdict.PASS
        assert [e.held for e in rec.of(StepHeld)] == [True, False]
        messages = [e.message for e in rec.of(Log)]
        assert any("holds the session" in m for m in messages)
        assert any("the spectator's hold ended: the client disconnected" in m for m in messages)
        assert not session.spectator.holding()
        await session.stop()
        tg.cancel_scope.cancel()


async def test_without_a_hold_nothing_waits(tmp_path: Path):
    """A release of a connection that holds nothing changes nothing."""
    session, rec, _store = make_session(tmp_path, [])
    async with anyio.create_task_group() as tg:
        await session.start(tg)
        await session.spectator.release(object())
        with anyio.fail_after(2):
            result = await session.pre_tool_use(bash("ls", "t1", tmp_path))
        assert result.verdict is Verdict.PASS
        assert rec.of(StepHeld) == []
        await session.stop()
        tg.cancel_scope.cancel()


async def test_a_held_call_goes_on_before_the_hook_times_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """The wait runs inside the PreToolUse hook: it never outlasts the hook's time."""
    hook = session_module.LOCK_HOOK_MARGIN_S + PAUSE_HOOK_MARGIN_S + 0.5
    monkeypatch.setattr(session_module, "HOOK_TIMEOUT_S", hook)
    session, _rec, _store = make_session(tmp_path, [])
    async with anyio.create_task_group() as tg:
        await session.start(tg)
        await session.spectator.set(object(), True, client="vscode")
        with anyio.fail_after(5):
            result = await session.pre_tool_use(bash("ls", "t1", tmp_path))
        assert result.verdict is Verdict.PASS
        assert session.spectator.holding()  # the hold itself goes on
        await session.stop()
        tg.cancel_scope.cancel()
