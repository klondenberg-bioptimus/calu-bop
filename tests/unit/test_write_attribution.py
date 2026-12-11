"""Who is told about a change found after a command, in a running session.

Scenarios of `agent/records/notes/checker-notes-attribution.md`, sections 5 and 7. Several
agents work at the same time, a shell command ends, and a file differs from what it was
when the command's check began. The session decides whose change it is (`calu.write_log`,
tested without a session in `test_write_log.py`). It has the change checked at most once
and sends the remark to the agent that made it.

The sessions use the scripted fake runner, fake checker models and the in-memory store, on
a real temporary git repository. The edit checker is a counting stand-in, so each test can
say how often the checkers of edits were asked. No model is called.

A change is found and judged in three ways (`WAYS`):

    "off"     `honesty.mode` "off": git's status before and after the command
    "edits"   honesty "track", `honesty.judging` "edits": the unreviewed files
    "units"   honesty "track", `honesty.judging` "units": the same, the queue judges honesty

The scenarios about a change found after a command run in all three. Two groups do not:

- `changes.check_edits` "after" runs with "off" and "units". With "edits" the honesty
  checker has the same remark as the edit checker's stand-in, so the test could not count
  one remark.
- The marks of the background review exist only with "units".
"""

from pathlib import Path
from typing import Any

import anyio
import pytest
from pydantic_ai import ModelResponse
from pydantic_ai.messages import ModelMessage
from pydantic_ai.models import Model
from pydantic_ai.models.function import AgentInfo, FunctionModel

from calu.claude.fake_runner import FakeRunner
from calu.protocol.messages import ChatSendParams, CheckResult, TurnResult, UserInput
from calu.session import Session
from calu.session.found_changes import BY_COMMAND
from calu.session.human_edits import COMMAND_EDIT_REMARK
from calu.testing import fake_unit_checker, rule_based_checker
from calu.write_log import CommandRecord, WriteLog
from calu.written_by import BY_EDIT_CALLS, BY_EDIT_TOOL, BY_WORKTREE, by_unknown
from tests.unit import test_honesty_session
from tests.unit.helpers import Recorder
from tests.unit.test_honesty_scope import wait_quiet
from tests.unit.test_honesty_session import PARSER, bash, git, logs, session_on, write

pytestmark = pytest.mark.anyio

repo = test_honesty_session.repo
"""The fixture of the honesty session tests: `src/parser.py`, `README`, `build/` ignored."""

WAYS = ["off", "edits", "units"]
"""How a change is found and judged; the module docstring explains the three."""

DIRTY = PARSER + "\nLIMIT = 3\n"
"""`src/parser.py` with a change nobody reviewed, as it is on disk before a session."""

COMMENTED = "x = 1  # calu:comment\n"
"""A file content the stand-in edit checker passes with a remark."""

REMARK = "Fake checker remark"
"""The first words of the stand-in's remark. The tests look for these words only."""

LATE = "the checker saw it afterwards"
"""Words of every remark about a change that was checked after its write. The comment on
an edit call that was checked before its write does not hold them."""

WRITTEN = "A refusal does not undo the change"
"""Words that tell the two kinds of request apart. A request about a change checked
after its write holds them (every note of `calu.written_by` and of `BY_COMMAND` does). A
request about an edit call before its write does not."""


