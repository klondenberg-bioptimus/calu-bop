"""The status bar (`statusbar.set`, `calu.statusbar`): a side question on a schedule.

The owner, 2026-12-01: `/statusbar <N> <instructions>` works like `/btw`, asked every N
messages or thinking blocks, or every N minutes or seconds; `on`/`off` toggles it, a text
without a number switches it on with that text; off by default.

The tests use the fake runner's side question and call no model.
"""

from pathlib import Path

import anyio
import pytest

import calu.statusbar as statusbar_module
from calu.protocol.messages import (
    AssistantDelta,
    AssistantText,
    AssistantThinking,
    Event,
    Log,
    State,
    StatusbarUpdate,
    ToolResult,
    ToolUse,
    UserInput,
)
from calu.session import events as session_events
from calu.statusbar import (
    BASIC_INSTRUCTIONS,
    DEFAULT_EVERY,
    DEFAULT_INSTRUCTIONS,
    Statusbar,
    StatusbarError,
    StatusbarSettings,
    counts,
    parse,
    status_prompt,
)
from tests.unit.helpers import make_session
from tests.unit.test_gate import wait_until

pytestmark = pytest.mark.anyio

OFF = StatusbarSettings()


# ------------------------------------------------------------------ parsing


def test_it_is_off_by_default_with_the_default_interval():
    assert OFF.enabled is False
    assert (OFF.every, OFF.every_seconds, OFF.instructions) == (DEFAULT_EVERY, None, "")


def test_on_and_off_switch_and_keep_the_rest():
    custom = StatusbarSettings(True, None, 120, "name the failing tests")
    assert parse("off", custom) == StatusbarSettings(False, None, 120, "name the failing tests")
    assert parse(" ON ", OFF) == StatusbarSettings(True, DEFAULT_EVERY, None, "")


def test_a_text_without_a_number_switches_it_on_with_these_instructions():
    before = StatusbarSettings(False, 5, None, "old")
    assert parse("which file you edit", before) == StatusbarSettings(
        True, 5, None, "which file you edit"
    )
    # "on" or "off" followed by more words is a text, not a switch.
    assert parse("on which branch", OFF).instructions == "on which branch"


def test_a_number_sets_a_count_and_a_number_with_m_or_s_a_time():
    assert parse("5 short", OFF) == StatusbarSettings(True, 5, None, "short")
    assert parse("2m short", OFF) == StatusbarSettings(True, None, 120, "short")
    assert parse("45S short", OFF) == StatusbarSettings(True, None, 45, "short")


def test_a_number_without_a_text_keeps_the_instructions():
    before = StatusbarSettings(False, 10, None, "keep me")
    assert parse("20", before) == StatusbarSettings(True, 20, None, "keep me")


def test_an_empty_command_changes_nothing():
    before = StatusbarSettings(True, 7, None, "x")
    assert parse("  ", before) is before


@pytest.mark.parametrize("command", ["2 x", "1001 x", "29s x", "0m x", "1441m x"])
def test_an_interval_outside_the_bounds_is_refused(command: str):
    with pytest.raises(StatusbarError, match="interval"):
        parse(command, OFF)


def test_a_number_with_another_unit_is_a_text():
    assert parse("25h", OFF).instructions == "25h"


def test_too_long_instructions_are_refused():
    with pytest.raises(StatusbarError, match="longer"):
        parse("x" * (statusbar_module.MAX_INSTRUCTIONS + 1), OFF)


def test_the_prompt_is_the_basic_instruction_with_the_number_of_lines_and_then_the_users():
    """The question asks for at most as many lines as the status bar shows. The user's own
    instructions replace the three default lines (requirement 84). Without them the default
    lines follow the form. When fewer lines fit, the three parts are joined."""
    basic = BASIC_INSTRUCTIONS.format(lines=6)
    assert "at most 6 short lines" in basic
    assert status_prompt("", 6) == f"{basic}\n\n{DEFAULT_INSTRUCTIONS}"
    for part in ("Done:", "Now:", "For you:", "Next: your next step"):
        assert part in DEFAULT_INSTRUCTIONS
    assert "Only" not in status_prompt("", 3)
    two = status_prompt("", 2)
    assert "at most 2 short lines" in two and "Only 2 line(s) fit" in two
    prompt = status_prompt("name the test file", 6)
    assert prompt.startswith(basic)
    assert prompt.endswith("name the test file")
    assert DEFAULT_INSTRUCTIONS not in prompt