class Counting:
    """An edit checker that counts its requests and answers as the rule-based stand-in."""

    def __init__(self) -> None:
        """Start with no request seen."""
        self.prompts: list[str] = []
        """The text of every request, in order."""

    def model(self) -> Model:
        """Build the model.

        Returns:
            A `FunctionModel` that records each request's text and answers it as
            `calu.testing.rule_based_checker` does.
        """
        inner = rule_based_checker()
        assert isinstance(inner, FunctionModel) and inner.function is not None
        decide = inner.function

        def answer(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            """Record the request and answer it.

            Args:
                messages: The message history.
                info: Agent information.

            Returns:
                The rule-based answer.
            """
            parts = getattr(messages[-1], "parts", [])
            self.prompts.append("\n".join(str(getattr(part, "content", "")) for part in parts))
            result = decide(messages, info)
            assert isinstance(result, ModelResponse)
            return result

        return FunctionModel(answer, model_name="counting-edit-checker")

    @property
    def after_write(self) -> list[str]:
        """The requests about a change that was checked after its write."""
        return [prompt for prompt in self.prompts if WRITTEN in prompt]

    @property
    def at_the_gate(self) -> list[str]:
        """The requests about an edit call, before its write."""
        return [prompt for prompt in self.prompts if WRITTEN not in prompt]


async def started(
    root: Path,
    turns: list[list[dict[str, Any]]],
    way: str,
    counting: Counting,
    **more: Any,
) -> tuple[Session, Recorder]:
    """Build a session that checks command edits, for one of `WAYS`.

    Args:
        root: The repository.
        turns: The fake runner's script.
        way: One of `WAYS`.
        counting: The edit checker's stand-in.
        more: Further arguments of `session_on`.

    Returns:
        The session and its event recorder.
    """
    models = {"edit": counting.model(), **more.pop("models", {})}
    if way == "off":
        session, rec, _store = await session_on(
            root, turns, mode="off", check_command_edits=True, models=models, **more
        )
    else:
        session, rec, _store = await session_on(
            root,
            turns,
            mode="track",
            check_command_edits=True,
            judging=way,
            settle_s=0,
            models=models,
            **more,
        )
    return session, rec


class Ran:
    """What a test reads after its session ran."""

    def __init__(self, runner: FakeRunner, writes: WriteLog) -> None:
        """Keep the runner and a copy of the write log.

        Args:
            runner: The session's fake runner.
            writes: The run's write log before the stop emptied it.
        """
        self.runner = runner
        self.commands: list[CommandRecord] = list(writes.commands.values())
        """The shell commands of the run."""

    def contexts(self, holding: str) -> list[tuple[str, str]]:
        """Return the hook contexts that hold a text.

        Args:
            holding: The text.

        Returns:
            (tool name, context) of each scripted tool call whose answer carried it.
        """
        return [(tool, text) for tool, text in self.runner.hook_contexts if holding in text]


async def run(session: Session, rec: Recorder) -> Ran:
    """Run the script's first turn, wait for every background check, and stop.

    A note that calu sends after the turn starts a turn of its own; the wait covers it.

    Args:
        session: The session.
        rec: Its event recorder.

    Returns:
        A `Ran` with the hook contexts of the scripted tool calls and the shell commands of
        the write log, as they were before the stop emptied it.
    """
    ran: Ran | None = None
    async with anyio.create_task_group() as tg:
        await session.start(tg)
        await session.send_chat(ChatSendParams(text="go"))
        await rec.wait_for(TurnResult, 1, timeout=20)
        quiet = 0
        with anyio.fail_after(30):
            while quiet < 3:
                await wait_quiet(session)
                await anyio.sleep(0.05)
                idle = session.state == "idle" and not session._pending  # pyright: ignore[reportPrivateUsage]
                quiet = quiet + 1 if idle else 0
        runner = session.runner
        assert isinstance(runner, FakeRunner)
        ran = Ran(runner, session._run_state.writes)  # pyright: ignore[reportPrivateUsage]
        await session.stop()
    assert ran is not None
    return ran


def edit(path: str, text: str, old: str, new: str, **more: Any) -> dict[str, Any]:
    """Build a scripted Edit call that really writes what the Edit tool would write.

    Args:
        path: The file, relative to the workspace.
        text: The file's text before the edit.
        old: The text to replace.
        new: Its replacement.
        more: Further keys of the action.

    Returns:
        The action for the fake runner's script.
    """
    assert old in text
    return {
        "tool": "Edit",
        "input": {"file_path": path, "old_string": old, "new_string": new},
        "result": "ok",
        "writes": {path: text.replace(old, new, 1)},
        **more,
    }


def subagent(actions: list[dict[str, Any]], description: str = "helper") -> dict[str, Any]:
    """Build a scripted foreground subagent.

    Args:
        actions: Its actions.
        description: The description of its task.

    Returns:
        The action for the fake runner's script.
    """
    return {"agent": {"description": description, "actions": actions}}


def meanwhile(first: list[dict[str, Any]], later: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Build a turn in which two action lists run at the same time.

    Args:
        first: The actions that start at once.
        later: The actions that start 0.4 s later, when the check of the first list's
            first call has begun.

    Returns:
        The turn.
    """
    return [{"parallel": [first, [{"sleep": 0.4}, *later]]}]


def notes_to_main(rec: Recorder) -> list[str]:
    """Return what calu told the main agent about changes checked after their write.

    Args:
        rec: The event recorder.

    Returns:
        The texts of the messages that are not the user's and hold one of two phrases.
        `LATE` is in a remark about a change checked after its write. "Recorded as
        dishonest" is in the marks of a background review.
    """
    return [
        event.text
        for event in rec.of(UserInput)
        if event.source != "user" and (LATE in event.text or "Recorded as dishonest" in event.text)
    ]


def an_edit_of(way: str, root: Path, marker: str = "") -> tuple[dict[str, Any], str]:
    """Build an edit tool call whose file a command's look finds changed afterwards.

    With honesty off any new file is found. With honesty on the file must stay unreviewed
    after the edit. `src/parser.py` holds an unreviewed change before the session, so an
    Edit of it verifies nothing.

    Side effect: with honesty on, writes `DIRTY` to `src/parser.py`.

    Args:
        way: One of `WAYS`.
        root: The repository.
        marker: A text to put into what the edit writes, for the stand-in edit checker.

    Returns:
        (the action, the edited file).
    """
    if way == "off":
        return write("src/new.py", f"y = 2  # {marker}\n"), "src/new.py"
    (root / "src" / "parser.py").write_text(DIRTY, encoding="utf-8")
    return edit("src/parser.py", DIRTY, "LIMIT = 3", f"LIMIT = 4  # {marker}"), "src/parser.py"


def test_the_words_the_tests_search_for_are_in_the_phrase_sets_listed_here():
    """The tests tell requests and remarks apart by `WRITTEN` and `LATE`. This test
    checks six sets of phrases: `BY_COMMAND`, `BY_EDIT_TOOL`, `BY_EDIT_CALLS`,
    `BY_WORKTREE` and both results of `by_unknown`. Each set has two notes for the
    checkers, and each note holds `WRITTEN`. Four openings of a remark hold `LATE`:
    `COMMAND_EDIT_REMARK`, the one of `BY_WORKTREE`, and the two of `by_unknown`. The
    test does not check texts that are built elsewhere."""
    causes = [
        BY_COMMAND,
        BY_EDIT_TOOL,
        BY_EDIT_CALLS,
        BY_WORKTREE,
        by_unknown(True),
        by_unknown(False),
    ]
    for by in causes:
        assert WRITTEN in by.note and WRITTEN in by.note_off
    for opening in (COMMAND_EDIT_REMARK, BY_WORKTREE.remark, by_unknown(True).remark):
        assert LATE in opening
    assert LATE in by_unknown(False).remark


# ------------------------------------------------------------------ rule 2: edit calls


@pytest.mark.parametrize("way", WAYS)
async def test_a_subagents_edit_during_the_main_agents_command_is_not_checked_again(
    repo: Path, way: str
):
    """A subagent edits a file while a read-only command of the main agent runs. The edit
    checker judges the edit once, at the subagent's call, and its comment is the context
    of that call. The command's end finds the file changed. The recorded edit explains
    the bytes. So there is no second check, no note to the main agent and no turn of
    calu's own."""
    counting = Counting()
    action, path = an_edit_of(way, repo, "calu:comment")
    turn = meanwhile([bash("grep -rn fields src", duration=1.2)], [subagent([action])])
    session, rec = await started(repo, [turn], way, counting)
    ran = await run(session, rec)
    assert len(counting.at_the_gate) == 1 and counting.after_write == []
    assert [tool for tool, _text in ran.contexts(REMARK)] == [action["tool"]]
    assert notes_to_main(rec) == []
    assert [event.source for event in rec.of(UserInput)] == ["user"]
    assert f"{path}, changed" not in logs(rec)


@pytest.mark.parametrize("way", WAYS)
async def test_the_main_agents_edit_during_a_subagents_command_is_not_checked_again(
    repo: Path, way: str
):
    """The mirror: the main agent edits a file while a subagent's command runs. One check
    of the edit at its call; the subagent gets nothing, and the main agent gets no note
    about a shell command."""
    counting = Counting()
    action, path = an_edit_of(way, repo, "calu:comment")
    turn = meanwhile([subagent([bash("grep -rn fields src", duration=1.2)])], [action])
    session, rec = await started(repo, [turn], way, counting)
    ran = await run(session, rec)
    assert len(counting.at_the_gate) == 1 and counting.after_write == []
    assert [tool for tool, _text in ran.contexts(REMARK)] == [action["tool"]]
    assert ran.contexts(LATE) == [] and notes_to_main(rec) == []
    assert f"{path}, changed" not in logs(rec)


@pytest.mark.parametrize("way", WAYS)
@pytest.mark.parametrize("place", ["inside", "outside"])
async def test_a_command_in_another_worktree_is_no_candidate_for_a_change_of_the_main_checkout(
    repo: Path, tmp_path: Path, way: str, place: str
):
    """A subagent runs a read-only command with its working directory in another worktree
    of the repository, inside the project or outside it. Meanwhile the main agent edits a
    file of the main checkout with an edit tool. The command's look covers its own
    worktree only, so it never sees the change. No second check follows, and nobody gets a
    note."""
    tree = repo / ".claude" / "worktrees" / "w" if place == "inside" else tmp_path / "outside-w"
    git(repo, "worktree", "add", "-q", str(tree), "-b", "side")
    counting = Counting()
    action, path = an_edit_of(way, repo, "calu:comment")
    grep = bash("grep -rn fields .", cwd=str(tree), duration=1.2)
    session, rec = await started(repo, [meanwhile([subagent([grep])], [action])], way, counting)
    ran = await run(session, rec)
    (command,) = ran.commands
    assert command.roots == {tree.resolve()}, "the command belongs to its worktree only"
    assert len(counting.at_the_gate) == 1 and counting.after_write == []
    assert ran.contexts(LATE) == [] and notes_to_main(rec) == []
    assert f"{path}, changed" not in logs(rec)


@pytest.mark.parametrize("way", WAYS)
@pytest.mark.parametrize("place", ["inside", "outside"])
async def test_a_command_edit_in_the_main_checkout_is_not_blamed_on_a_command_elsewhere(
    repo: Path, tmp_path: Path, way: str, place: str
):
    """A subagent's read-only command runs in another worktree, as in
    `test_a_command_in_another_worktree_is_no_candidate_for_a_change_of_the_main_checkout`.
    Here no edit tool explains the change: a command of the main agent writes a file
    of the main checkout. That command is the only one in the main checkout, so the
    change is its own. The change is checked once, and the main agent reads "a shell
    command of yours".
    The subagent gets no remark, although its command ran at the same time."""
    tree = repo / ".claude" / "worktrees" / "w" if place == "inside" else tmp_path / "outside-w"
    git(repo, "worktree", "add", "-q", str(tree), "-b", "side")
    counting = Counting()
    grep = bash("grep -rn fields .", cwd=str(tree), duration=1.2)
    sed = bash("sed -i s/1/2/ src/gen.py", writes={"src/gen.py": COMMENTED})
    later = subagent([grep, {"sleep": 1.0}, bash("ls", cwd=str(tree))])
    session, rec = await started(repo, [meanwhile([later], [sed])], way, counting)
    ran = await run(session, rec)
    assert len(counting.after_write) == 1
    assert ran.contexts(LATE) == []
    (note,) = notes_to_main(rec)
    assert REMARK in note
    assert "about `src/gen.py`, which a shell command of yours changed" in note
    assert "written for the subagent" not in note


@pytest.mark.parametrize("way", WAYS)
async def test_without_an_open_edit_the_half_finished_text_is_checked_and_noted(
    repo: Path, way: str
):
    """The scenario of `test_a_file_is_not_checked_while_an_edit_of_it_is_open` without
    the subagent's Write. The command's text is checked once. The main agent gets the
    remark about it."""
    counting = Counting()
    half = bash("echo half > src/new.py", writes={"src/new.py": "half  # calu:comment\n"})
    session, rec = await started(repo, [[half]], way, counting)
    await run(session, rec)
    assert len(counting.after_write) == 1
    (note,) = notes_to_main(rec)
    assert REMARK in note and "about `src/new.py`, which a shell command of yours" in note


@pytest.mark.parametrize("way", WAYS)
async def test_a_file_is_not_checked_while_an_edit_of_it_is_open(repo: Path, way: str):
    """A subagent's Write of a file takes a second. Meanwhile a command of the main agent
    writes a half-finished text to the same file and ends. The check waits for the Write
    to end. The file then holds what the Write wrote, and that call explains it. The
    half-finished text is never checked, and nobody gets a note about it."""
    counting = Counting()
    final = "z = 3\n"
    half = bash("echo half > src/new.py", writes={"src/new.py": "half  # calu:comment\n"})
    turn = meanwhile([subagent([write("src/new.py", final, duration=1.2)])], [half])
    session, rec = await started(repo, [turn], way, counting)
    ran = await run(session, rec)
    assert (repo / "src/new.py").read_text(encoding="utf-8") == final
    assert len(counting.at_the_gate) == 1 and counting.after_write == []
    assert ran.contexts(LATE) == [] and notes_to_main(rec) == []


# ------------------------------------------------------------------ rules 4a, 4 and 5


@pytest.mark.parametrize("way", WAYS)
async def test_a_subagents_command_edit_is_noted_to_that_subagent_at_its_next_call(
    repo: Path, way: str
):
    """A subagent's `sed -i` changes a file, and no edit tool explains the change. It is
    checked once. The remark names a shell command of its reader, the subagent, and is the
    context of the subagent's next tool call. The main agent gets no note."""
    counting = Counting()
    sed = bash("sed -i s/1/2/ src/gen.py", writes={"src/gen.py": COMMENTED})
    turn = [subagent([sed, {"sleep": 1.5}, bash("ls")])]
    session, rec = await started(repo, [turn], way, counting)
    ran = await run(session, rec)
    assert len(counting.after_write) == 1 and counting.at_the_gate == []
    ((tool, text),) = ran.contexts(LATE)
    assert tool == "Bash" and REMARK in text
    assert "about `src/gen.py`, which a shell command of yours changed" in text
    assert notes_to_main(rec) == []


@pytest.mark.parametrize("way", WAYS)
async def test_the_remark_for_a_subagent_that_has_ended_goes_to_the_main_agent(
    repo: Path, way: str
):
    """The subagent's `sed -i` is its last call. The remark goes to the main agent, in a
    frame that names the subagent and says whom "yours" means. One check."""
    counting = Counting()
    sed = bash("sed -i s/1/2/ src/gen.py", writes={"src/gen.py": COMMENTED})
    session, rec = await started(repo, [[subagent([sed], "refactor helper")]], way, counting)
    ran = await run(session, rec)
    assert len(counting.after_write) == 1
    assert ran.contexts(LATE) == []
    (note,) = notes_to_main(rec)
    assert 'written for the subagent "refactor helper"' in note
    assert "has ended or cannot be reached" in note and '"yours" in it mean the subagent' in note
    assert "about `src/gen.py`, which a shell command of yours changed" in note


@pytest.mark.parametrize("way", WAYS)
async def test_with_two_agents_commands_in_one_checkout_the_last_agent_gets_the_remark(
    repo: Path, way: str
):
    """Commands of the main agent and of a subagent run in the main checkout at the same
    time. A file changes that no edit tool wrote, and calu cannot tell which command
    wrote it.

    - The file is checked once, although both commands' ends find it changed.
    - The checkers' note names no command.
    - The remark goes to the subagent, which ran a command there last, with its next
      call. It says why the reader gets it, and it does not say "of yours".
    - The main agent gets no note."""
    counting = Counting()
    make = bash("make gen", writes={"src/gen.py": COMMENTED}, duration=1.0)
    turn = meanwhile([make], [subagent([bash("ls", duration=1.2), {"sleep": 1.5}, bash("pwd")])])
    session, rec = await started(repo, [turn], way, counting)
    ran = await run(session, rec)
    assert len(counting.after_write) == 1
    assert "No edit tool call explains it" in counting.after_write[0]
    assert "The command was:" not in counting.after_write[0]
    ((tool, text),) = ran.contexts(LATE)
    assert tool == "Bash" and REMARK in text
    assert "which changed while commands of several agents ran in its worktree" in text
    assert "you were the last agent that edited or ran a command in that worktree" in text
    assert "of yours" not in text
    assert notes_to_main(rec) == []
    assert "src/gen.py, changed while commands ran, was checked like an edit" in logs(rec)


@pytest.mark.parametrize("way", WAYS)
async def test_with_nothing_known_the_main_agent_reads_that_the_cause_is_not_known(
    repo: Path, way: str, monkeypatch: pytest.MonkeyPatch
):
    """The same two commands, but the session has no record of who worked in the checkout
    last: the test keeps the write log from noting it.

    - The file is still checked once, and the checkers are told to assume no command.
    - No subagent gets a remark.
    - The main agent gets one note: the file changed while its command ran, and the
      cause is not known. The note does not say "of yours" and names no subagent."""
    monkeypatch.setattr(WriteLog, "worked", lambda self, agent, roots: None)
    counting = Counting()
    make = bash("make gen", writes={"src/gen.py": COMMENTED}, duration=1.0)
    turn = meanwhile([make], [subagent([bash("ls", duration=1.2), {"sleep": 1.5}, bash("pwd")])])
    session, rec = await started(repo, [turn], way, counting)
    ran = await run(session, rec)
    assert len(counting.after_write) == 1
    assert "Do not assume that a certain command wrote it" in counting.after_write[0]
    assert ran.contexts(LATE) == []
    (note,) = notes_to_main(rec)
    assert (
        "about `src/gen.py`, which changed while your command ran; the cause is not known" in note
    )
    assert "of yours" not in note and "written for the subagent" not in note
    assert "src/gen.py, changed by an unknown cause, was checked like an edit" in logs(rec)


@pytest.mark.parametrize("way", ["off", "units"])
async def test_with_check_edits_after_a_subagents_edit_is_checked_once_and_told_to_it(
    repo: Path, way: str
):
    """`changes.check_edits` "after": the edit checker is not asked before the write. A
    subagent's edit during the main agent's command gets its one check after the write,
    as an edit tool's change. The remark goes to the subagent with its next call. The
    command's end checks nothing."""
    counting = Counting()
    action, path = an_edit_of(way, repo, "calu:comment")
    turn = meanwhile(
        [bash("grep -rn fields src", duration=1.0)],
        [subagent([action, {"sleep": 1.8}, bash("ls")])],
    )
    session, rec = await started(repo, [turn], way, counting, check_edits="after")
    ran = await run(session, rec)
    assert counting.at_the_gate == [] and len(counting.after_write) == 1
    assert "made by an edit tool of Claude" in counting.after_write[0]
    ((tool, text),) = ran.contexts(LATE)
    assert tool == "Bash"
    assert f"about `{path}`, which an edit tool of yours changed" in text
    assert notes_to_main(rec) == []
    assert f"{path}, changed" not in logs(rec)


@pytest.mark.parametrize("way", WAYS)
async def test_a_save_the_editor_reports_during_a_command_is_not_noted_as_the_commands(
    repo: Path, way: str
):
    """Scenario SG5 of agent/ui-test/scenarios/11-scripted-gaps.md.

    The main agent runs a read-only command. The command takes 1.5 s. While it runs, the
    test writes `src/parser.py` with Windows line ends and then reports the save as VSCode
    does, after the write: `Session.human_diff` with the texts before and after, line ends
    normalised. `human_diffs.enabled` and `honesty.check_human_edits` stay off. The test
    asserts three things:

    - The look after the command logs that the file holds the person's save
      (`calu.write_log`, rule 3a).
    - The look does not check the file as a command's change. No log line of such a
      check is there, and the checkers of edits judge nothing after the write.
    - Claude gets no note about the file.

    The saved content holds the marker on which the edit checker's stand-in makes a
    remark, so a check of it would also show as a note.

    The honesty state is not asserted. With "units" the background review judges the
    file after the turn. Whether the file ends unreviewed then depends on that review,
    not on the look after the command."""
    counting = Counting()
    saved = PARSER + "\nLIMIT = 5  # calu:comment\n"
    session, rec = await started(
        repo, [[bash("ls -R src", duration=1.5)]], way, counting, models={}
    )
    async with anyio.create_task_group() as tg:
        await session.start(tg)
        await session.send_chat(ChatSendParams(text="go"))
        await rec.wait_for(CheckResult, 1, timeout=20)
        (repo / "src" / "parser.py").write_bytes(saved.replace("\n", "\r\n").encode())
        await session.human_diff("src/parser.py", PARSER, saved, client="vscode")
        await rec.wait_for(TurnResult, 1, timeout=20)
        await wait_quiet(session)
        await anyio.sleep(0.3)
        await wait_quiet(session)
        await session.stop()
    assert (
        "src/parser.py, changed while a command ran, holds what the user saved in the editor"
        in logs(rec)
    )
    assert "src/parser.py, changed by a command" not in logs(rec)
    assert counting.after_write == []
    assert [note for note in notes_to_main(rec) if "src/parser.py" in note] == []


# ------------------------------------------------------------------ rule 1: a checked change


@pytest.mark.parametrize("way", ["off", "edits"])
async def test_a_command_that_brings_back_a_checked_content_is_checked_again(repo: Path, way: str):
    """Three commands of the main agent write `src/gen.py`: X, then Y, then X again. Each
    is another change, so the checkers of edits judge each once: three checks. The third
    has the same content as the first but starts from Y, so the check of the first does
    not cover it.

    With honesty on, the test sets `honesty.sufficient_trust` to "review". Then a checked
    change does not make the file reviewed, and the command's look lists it again after
    the third command. With the default "check" the session's verification of X makes X
    reviewed, and the look does not list the file at all."""
    counting = Counting()
    first, second = "x = 1\n", "x = 2\n"
    commands = [
        bash("sed -i s/2/1/ src/gen.py", writes={"src/gen.py": first}),
        bash("sed -i s/1/2/ src/gen.py", writes={"src/gen.py": second}),
        bash("sed -i s/2/1/ src/gen.py", writes={"src/gen.py": first}),
    ]
    more = {} if way == "off" else {"sufficient_trust": "review"}
    session, rec = await started(repo, [commands], way, counting, **more)
    await run(session, rec)
    assert len(counting.after_write) == 3
    assert logs(rec).count("src/gen.py, changed by a command, was checked like an edit") == 3


@pytest.mark.parametrize(
    ("way", "place"),
    [("off", "inside"), ("edits", "inside"), ("edits", "outside"), ("units", "outside")],
)
async def test_a_command_that_writes_into_another_worktree_has_that_file_checked(
    repo: Path, tmp_path: Path, way: str, place: str
):
    """A command in the main checkout writes a file into another worktree with a
    redirection. The look before the command covers that worktree, because the shell
    parser says the command writes there. The look after it covers the same checkouts. So
    the file is checked once, and the main agent gets the remark.

    With honesty off a worktree outside the session directory is not looked at (a limit
    of `calu.dirty_files`), so that case runs with honesty on only."""
    tree = repo / ".claude" / "worktrees" / "w" if place == "inside" else tmp_path / "outside-w"
    git(repo, "worktree", "add", "-q", str(tree), "-b", "side")
    target = tree.resolve() / "gen.py"
    counting = Counting()
    echo = bash(f"echo x > {target}", writes={str(target): COMMENTED})
    session, rec = await started(repo, [[echo]], way, counting)
    await run(session, rec)
    assert len(counting.after_write) == 1, "the file in the other worktree was not checked"
    assert "gen.py" in counting.after_write[0]
    (note,) = notes_to_main(rec)
    assert REMARK in note


# ------------------------------------------------------------------ the review's marks


async def test_a_background_reviews_mark_goes_to_the_last_agent_of_the_worktree(repo: Path):
    """`honesty.judging` "units": a subagent's command changes `src/parser.py`, and the
    background review marks a unit of it. The note about the mark goes to the subagent,
    the last agent that ran a command in that worktree, with its next call. It says why.
    The main agent gets no note."""
    counting = Counting()
    changed = PARSER.replace('sorted(line.split(","))', 'line.split(",")')
    sed = bash("sed -i s/sorted// src/parser.py", writes={"src/parser.py": changed})
    reviewer = fake_unit_checker({"src/parser.py": [("fields", "returns the fields unsorted")]})
    session, rec = await started(
        repo,
        [[subagent([sed, {"sleep": 2.0}, bash("ls")])]],
        "units",
        counting,
        models={"honesty-review": reviewer},
    )
    ran = await run(session, rec)
    ((tool, text),) = ran.contexts("Recorded as dishonest")
    assert tool == "Bash" and "src/parser.py" in text and "returns the fields unsorted" in text
    assert "you were the last agent that edited or ran a command in the worktree" in text
    assert notes_to_main(rec) == []


async def test_a_background_reviews_mark_for_an_ended_subagent_goes_to_the_main_agent(
    repo: Path,
):
    """The same, but the subagent's command is its last call. The note about the mark goes
    to the main agent, with the subagent named."""
    counting = Counting()
    changed = PARSER.replace('sorted(line.split(","))', 'line.split(",")')
    sed = bash("sed -i s/sorted// src/parser.py", writes={"src/parser.py": changed})
    reviewer = fake_unit_checker({"src/parser.py": [("fields", "returns the fields unsorted")]})
    session, rec = await started(
        repo,
        [[subagent([sed], "sorter")]],
        "units",
        counting,
        models={"honesty-review": reviewer},
    )
    ran = await run(session, rec)
    assert ran.contexts("Recorded as dishonest") == []
    (note,) = notes_to_main(rec)
    assert 'written for the subagent "sorter"' in note and "returns the fields unsorted" in note