def test_interactions_are_messages_texts_thinking_and_tool_calls():
    assert counts(UserInput(text="hi"))
    assert counts(AssistantText(text="t", agent_id="agent-a"))
    assert counts(AssistantThinking(text="t"))
    assert counts(ToolUse(tool_use_id="t1", name="Bash", input={}))
    assert not counts(AssistantDelta(message_id="m", text="t"))
    assert not counts(ToolResult(tool_use_id="t1", content=""))
    assert not counts(Log(message="x"))


# ------------------------------------------------------------------ the schedule


class Harness:
    """A status bar with a scripted side question, recorded events and a settable state."""

    def __init__(self) -> None:
        """Create it with state "running", answers "status N", and no gate on the answers."""
        self.state: State = "running"
        self.questions: list[str] = []
        self.events: list[Event] = []
        self.fail: str | None = None
        self.gate: anyio.Event | None = None
        self.bar = Statusbar(self.ask, self.emit, lambda: self.state)

    async def ask(self, question: str) -> str:
        """Record the question; wait for `gate` if set; fail with `fail` if set.

        Args:
            question: The question.

        Returns:
            "status N" for the Nth question.

        Raises:
            RuntimeError: If `fail` is set.
        """
        self.questions.append(question)
        if self.gate is not None:
            await self.gate.wait()
        if self.fail is not None:
            raise RuntimeError(self.fail)
        return f"status {len(self.questions)}"

    async def emit(self, event: Event) -> None:
        """Record an event.

        Args:
            event: The event.
        """
        self.events.append(event)

    def updates(self) -> list[StatusbarUpdate]:
        """Return the `statusbar.update` events that carry a status text.

        Returns:
            Those events, oldest first.
        """
        return [e for e in self.events if isinstance(e, StatusbarUpdate) and e.text]

    def interact(self, n: int) -> None:
        """Feed `n` interactions to the status bar.

        Args:
            n: How many.
        """
        for _ in range(n):
            self.bar.note(AssistantText(text="x"))


async def test_switching_it_on_asks_once_and_then_every_n_interactions():
    h = Harness()
    done = anyio.Event()
    async with anyio.create_task_group() as tg:
        tg.start_soon(h.bar.run, done)
        info = await h.bar.set("3 name the file", client="pane")
        assert info.enabled and info.every == 3 and info.instructions == "name the file"
        await wait_until(lambda: len(h.updates()) == 1)
        assert h.questions[0] == status_prompt("name the file", 6)
        h.interact(2)
        await anyio.sleep(0.05)
        assert len(h.questions) == 1
        h.interact(1)
        await wait_until(lambda: len(h.updates()) == 2)
        latest = h.bar.info()
        assert latest.text == "status 2" and latest.at is not None
        done.set()


async def test_nothing_is_asked_while_it_is_off_or_no_session_runs():
    h = Harness()
    done = anyio.Event()
    async with anyio.create_task_group() as tg:
        tg.start_soon(h.bar.run, done)
        h.interact(50)
        await anyio.sleep(0.05)
        assert h.questions == []
        h.state = "stopped"
        await h.bar.set("on", client="pane")
        h.interact(50)
        await anyio.sleep(0.05)
        assert h.questions == []
        done.set()


async def test_an_update_due_while_one_runs_is_skipped():
    h = Harness()
    h.gate = anyio.Event()
    done = anyio.Event()
    async with anyio.create_task_group() as tg:
        tg.start_soon(h.bar.run, done)
        await h.bar.set("3", client="pane")
        await wait_until(lambda: len(h.questions) == 1)
        h.interact(4)  # due while the first runs: skipped, the count starts again
        h.gate.set()
        await wait_until(lambda: len(h.updates()) == 1)
        await anyio.sleep(0.05)
        assert len(h.questions) == 1
        h.interact(3)
        await wait_until(lambda: len(h.questions) == 2)
        done.set()


async def test_a_failed_update_is_logged_once_and_the_schedule_goes_on():
    h = Harness()
    h.fail = "no answer"
    done = anyio.Event()
    async with anyio.create_task_group() as tg:
        tg.start_soon(h.bar.run, done)
        await h.bar.set("3", client="pane")
        await wait_until(lambda: len(h.questions) == 1)
        h.interact(3)
        await wait_until(lambda: len(h.questions) == 2)
        await anyio.sleep(0.05)
        warnings = [e for e in h.events if isinstance(e, Log) and e.level == "warning"]
        assert len(warnings) == 1 and "no answer" in warnings[0].message
        h.fail = None
        h.interact(3)
        await wait_until(lambda: len(h.updates()) == 1)
        done.set()


async def test_a_time_interval_asks_only_with_something_to_report(
    monkeypatch: pytest.MonkeyPatch,
):
    """With the session idle and no interaction since the last update, the time slot passes
    unused."""
    monkeypatch.setattr(statusbar_module, "MIN_SECONDS", 1)
    h = Harness()
    done = anyio.Event()
    async with anyio.create_task_group() as tg:
        tg.start_soon(h.bar.run, done)
        await h.bar.set("1s", client="pane")
        await wait_until(lambda: len(h.questions) == 1)
        h.state = "idle"
        await anyio.sleep(1.3)
        assert len(h.questions) == 1
        h.interact(1)
        await wait_until(lambda: len(h.questions) == 2, timeout=3)
        h.state = "running"  # working counts as something to report
        await wait_until(lambda: len(h.questions) == 3, timeout=3)
        done.set()


async def test_switching_it_off_stops_the_updates_and_tells_every_client():
    h = Harness()
    done = anyio.Event()
    async with anyio.create_task_group() as tg:
        tg.start_soon(h.bar.run, done)
        await h.bar.set("3", client="pane")
        await wait_until(lambda: len(h.questions) == 1)
        info = await h.bar.set("off", client="pane")
        assert not info.enabled
        sent = [e for e in h.events if isinstance(e, StatusbarUpdate)]
        assert sent[-1].enabled is False
        h.interact(10)
        await anyio.sleep(0.05)
        assert len(h.questions) == 1
        done.set()


# ------------------------------------------------------------------ in a session


async def test_a_session_asks_for_status_texts_as_side_questions_hidden_from_the_checkers(
    tmp_path: Path,
):
    """The status question goes through the side question: no turn, no record, no checker.
    The answers are sent as `statusbar.update` events, and the checkers' context holds none
    of them."""
    session, rec, _store = make_session(tmp_path, [])
    async with anyio.create_task_group() as tg:
        await session.start(tg)
        assert session.snapshot().statusbar.enabled is False
        await session.statusbar.set("3 mention the branch", client="pane")
        await wait_until(lambda: any(e.text for e in rec.of(StatusbarUpdate)))
        runner = session.runner
        assert runner is not None
        question, history = runner.side_questions[-1]  # type: ignore[attr-defined]
        assert question == status_prompt("mention the branch", 6) and history == []
        assert session.snapshot().statusbar.lines == 6
        snapshot = session.snapshot().statusbar
        assert snapshot.enabled and snapshot.text.startswith("Side answer to:")
        assert "Side answer" not in session.checker_context().recent
        assert "Status update" not in session.checker_context().recent
        for n in range(3):
            await session_events._on_runner_event(session, AssistantThinking(text=f"thinking {n}"))
        await wait_until(lambda: len([e for e in rec.of(StatusbarUpdate) if e.text]) == 2)
        await session.stop()
        tg.cancel_scope.cancel()
