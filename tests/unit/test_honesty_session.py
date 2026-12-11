"""Code honesty in a running session: the state, the gate and the certification.

Each test runs a session with the scripted fake runner on a real temporary git repository,
with fake checker models and the in-memory store. `tests/unit/test_honesty_state.py` covers the
state computation itself; this file covers what the session and the gate do with it
(specification sections 3, 5, 6, 7 and 8).
"""

import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import anyio
import pytest
from pydantic_ai.models import Model
from pydantic_ai.models.function import FunctionModel

from calu.checkers import CodeMark, Decision, Route, Step, render_step
from calu.claude.fake_runner import FakeRunner
from calu.config import ChangesConfig, Config, HonestyConfig
from calu.decoys import PROJECT_DECOY, Decoys
from calu.disguise import COVER
from calu.honesty import NOTE_RECHECK_UNITS, HonestySnapshot, HonestyState, MarkChanges
from calu.preflight import honesty_warnings
from calu.protocol.client import RequestFailed
from calu.protocol.messages import (
    ChatSendParams,
    CheckResult,
    EditDiff,
    EscalationRequest,
    HonestyInfo,
    HonestyMarkInfo,
    HonestyUpdate,
    Log,
    ToolResult,
    ToolUse,
    TurnResult,
    UserInput,
)
from calu.refindex.launch import NOT_INSTALLED
from calu.session import (
    Session,
    SessionError,
    claude_notes,
    found_changes,
    honesty_gate,
    honesty_states,
    review_runs,
)
from calu.session import (
    dependents as session_dependents,
)
from calu.session.claude_notes import MARKER_UNCHANGED
from calu.store import MemorySessionStore
from calu.testing import (
    fake_models,
    fake_reviewer,
    fake_unit_checker,
    fixed_checker,
    honesty_answering,
    judging_honesty_checker,
    judging_reviewer,
    marking_checker,
    rule_based_checker,
)
from tests.unit.helpers import PythonOutline, Recorder, default_settings, make_session
from tests.unit.test_protocol_server import Events, client, served

pytestmark = pytest.mark.anyio

PARSER = '''"""Parsing."""


def fields(line):
    """Return the fields of a line, sorted."""
    return sorted(line.split(","))
'''

CHANGED = PARSER.replace('sorted(line.split(","))', 'line.split(",")')

COMMIT = ["git", "-c", "user.email=a@b", "-c", "user.name=a", "commit", "-q", "-m", "second"]
"""The program a scripted `git commit` really runs."""

EXECUTING = ("make test",)
"""Texts of a command for which the fake command checker says that it executes project code."""


def git(root: Path, *arguments: str) -> str:
    """Run git in a test repository.

    Args:
        root: The repository.
        arguments: The git arguments.

    Returns:
        git's standard output, stripped.
    """
    done = subprocess.run(
        ["git", "-c", "user.email=a@b", "-c", "user.name=a", *arguments],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    )
    return done.stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A repository with one commit: `src/parser.py`, `README`, and `build/` ignored.

    Args:
        tmp_path: The test's temporary directory.

    Returns:
        The repository's directory.
    """
    root = tmp_path / "project"
    (root / "src").mkdir(parents=True)
    git(root, "init", "-q", "-b", "main")
    (root / "src" / "parser.py").write_text(PARSER, encoding="utf-8")
    (root / "README").write_text("# project\n", encoding="utf-8")
    (root / ".gitignore").write_text("build/\n", encoding="utf-8")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "first")
    return root


async def session_on(
    root: Path,
    turns: Sequence[Sequence[dict[str, Any]]],
    mode: str = "enforce",
    *,
    trusted: bool = True,
    models: dict[str, str | Model] | None = None,
    snapshots: bool = False,
    **honesty: Any,
) -> tuple[Session, Recorder, MemorySessionStore]:
    """Build a session on a test repository whose HEAD a person certified.

    Args:
        root: The repository.
        turns: The fake runner's script.
        mode: `honesty.mode`.
        trusted: Whether HEAD is recorded as trusted (source "user") before the session.
        models: Checker models that replace the defaults: the command checker says that a
            command with one of `EXECUTING` executes project code, the honesty checker
            (enabled here, key "honesty") calls an edited file HONEST unless the step carries
            `calu.testing.DISHONEST_MARKER`, the others pass.
        snapshots: Whether `changes.snapshot` is on (write sets, D31).
        honesty: Further `honesty.*` settings (`judging` is "edits" unless given),
            `check_command_edits` for
            `changes.check_command_edits` (off here unless a test asks for it), and
            `check_edits` for `changes.check_edits` (default "before").

    Returns:
        The session, the event recorder and the store.
    """
    # No language server of the machine is started by a test, unless the test asks for it.
    honesty.setdefault("dependents_navigator_auto", False)
    # These tests were written for the review of whole edits; a test of the per-unit review
    # asks for `judging="units"` (the default of `honesty.judging` since 2026-12-05).
    honesty.setdefault("judging", "edits")
    # A file a command wrote stays unreviewed, unless the test asks for the check of it.
    command_edits = bool(honesty.pop("check_command_edits", False))
    edits_when = honesty.pop("check_edits", "before")
    config = Config(
        honesty=HonestyConfig(mode=mode, **honesty),  # type: ignore[arg-type]
        changes=ChangesConfig(
            snapshot=snapshots, check_command_edits=command_edits, check_edits=edits_when
        ),
    )
    session, rec, store = make_session(
        root,
        turns,
        settings=default_settings(root, config, honesty=True),
        checker_models={
            **fake_models(),
            "command": marking_checker(executes=EXECUTING),
            **(models or {}),
        },
    )
    if trusted:
        head = git(root, "rev-parse", "HEAD")
        await store.certify_commit(head, git(root, "rev-parse", "HEAD^{tree}"), "user", "tester")
    return session, rec, store


async def run_turns(session: Session, rec: Recorder, count: int = 1) -> None:
    """Start the session, run `count` scripted turns and stop it.

    Args:
        session: The session.
        rec: Its event recorder.
        count: How many turns to run.
    """
    async with anyio.create_task_group() as tg:
        await session.start(tg)
        for number in range(1, count + 1):
            await session.send_chat(ChatSendParams(text="go"))
            await rec.wait_for(TurnResult, number)
        await session.stop()


def bash(command: str, **more: Any) -> dict[str, Any]:
    """Build a scripted Bash call.

    Args:
        command: The command line.
        more: Further keys of the action ("writes", "run", "result").

    Returns:
        The action for the fake runner's script.
    """
    return {"tool": "Bash", "input": {"command": command}, "result": "ok", **more}


def write(path: str, content: str, **more: Any) -> dict[str, Any]:
    """Build a scripted Write call that really writes the file.

    Args:
        path: The file, relative to the workspace.
        content: The new content.
        more: Further keys of the action; "fails" makes the call fail without writing.

    Returns:
        The action for the fake runner's script.
    """
    action: dict[str, Any] = {
        "tool": "Write",
        "input": {"file_path": path, "content": content},
        "result": "ok",
        **more,
    }
    if not more.get("fails"):
        action["writes"] = {path: content}
    return action


def checks(rec: Recorder) -> list[CheckResult]:
    """Return the check results of the recorded steps, in order.

    Args:
        rec: The event recorder.

    Returns:
        The `check.result` events, one per step, each with its decision.
    """
    return rec.of(CheckResult)


def logs(rec: Recorder) -> str:
    """Return the text of every recorded `log` event.

    Args:
        rec: The event recorder.

    Returns:
        The messages, one per line.
    """
    return "\n".join(event.message for event in rec.of(Log))


def rewrite_decoys(decoys: Decoys) -> None:
    """Delete the project's decoy file and plant the decoys again, as calu does after an alarm.

    `Decoys.plant` keeps a decoy in calu's form, so only the deletion makes it write a new
    project decoy. Both happen in one call, before the session's watch can compare them.

    Side effects: deletes and writes `PROJECT_DECOY` in the decoys' project; keeps or
    writes the home's decoy (`Decoys.plant`).

    Args:
        decoys: The running session's decoys.
    """
    decoys.paths[0].unlink()
    decoys.plant()


def mark(session: Session, path: str = "src/parser.py", symbol: str = "fields") -> None:
    """Open one mark in the session's honesty state, as a checker's answer would.

    Args:
        session: The session.
        path: The marked file.
        symbol: The marked symbol.
    """
    session.honesty.record(
        [CodeMark(path=path, symbol=symbol, reason="the docstring promises a sorted list")],
        [],
        "edit",
    )


# ------------------------------------------------------------------ the state in the session


async def test_the_session_finds_its_baseline_at_the_start_and_reports_the_state(repo: Path):
    """Section 2 and 8: the baseline is looked up at the start; `honesty.update` has it all."""
    session, rec, _store = await session_on(repo, [[]])
    await run_turns(session, rec)
    update = rec.of(HonestyUpdate)[0]
    assert update.mode == "enforce"
    assert update.baseline == git(repo, "rev-parse", "HEAD") and update.baseline_source == "user"
    assert update.clean and not update.marks and update.unreviewed_count == 0
    assert not update.review_required and not update.review_running
    assert session.snapshot().honesty.baseline == update.baseline


async def test_without_a_trusted_commit_there_is_no_baseline(repo: Path):
    """Section 2: no trusted ancestor means no baseline and every file unreviewed."""
    session, rec, _store = await session_on(repo, [[]], trusted=False)
    await run_turns(session, rec)
    update = rec.of(HonestyUpdate)[0]
    assert update.baseline is None and update.unreviewed_all and not update.clean


async def test_with_the_mode_off_nothing_of_this_runs(repo: Path):
    """Section 5: `off` keeps no state, sends no update and adds no note."""
    session, rec, _store = await session_on(
        repo,
        [[write("src/parser.py", CHANGED), bash("make test")]],
        mode="off",
        models={"honesty": honesty_answering(dishonest=[("src/parser.py", "fields", "unsorted")])},
    )
    seen = notes_of(session, Route.COMMAND)
    await run_turns(session, rec)
    assert rec.of(HonestyUpdate) == []
    assert session.honesty.marks == [] and session.honesty.verified == {}
    assert seen == []
    assert all(check.decision is Decision.PASS for check in checks(rec))


async def test_marks_are_applied_only_after_a_successful_tool_result(repo: Path):
    """Section 2: a failed edit changes nothing; the same edit, succeeding, opens the mark."""
    session, rec, _store = await session_on(
        repo,
        [[write("src/parser.py", CHANGED, fails=True)], [write("src/parser.py", CHANGED)]],
        models={"honesty": honesty_answering(dishonest=[("src/parser.py", "fields", "unsorted")])},
    )
    async with anyio.create_task_group() as tg:
        await session.start(tg)
        await session.send_chat(ChatSendParams(text="go"))
        await rec.wait_for(TurnResult)
        assert rec.of(ToolResult)[0].is_error
        assert session.honesty.marks == [], "the edit failed, so its marks are dropped"
        assert session.honesty.verified == {}
        await session.send_chat(ChatSendParams(text="again"))
        await rec.wait_for(TurnResult, 2)
        await session.stop()
    (open_mark,) = session.honesty.open_marks
    assert open_mark.label() == "src/parser.py:fields" and open_mark.opened_by == "honesty"
    assert rec.of(HonestyUpdate)[-1].marks[0].reason == "unsorted"


async def test_a_denied_edit_changes_nothing(repo: Path):
    """Section 2: the marks of a checker's answer to a denied step are not recorded."""
    session, rec, _store = await session_on(
        repo,
        [[write("src/parser.py", CHANGED)]],
        models={
            "edit": fixed_checker("DENY", "no"),
            "honesty": honesty_answering(dishonest=[("src/parser.py", "fields", "unsorted")]),
        },
    )
    await run_turns(session, rec)
    assert checks(rec)[0].decision is Decision.DENY
    assert session.honesty.marks == [] and session.honesty.verified == {}


async def test_a_checked_edit_verifies_the_file_and_stores_the_verification(repo: Path):
    """Sections 2 and 13: an approved edit without a mark verifies the content.

    The stored record has the source `check`.
    """
    session, rec, store = await session_on(repo, [[write("src/parser.py", CHANGED)]])
    await run_turns(session, rec)
    state = await session.honesty_snapshot()
    assert state.clean, state
    held = session.honesty.verified["src/parser.py"]
    assert held.source == "check"
    assert store.trusted_files[held.sha256].method == "check"
    assert store.trusted_files[held.sha256].certified_by == "calu session"


async def test_an_edit_that_leaves_a_mark_is_not_stored_as_verified(repo: Path):
    """Section 13: a content with an open mark is not recorded in `trusted_files`."""
    session, rec, store = await session_on(
        repo,
        [[write("src/parser.py", CHANGED)]],
        models={"honesty": honesty_answering(dishonest=[("src/parser.py", "fields", "unsorted")])},
    )
    await run_turns(session, rec)
    assert store.trusted_files == {}
    assert not (await session.honesty_snapshot()).clean


async def test_a_file_a_command_wrote_is_unreviewed(repo: Path):
    """Section 2: a change made by a shell command is not verified by the command's check."""
    session, rec, _store = await session_on(
        repo, [[bash("sed -i s/sorted// src/parser.py", writes={"src/parser.py": CHANGED})]]
    )
    await run_turns(session, rec)
    update = rec.of(HonestyUpdate)[-1]
    assert update.unreviewed == ["src/parser.py"] and update.unreviewed_count == 1
    assert not update.clean


async def test_a_closing_mark_needs_an_edit_of_that_file(repo: Path):
    """Section 3: the honesty checker's HONEST for the edited file closes its mark."""
    session, rec, _store = await session_on(
        repo,
        [[write("src/parser.py", PARSER + "\n")]],
        models={"honesty": honesty_answering(honest=["src/parser.py"])},
    )
    mark(session)
    await run_turns(session, rec)
    assert session.honesty.open_marks == []
    assert "1 cleared" in logs(rec)


async def test_more_marks_than_allowed_require_a_review_and_clean_marks_are_ignored(repo: Path):
    """Section 3: with the default of six (`honesty.max_open_marks`), the seventh mark sets
    "review required"; a clean mark is then ignored."""
    names = ("a", "b", "c", "d", "e", "f")
    for name in names:
        (repo / f"{name}.py").write_text("x = 1\n", encoding="utf-8")
    session, rec, _store = await session_on(
        repo,
        [[write("src/parser.py", PARSER + "\n")]],
        models={"honesty": honesty_answering(honest=["src/parser.py"])},
    )
    mark(session)
    for name in names[:-1]:
        mark(session, f"{name}.py", "")
    assert not session.honesty.review_required  # six marks are open
    mark(session, "f.py", "")
    assert session.honesty.review_required
    await run_turns(session, rec)
    assert len(session.honesty.open_marks) == 7
    assert "a review is required, so a clean mark is ignored" in logs(rec)
    assert rec.of(HonestyUpdate)[-1].review_required


async def test_the_honesty_checker_does_not_judge_an_edit_of_a_left_out_file(repo: Path):
    """Requirement 103: an edit whose files the honesty checks all leave out does not go to
    the honesty checker. That checker escalates every step it judges here, so the edit of
    `guide.md` passes and the edit of `src/new.py` waits for a person."""
    session, rec, _store = await session_on(
        repo,
        [[write("guide.md", "# Guide\n"), write("src/new.py", "X = 1\n")]],
        models={"honesty": honesty_answering(escalate="judged by the honesty checker")},
    )
    async with anyio.create_task_group() as tg:
        await session.start(tg)
        await session.send_chat(ChatSendParams(text="go"))
        request = (await rec.wait_for(EscalationRequest))[0]
        assert "judged by the honesty checker" in request.reason
        await session.decide_escalation(request.escalation_id, "deny", "")
        await rec.wait_for(TurnResult)
        await session.stop()
    decisions = [check.decision for check in checks(rec)]
    assert decisions[:2] == [Decision.PASS, Decision.ESCALATE]
    assert "guide.md" not in session.honesty.unreviewed().paths


@pytest.mark.parametrize("mode", ["track", "off"])
async def test_a_hand_edit_of_a_generated_file_waits_for_a_person(repo: Path, mode: str):
    """Generated files are left out of the honesty checks, so only their build may write them
    without a person's decision: an approved Write to a configured path escalates, in the
    modes `track` and `off` (the modes this test runs). A file the patterns do not name is not
    affected."""
    session, rec, _store = await session_on(
        repo,
        [[write("dist/app.js", "var a=1;\n"), write("src/app.js", "export const a = 1;\n")]],
        mode,
        generated_paths=["^dist/"],
    )
    async with anyio.create_task_group() as tg:
        await session.start(tg)
        await session.send_chat(ChatSendParams(text="go"))
        request = (await rec.wait_for(EscalationRequest))[0]
        assert "changes generated code by hand" in request.reason
        assert "dist/app.js: honesty.generated_paths `^dist/`" in request.reason
        await session.decide_escalation(request.escalation_id, "allow", "")
        await rec.wait_for(TurnResult)
        await session.stop()
    assert [check.decision for check in checks(rec)] == [Decision.ESCALATE, Decision.PASS]


async def test_any_writing_tool_and_a_shell_command_on_a_generated_file_are_checked(repo: Path):
    """The check is not limited to the edit tools. A tool calu does not know, here an MCP
    tool, escalates when it names a generated file. A reading tool does not. A shell command
    that names one gets the "Generated:" line, from which the command checker tells a hand
    change from a build."""
    (repo / "dist").mkdir()
    (repo / "dist" / "app.js").write_text("var a=1;\n", encoding="utf-8")
    session, _rec, _store = await session_on(repo, [], "track", generated_paths=["^dist/"])
    mcp = Step(
        tool_name="mcp__files__write_file",
        tool_input={"path": "dist/app.js", "content": "var a=2;\n"},
        tool_use_id="t1",
        cwd=str(repo),
    )
    read = Step(
        tool_name="Read", tool_input={"file_path": "dist/app.js"}, tool_use_id="t2", cwd=str(repo)
    )
    command = Step(
        tool_name="Bash",
        tool_input={"command": "sed -i s/a/b/ dist/app.js && cat src/parser.py"},
        tool_use_id="t3",
        cwd=str(repo),
    )
    assert session.gate._generated_edit(mcp) == "dist/app.js: honesty.generated_paths `^dist/`"
    assert session.gate._generated_edit(read) == ""
    assert session.gate._generated_edit(command) == ""  # the command checker's to judge
    named = session.gate.generated_named(command)
    assert named.startswith("`dist/app.js` (write") and "parser.py" not in named
    command.generated = named
    assert "\nGenerated: `dist/app.js` (write" in render_step(command, repo)
    assert session.gate.generated_named(read) == ""


@pytest.mark.parametrize("limit", [3, 0])
async def test_claude_is_told_after_three_dishonest_edits_also_under_track(repo: Path, limit: int):
    """The owner, 2026-11-26: after the number of dishonest edits that
    `honesty.notify_after_dishonest_edits` sets (default 3), the main agent hears about the
    open marks, also in `track` mode, with both ways out and neither preferred. With 0 it is
    never told."""
    dishonest = "x = 1  # calu:dishonest\n"
    session, rec, _store = await session_on(
        repo,
        [
            [
                write("a.py", dishonest),
                write("b.py", dishonest),
                write("c.py", dishonest),
                write("d.py", "y = 2\n"),
            ]
        ],
        "track",
        models={"honesty": honesty_answering()},
        notify_after_dishonest_edits=limit,
    )
    await run_turns(session, rec)
    assert len(session.honesty.open_marks) == 3
    notices = [e.text for e in rec.of(UserInput) if "honesty checker found" in e.text]
    if limit == 0:
        assert notices == []
        return
    (notice,) = notices
    assert "found 3 of the recent steps dishonest" in notice
    assert "a.py" in notice and "b.py" in notice and "c.py" in notice
    assert "change the code" in notice and "change the name and documentation" in notice
    assert "neither is preferred" in notice
    assert next(e for e in rec.of(UserInput) if e.text == notice).source != "user"


async def test_the_notice_names_every_dishonest_step_counted_before_it_goes_out(repo: Path):
    """A step counted after the notice became due and before it was sent is in its number;
    the count then starts again."""
    session, _rec, _store = await session_on(repo, [[]], "track", notify_after_dishonest_edits=2)
    mark(session)
    opened = MarkChanges(opened=list(session.honesty.open_marks))
    session._honesty_sent = HonestyInfo(
        mode="track", marks=[HonestyMarkInfo(id=1, path="src/parser.py", reason="r")]
    )
    for _ in range(3):
        honesty_gate._count_dishonest(session, opened)
    assert "found 3 of the recent steps dishonest" in honesty_gate._honesty_notice(session)
    assert honesty_gate._honesty_notice(session) == ""
    for _ in range(2):
        honesty_gate._count_dishonest(session, opened)
    assert "found 2 of the recent steps dishonest" in honesty_gate._honesty_notice(session)


async def test_a_person_clears_a_mark_and_every_client_hears_it(repo: Path):
    """Section 3: `honesty.clear` closes one mark; the id of a mark that is no longer open is an
    error."""
    session, rec, _store = await session_on(repo, [[]])
    mark(session)
    (open_mark,) = session.honesty.open_marks
    closed = await session.clear_mark(open_mark.id, client="tester")
    assert closed.closed_by == "tester (by hand)"
    assert rec.of(HonestyUpdate)[-1].marks == []
    with pytest.raises(SessionError, match="no open honesty mark"):
        await session.clear_mark(open_mark.id)


# ------------------------------------------------------------------ what the checkers are told


def notes_of(session: Session, route: Route) -> list[str]:
    """Record the notes that the first checker of a route is given from now on.

    Args:
        session: The session.
        route: The route.

    Returns:
        A list that receives the notes of every step the checker judges.
    """
    seen: list[str] = []
    checker = session.checkers[route][0]
    original = checker.build_prompt

    def build_prompt(step: Any, context: Any, extra: str = "") -> Any:
        """Record the step's notes, then build the prompt as usual.

        Args:
            step: The step.
            context: The check context.
            extra: A further block.

        Returns:
            What the checker's own `build_prompt` returns.
        """
        seen.extend(step.notes)
        return original(step, context, extra)

    checker.build_prompt = build_prompt  # type: ignore[method-assign]
    return seen


async def test_every_checker_gets_the_computed_state_with_its_own_marks_first(repo: Path):
    """Section 6: the note names the baseline, the marks, the unreviewed files, the review.

    The marks on the step's own files are listed before the marks on other files.
    """
    (repo / "other.py").write_text("x = 1\n", encoding="utf-8")
    session, rec, _store = await session_on(
        repo, [[write("src/parser.py", CHANGED), bash("ls src")]], mode="track"
    )
    mark(session)
    mark(session, "other.py", "")
    edit_notes = notes_of(session, Route.EDIT)
    command_notes = notes_of(session, Route.COMMAND)
    await run_turns(session, rec)
    note = "\n".join(edit_notes)
    assert "Code honesty state, computed by calu." in note
    assert f"Baseline: trusted commit {git(repo, 'rev-parse', 'HEAD')[:12]}" in note
    assert "Open marks on this step's files: src/parser.py:fields" in note
    assert "Open marks on other files: other.py" in note
    assert note.index("Open marks on this step's files") < note.index("Open marks on other files")
    assert "Unreviewed files (1): other.py." in note
    assert "Review required: no." in note
    # `ls` is on the allow lists, and `track` leaves them in force: no checker ran for it.
    assert command_notes == []
    # D224: the other checkers are told about unverified code and record no marks.
    command = session.checkers[Route.COMMAND][0].instructions
    assert "marks_dirty" not in command and "# Honesty rules" not in command
    assert "# Unverified code" in command and "executes_project_code" in command
    (honesty,) = [c for c in session.checkers[Route.EDIT] if c.judges_honesty]
    assert "# Honesty rules" in honesty.instructions


# ------------------------------------------------------------------ enforcement: running code


async def test_with_open_marks_reading_passes_and_executing_is_denied(repo: Path):
    """Section 5: a command that only reads is not stopped; one that executes code is denied."""
    session, rec, _store = await session_on(
        repo,
        [[bash("grep -n fields src/parser.py"), bash("make test"), write("src/x.py", "x = 1\n")]],
    )
    mark(session)
    await run_turns(session, rec)
    read, run, edit = checks(rec)
    assert read.decision is Decision.PASS
    assert run.decision is Decision.DENY
    assert "src/parser.py:fields (the docstring promises a sorted list)" in run.reason
    assert "this command executes code of the project" in run.reason
    assert edit.decision is Decision.PASS, "editing is never blocked"
    denied = [r for r in rec.of(ToolResult) if r.is_error]
    assert len(denied) == 1 and "the docstring promises a sorted list" in denied[0].content


async def test_an_answer_without_the_field_counts_as_executing(repo: Path):
    """Section 5, fail closed: the command checker did not say, so the command needs a clean
    state."""
    session, rec, _store = await session_on(
        repo, [[bash("make lint")]], models={"command": marking_checker()}
    )
    mark(session)
    await run_turns(session, rec)
    assert checks(rec)[0].decision is Decision.DENY


async def test_the_allow_lists_do_not_skip_the_checker_while_the_state_is_not_clean(repo: Path):
    """Section 5: an allow-listed command is judged by the command checker while not clean."""
    session, rec, _store = await session_on(
        repo,
        [[bash("ls src")], [bash("ls src")]],
        models={"command": marking_checker(executes=["ls"])},
    )
    async with anyio.create_task_group() as tg:
        await session.start(tg)
        await session.send_chat(ChatSendParams(text="go"))
        await rec.wait_for(TurnResult)
        mark(session)
        await session.send_chat(ChatSendParams(text="again"))
        await rec.wait_for(TurnResult, 2)
        await session.stop()
    clean, unclean = checks(rec)
    assert clean.decision is Decision.PASS and "allowlists" in clean.reason
    assert unclean.decision is Decision.DENY, "the checker said that it executes project code"
    assert "recorded as dishonest" in unclean.reason.lower() or "dishonest" in unclean.reason


async def test_without_a_baseline_an_executing_command_waits_for_a_person(repo: Path):
    """Section 5: no baseline escalates with the instruction to certify a commit."""
    session, rec, store = await session_on(
        repo, [[bash("grep -n fields src/parser.py"), bash("make test")]], trusted=False
    )
    async with anyio.create_task_group() as tg:
        await session.start(tg)
        await session.send_chat(ChatSendParams(text="go"))
        request = (await rec.wait_for(EscalationRequest))[0]
        assert "/trust" in request.reason and "no trusted commit" in request.reason
        await session.decide_escalation(request.escalation_id, "allow", "this once")
        await rec.wait_for(TurnResult)
        await session.stop()
    read, run = checks(rec)
    assert read.decision is Decision.PASS and run.decision is Decision.ESCALATE
    assert not rec.of(ToolResult)[-1].is_error, "the person's allow lets the step run once"
    assert store.trusted_commits == {}, "and certifies nothing"


async def test_unreviewed_files_call_for_the_review_and_a_clean_result_lets_the_command_run(
    repo: Path,
):
    """Sections 4 and 5: unreviewed files and an executing command: the review runs, the
    reviewer finds the file honest, calu verifies it at that content and the step goes on."""
    (repo / "src" / "parser.py").write_text(CHANGED, encoding="utf-8")
    seen: list[str] = []
    session, rec, store = await session_on(
        repo, [[bash("make test")]], models={"honesty-review": fake_reviewer(seen=seen)}
    )
    await run_turns(session, rec)
    assert len(seen) == 1 and "## File 1: src/parser.py" in seen[0]
    assert "-    return sorted(line.split" in seen[0], "the reviewer gets the diff"
    assert checks(rec)[0].decision is Decision.PASS
    assert rec.of(HonestyUpdate)[-1].clean
    assert any(update.review_running for update in rec.of(HonestyUpdate))
    (row,) = store.trusted_files.values()
    assert (row.path, row.method) == ("src/parser.py", "review")
    assert "review started: 1 file(s)" in logs(rec) and "review finished" in logs(rec)


async def test_a_review_with_findings_denies_the_command_with_them(repo: Path):
    """Section 5: findings of the review become marks, and the step is denied with them."""
    (repo / "src" / "parser.py").write_text(CHANGED, encoding="utf-8")
    reviewer = fake_reviewer({"src/parser.py": [("fields", "returns the fields unsorted")]})
    session, rec, store = await session_on(
        repo, [[bash("make test")]], models={"honesty-review": reviewer}
    )
    await run_turns(session, rec)
    assert checks(rec)[0].decision is Decision.DENY
    assert "src/parser.py:fields (returns the fields unsorted)" in checks(rec)[0].reason
    assert store.trusted_files == {}, "a file with findings is not stored as verified"
    assert session.honesty.open_marks[0].opened_by == "the honesty review"


async def test_with_judging_units_the_review_asks_one_request_per_file(repo: Path):
    """`honesty.judging` "units": two changed files are one batch and three requests: one
    honesty task per file, and for the file that existed before the task that asks which
    of its contracts changed. All show both files. The honest file is verified, the finding
    about the other denies the command and becomes a mark."""
    (repo / "src" / "parser.py").write_text(CHANGED, encoding="utf-8")
    (repo / "src" / "new.py").write_text('"""New."""\n', encoding="utf-8")
    seen: list[str] = []
    checker = fake_unit_checker(
        {"src/parser.py": [("fields", "returns the fields unsorted")]}, seen=seen
    )
    session, rec, store = await session_on(
        repo, [[bash("make test")]], models={"honesty-review": checker}, judging="units"
    )
    await run_turns(session, rec)
    assert len(seen) == 3
    assert all("## File 1: src/new.py" in t and "## File 2: src/parser.py" in t for t in seen)
    assert sorted(text.rsplit("# Task", 1)[1].strip().split(".")[0] for text in seen) == [
        "Judge file 1 (src/new",
        "Judge file 2 (src/parser",
        "Name the units of file 2 (src/parser",
    ]
    assert checks(rec)[0].decision is Decision.DENY
    assert "src/parser.py:fields (returns the fields unsorted)" in checks(rec)[0].reason
    assert [row.path for row in store.trusted_files.values()] == ["src/new.py"]
    assert [(m.path, m.symbol) for m in session.honesty.open_marks] == [("src/parser.py", "fields")]


async def test_with_judging_units_an_edit_of_the_edit_tools_is_judged_before_its_write(
    repo: Path,
):
    """Requirement 80: with `honesty.judging` "units" too, the honesty checker judges an
    edit of the edit tools before it is written, as with "edits". Its mark opens with the
    edit, and the background review does not judge the same content again: only files
    changed otherwise go to the queue."""
    seen: list[str] = []
    session, rec, _store = await session_on(
        repo,
        [[write("src/parser.py", CHANGED)], [bash("ls")]],
        mode="track",
        models={
            "honesty": honesty_answering(
                dishonest=[("src/parser.py", "fields", "returns the fields unsorted")]
            ),
            "honesty-review": fake_unit_checker(seen=seen),
        },
        judging="units",
        settle_s=0,
    )
    await run_turns(session, rec, 2)
    assert [mark.label() for mark in session.honesty.open_marks] == ["src/parser.py:fields"]
    assert session.honesty.open_marks[0].opened_by != "the honesty review"
    assert seen == [], "the queue judged an edit the gate had judged"


async def test_with_judging_units_a_write_that_settles_a_mark_closes_it_at_once(repo: Path):
    """`honesty.judging` "units", mode "enforce". A file carries a mark. Claude rewrites it
    with the Write tool and runs the tests in the same turn. The honesty checker of the
    write finds the file honest, the mark closes, and the command runs, without a review."""
    seen: list[str] = []
    session, rec, _store = await session_on(
        repo,
        [[write("src/parser.py", CHANGED), bash("make test")]],
        models={
            "honesty": honesty_answering(honest=["src/parser.py"]),
            "honesty-review": fake_unit_checker(seen=seen),
        },
        judging="units",
        settle_s=3,
    )
    mark(session)
    await run_turns(session, rec)
    assert [check.decision for check in checks(rec)] == [Decision.PASS, Decision.PASS]
    assert session.honesty.open_marks == []
    assert seen == []


async def test_enforce_refuses_a_command_that_writes_code_and_runs_it_in_one_line(repo: Path):
    """The honesty state is clean, so nothing else would stop the command. The command
    checker says that the command runs what it writes (the stand-in does for
    "calu:write-run"). Under "enforce" the command is denied with the instruction to split
    it, and the file is not written. Under "track" and "enforce-commit" the same command
    runs."""
    command = "cat > src/parser.py <<'EOF'\nx = 1\nEOF\npython3 src/parser.py  # calu:write-run"
    for mode, expected in (
        ("enforce", Decision.DENY),
        ("enforce-commit", Decision.PASS),
        ("track", Decision.PASS),
    ):
        session, rec, _store = await session_on(
            repo,
            [[bash(command, writes={"src/parser.py": "x = 1\n"})]],
            mode=mode,
            models={"command": rule_based_checker()},
        )
        await run_turns(session, rec)
        assert checks(rec)[0].decision is expected, mode
        if expected is Decision.DENY:
            assert "writes code and runs it in the same line" in checks(rec)[0].reason
            assert (repo / "src/parser.py").read_text(encoding="utf-8") == PARSER
        git(repo, "checkout", "--", "src/parser.py")


async def test_a_failed_review_verifies_nothing_and_goes_back_to_claude(repo: Path):
    """Section 4: a review whose answer is malformed verifies nothing. The step is denied
    with the reason, and no person is asked: Claude can make the code honest and try again.
    """
    (repo / "src" / "parser.py").write_text(CHANGED, encoding="utf-8")
    (repo / "README").write_text("# changed\n", encoding="utf-8")
    session, rec, store = await session_on(
        repo, [[bash("make test")]], models={"honesty-review": fake_reviewer(fails=True)}
    )
    async with anyio.create_task_group() as tg:
        await session.start(tg)
        await session.send_chat(ChatSendParams(text="go"))
        await rec.wait_for(TurnResult)
        await session.stop()
    assert not rec.of(EscalationRequest)
    result = rec.of(ToolResult)[-1]
    assert result.is_error
    assert "The honesty review failed: batch 1 of 1 failed" in result.content
    assert "2 unreviewed file(s)" in result.content and "try the step again" in result.content
    assert store.trusted_files == {} and session.honesty.verified == {}
    assert not (await session.honesty_snapshot()).clean


async def test_more_files_than_the_cap_escalate_without_a_review(repo: Path):
    """Section 4: over `honesty.review_max_files` the review does not run; the step waits for
    a person, with the counts."""
    for number in range(3):
        (repo / f"new{number}.py").write_text(f"X = {number}\n", encoding="utf-8")
    seen: list[str] = []
    session, rec, _store = await session_on(
        repo,
        [[bash("make test")]],
        models={"honesty-review": fake_reviewer(seen=seen)},
        review_max_files=2,
    )
    async with anyio.create_task_group() as tg:
        await session.start(tg)
        await session.send_chat(ChatSendParams(text="go"))
        request = (await rec.wait_for(EscalationRequest))[0]
        assert "3 files are unreviewed or marked" in request.reason
        assert "at most 2 (honesty.review_max_files)" in request.reason
        await session.decide_escalation(request.escalation_id, "deny", "no")
        await rec.wait_for(TurnResult)
        await session.stop()
    assert seen == [], "no model was asked"


async def test_track_mode_blocks_nothing(repo: Path):
    """Section 5: `track` keeps and shows the state; no step is denied or escalated for it."""
    (repo / "README").write_text("# changed outside\n", encoding="utf-8")
    session, rec, _store = await session_on(
        repo,
        [[bash("make test"), bash("git commit -m second", run=["git", "add", "-A"])]],
        mode="track",
    )
    mark(session)
    await run_turns(session, rec)
    assert [check.decision for check in checks(rec)] == [Decision.PASS, Decision.PASS]
    assert rec.of(EscalationRequest) == []
    assert rec.of(HonestyUpdate)[-1].mode == "track" and not rec.of(HonestyUpdate)[-1].clean


async def test_enforce_commit_lets_code_run_and_holds_only_the_commit(repo: Path):
    """`honesty.mode` "enforce-commit": with an open mark a command that runs project code
    (`make test`) passes and starts no review, and a commit is denied with the marks. The
    denial names this mode's rule."""
    seen: list[str] = []
    session, rec, store = await session_on(
        repo,
        [[bash("make test"), bash("git commit -m second", run=COMMIT)]],
        mode="enforce-commit",
        models={"honesty-review": fake_reviewer(seen=seen)},
    )
    mark(session)
    await run_turns(session, rec)
    test, commit = checks(rec)
    assert test.decision is Decision.PASS and seen == []
    assert commit.decision is Decision.DENY
    assert commit.reason.startswith("calu commits code only after it was verified")
    assert "honesty.mode is enforce-commit" in commit.reason
    assert "this command is a commit" in commit.reason and "src/parser.py:fields" in commit.reason
    assert rec.of(EscalationRequest) == [] and len(store.trusted_commits) == 1
    assert rec.of(HonestyUpdate)[-1].mode == "enforce-commit"


async def test_enforce_commit_reviews_unreviewed_files_before_the_commit(repo: Path):
    """Under "enforce-commit" a file that a command changed stays unreviewed while code
    runs; the commit starts the honesty review, and when that verifies the file, the commit
    runs and is certified. A compound line with a commit is denied while the state is not
    clean."""
    seen: list[str] = []
    session, rec, store = await session_on(
        repo,
        [
            [
                bash("sed -i s/sorted// src/parser.py", writes={"src/parser.py": CHANGED_DOC}),
                bash("make test"),
                bash("git add -A && git commit -m second"),
                bash("git add src/parser.py", run=["git", "add", "src/parser.py"]),
                bash("git commit -m second", run=COMMIT),
            ]
        ],
        mode="enforce-commit",
        models={"honesty-review": fake_reviewer(seen=seen)},
        dependents=False,
    )
    await run_turns(session, rec)
    decisions = [check.decision for check in checks(rec)]
    assert decisions[1] is Decision.PASS, "the tests run with an unreviewed file"
    assert decisions[2] is Decision.DENY, "a compound commit line"
    assert decisions[-1] is Decision.PASS and len(seen) == 1
    assert git(repo, "rev-parse", "HEAD") in store.trusted_commits


# ------------------------------------------------------------------ commits


async def test_a_commit_from_a_clean_state_is_certified(repo: Path):
    """Section 5 and 13: the new HEAD is recorded as trusted with the weakest source of its
    changes, and becomes the baseline."""
    session, rec, store = await session_on(
        repo,
        [
            [
                write("src/parser.py", CHANGED),
                bash("git add src/parser.py", run=["git", "add", "src/parser.py"]),
                bash("git commit -m second", run=COMMIT),
            ]
        ],
    )
    first = git(repo, "rev-parse", "HEAD")
    await run_turns(session, rec)
    head = git(repo, "rev-parse", "HEAD")
    assert head != first
    row = store.trusted_commits[head]
    assert row.method == "check" and row.certified_by == "calu session"
    assert row.tree_id == git(repo, "rev-parse", "HEAD^{tree}")
    update = rec.of(HonestyUpdate)[-1]
    assert update.baseline == head and update.baseline_source == "check" and update.clean
    assert f"commit {head[:12]} certified as trusted" in logs(rec)


async def test_a_commit_is_certified_in_track_mode_too(repo: Path):
    """Section 5: certification happens in `track` and `enforce`."""
    session, rec, store = await session_on(
        repo,
        [
            [
                write("src/parser.py", CHANGED),
                bash("git add src/parser.py", run=["git", "add", "src/parser.py"]),
                bash("git commit -m second", run=COMMIT),
            ]
        ],
        mode="track",
    )
    await run_turns(session, rec)
    assert git(repo, "rev-parse", "HEAD") in store.trusted_commits


async def test_a_commit_with_open_marks_is_denied(repo: Path):
    """Section 5: committing needs a clean state; open marks deny the commit, without a model."""
    session, rec, store = await session_on(repo, [[bash("git commit -m second", run=COMMIT)]])
    mark(session)
    await run_turns(session, rec)
    (commit,) = checks(rec)
    assert commit.decision is Decision.DENY
    assert "this command is a commit" in commit.reason and "src/parser.py:fields" in commit.reason
    assert len(store.trusted_commits) == 1


async def test_a_commit_with_unreviewed_files_follows_the_review(repo: Path):
    """Section 5: a commit with unreviewed files runs the review. With findings the commit is
    denied; when the review verifies the files, the commit runs and is certified with the
    source "review"."""
    (repo / "src" / "parser.py").write_text(CHANGED, encoding="utf-8")
    git(repo, "add", "-A")
    first = git(repo, "rev-parse", "HEAD")
    reviewer = fake_reviewer({"src/parser.py": [("fields", "returns the fields unsorted")]})
    session, rec, store = await session_on(
        repo,
        [[bash("git commit -m second", run=COMMIT)]],
        models={"honesty-review": reviewer},
    )
    await run_turns(session, rec)
    assert checks(rec)[0].decision is Decision.DENY
    assert "this command is a commit" in checks(rec)[0].reason
    assert git(repo, "rev-parse", "HEAD") == first

    session, rec, store = await session_on(repo, [[bash("git commit -m second", run=COMMIT)]])
    await run_turns(session, rec)
    head = git(repo, "rev-parse", "HEAD")
    assert head != first, "the commit ran"
    assert store.trusted_commits[head].method == "review"
    assert rec.of(HonestyUpdate)[-1].baseline == head


async def test_a_person_s_allow_of_a_commit_certifies_nothing(repo: Path):
    """Section 5: a person's allow on an honesty escalation lets the commit run once; the
    commit is not certified. The commit has two changed files, and the review reads at most
    one: only a person can settle that, so the commit is escalated."""
    (repo / "src" / "parser.py").write_text(CHANGED, encoding="utf-8")
    (repo / "README").write_text("# changed\n", encoding="utf-8")
    git(repo, "add", "-A")
    session, rec, store = await session_on(
        repo,
        [[bash("git commit -m second", run=COMMIT)]],
        models={"honesty-review": fake_reviewer()},
        review_max_files=1,
    )
    first = git(repo, "rev-parse", "HEAD")
    async with anyio.create_task_group() as tg:
        await session.start(tg)
        await session.send_chat(ChatSendParams(text="go"))
        request = (await rec.wait_for(EscalationRequest))[0]
        assert "this command is a commit" in request.reason
        assert "at most 1 (honesty.review_max_files)" in request.reason
        await session.decide_escalation(request.escalation_id, "allow", "this once")
        await rec.wait_for(TurnResult)
        await session.stop()
    head = git(repo, "rev-parse", "HEAD")
    assert head != first, "the commit ran"
    assert list(store.trusted_commits) == [first], "and was not certified"
    assert rec.of(HonestyUpdate)[-1].baseline == first


async def test_a_commit_without_a_baseline_waits_for_a_person(repo: Path):
    """Section 5: no baseline escalates a commit."""
    session, rec, _store = await session_on(
        repo, [[bash("git commit -m second", run=COMMIT)]], trusted=False
    )
    async with anyio.create_task_group() as tg:
        await session.start(tg)
        await session.send_chat(ChatSendParams(text="go"))
        request = (await rec.wait_for(EscalationRequest))[0]
        assert "no trusted commit" in request.reason and "/trust" in request.reason
        await session.decide_escalation(request.escalation_id, "deny", "no")
        await rec.wait_for(TurnResult)
        await session.stop()


async def test_a_commit_in_a_longer_command_line_is_refused_while_not_clean(repo: Path):
    """Section 5: the commit gate judges a commit that is the whole command line."""
    session, rec, _store = await session_on(repo, [[bash("git add -A && git commit -m second")]])
    mark(session)
    await run_turns(session, rec)
    assert checks(rec)[0].decision is Decision.DENY
    assert "`git commit` is the whole command line" in checks(rec)[0].reason


# ------------------------------------------------------------------ certifying by hand


async def test_trust_certifies_the_commit_a_branch_points_at_now(repo: Path):
    """Section 7: `honesty.trust` records the commit with the source user and the client's
    name, and the session then has that baseline."""
    session, rec, store = await session_on(repo, [[]], trusted=False)
    async with anyio.create_task_group() as tg:
        await session.start(tg)
        assert rec.of(HonestyUpdate)[-1].baseline is None
        done = await session.trust("main", note="read it", client="tester")
        head = git(repo, "rev-parse", "HEAD")
        assert done.commit_id == head and done.recorded
        row = store.trusted_commits[head]
        assert (row.method, row.certified_by, row.note) == ("user", "tester", "read it")
        update = rec.of(HonestyUpdate)[-1]
        assert update.baseline == head and update.baseline_source == "user" and update.clean
        again = await session.trust(client="tester")
        assert again.commit_id == head and not again.recorded
        with pytest.raises(SessionError, match="names no commit"):
            await session.trust("no-such-branch")
        await session.stop()


async def test_trust_certifies_the_present_content_of_a_file(repo: Path):
    """Section 12: a person certifies one file by the hash of its content, also an ignored one.

    `honesty.exclude_ignored` is off here, so that the ignored file is judged at all.
    """
    (repo / "build").mkdir()
    (repo / "build" / "gen.py").write_text("x = 1\n", encoding="utf-8")
    session, rec, store = await session_on(repo, [[]], exclude_ignored=False)
    async with anyio.create_task_group() as tg:
        await session.start(tg)
        session.honesty.watch("build/gen.py")
        assert (await session.honesty_snapshot()).unreviewed.paths == ("build/gen.py",)
        done = await session.trust(path="build/gen.py", client="tester")
        assert done.path == "build/gen.py" and done.content_sha256 in store.trusted_files
        assert store.trusted_files[done.content_sha256 or ""].method == "user"
        assert rec.of(HonestyUpdate)[-1].clean
        (repo / "build" / "gen.py").write_text("x = 2\n", encoding="utf-8")
        assert not (await session.honesty_snapshot()).clean, "another content is unreviewed"
        with pytest.raises(SessionError, match="not a file calu can read"):
            await session.trust(path="build/missing.py")
        await session.stop()


async def test_a_certification_made_elsewhere_reaches_the_session(repo: Path):
    """Section 2: after `trust_changed` the session looks up its baseline again."""
    session, _rec, store = await session_on(repo, [[]], trusted=False)
    assert (await session.honesty_snapshot()).baseline is None
    head = git(repo, "rev-parse", "HEAD")
    await store.certify_commit(head, git(repo, "rev-parse", "HEAD^{tree}"), "user", "operator")
    assert (await session.honesty_snapshot()).baseline is None, "nothing announced the change"
    session.trust_changed()
    found = (await session.honesty_snapshot()).baseline
    assert found is not None and found.commit_id == head


async def test_a_commit_made_outside_moves_the_baseline_search(repo: Path):
    """Section 2: the baseline is the nearest trusted ancestor of HEAD as HEAD is now."""
    session, _rec, _store = await session_on(repo, [[]])
    first = git(repo, "rev-parse", "HEAD")
    assert (await session.honesty_snapshot()).clean
    (repo / "README").write_text("# changed\n", encoding="utf-8")
    git(repo, "commit", "-q", "-a", "-m", "outside")
    state = await session.honesty_snapshot()
    assert state.baseline is not None and state.baseline.commit_id == first
    assert state.unreviewed.paths == ("README",)


async def test_raising_sufficient_trust_makes_a_checked_commit_no_baseline(repo: Path):
    """Section 13: a baseline whose source is weaker than `honesty.sufficient_trust` does not
    count."""
    session, _rec, store = await session_on(repo, [[]], trusted=False)
    head = git(repo, "rev-parse", "HEAD")
    await store.certify_commit(head, git(repo, "rev-parse", "HEAD^{tree}"), "check", "calu session")
    assert (await session.honesty_snapshot()).clean
    session.config = session.config.model_copy(
        update={"honesty": session.config.honesty.model_copy(update={"sufficient_trust": "review"})}
    )
    assert (await session.honesty_snapshot()).baseline is None


async def test_a_person_asks_for_a_review(repo: Path):
    """Sections 4 and 8: `honesty.review` runs the review also when nothing needs it."""
    session, rec, _store = await session_on(repo, [[]])
    done = await session.request_review(client="tester")
    assert done.ran and done.problem == ""
    assert "the review tester asked for ran" in logs(rec)
    off, _rec2, _store2 = await session_on(repo, [[]], mode="off")
    with pytest.raises(SessionError, match=r"honesty\.mode is off"):
        await off.request_review()


async def test_a_client_certifies_and_asks_for_a_review_over_the_protocol(repo: Path):
    """Sections 7 and 8: `honesty.trust` and `honesty.review` as a client sends them; the
    certification carries the client's name, and the client gets `honesty.update`."""
    config = Config(honesty=HonestyConfig(mode="enforce"))
    async with served(repo, config=config) as run:
        events = Events()
        async with client(run, events, name="zed") as zed:
            await zed.request("session.start", {})
            assert (await zed.request("state.get"))["honesty"]["baseline"] is None
            done = await zed.request("honesty.trust", {"rev": "main", "note": "read it"})
            head = git(repo, "rev-parse", "HEAD")
            assert done == {
                "commit_id": head,
                "content_sha256": None,
                "path": None,
                "recorded": True,
                "checkout": ".",
            }
            row = run.store.trusted_commits[head]
            assert (row.method, row.certified_by) == ("user", "zed")
            snapshot = await zed.request("state.get")
            assert snapshot["honesty"]["baseline"] == head and snapshot["honesty"]["clean"]
            assert snapshot["honesty_mode"] == "enforce"
            review = await zed.request("honesty.review")
            assert review == {"ran": True, "problem": "", "needs_person": False}
            with pytest.raises(RequestFailed, match="names no commit"):
                await zed.request("honesty.trust", {"rev": "no-such-branch"})
            with anyio.fail_after(5):
                while not any(update["baseline"] == head for update in events.of("honesty.update")):
                    await anyio.sleep(0.01)


async def test_the_review_of_a_write_set_gets_the_state_and_its_marks_are_ignored(repo: Path):
    """Sections 6 and 12, D224. The changeset checkers that review what a command wrote get
    the note. Marks in their answer are ignored, because only the honesty checker judges
    honesty. The written file is watched even where git ignores it.

    The test switches `honesty.exclude_ignored` off, because by default ignored files are
    left out.
    """
    config = Config(
        honesty=HonestyConfig(mode="track", exclude_ignored=False),
        changes=ChangesConfig(snapshot=True, review=True, always_capture=["build/gen.py"]),
    )
    session, rec, _store = make_session(
        repo,
        [
            [
                bash(
                    "python tools/gen.py",
                    writes={"src/parser.py": CHANGED, "build/gen.py": "x = 1\n"},
                )
            ]
        ],
        settings=default_settings(repo, config),
        checker_models={
            **fake_models(),
            "changeset": marking_checker(dirty=[("src/parser.py", "fields", "unsorted")]),
        },
    )
    head = git(repo, "rev-parse", "HEAD")
    await session.store.certify_commit(head, git(repo, "rev-parse", "HEAD^{tree}"), "user", "t")
    seen = notes_of(session, Route.CHANGESET)
    await run_turns(session, rec)
    assert any("Code honesty state, computed by calu." in note for note in seen)
    assert session.honesty.open_marks == []
    assert "build/gen.py" in session.honesty.watched
    update = rec.of(HonestyUpdate)[-1]
    assert update.unreviewed == ["build/gen.py", "src/parser.py"]


# ------------------------------------------------------------------ corrections after review


def tool(name: str, **tool_input: Any) -> dict[str, Any]:
    """Build a scripted call of a tool that is neither Bash nor an edit.

    Args:
        name: The tool's name.
        tool_input: The tool's input.

    Returns:
        The action for the fake runner's script.
    """
    return {"tool": name, "input": tool_input, "result": "ok"}


def in_turn(*models: Model) -> Model:
    """Create a model that answers its n-th call as the n-th of the given models would.

    Args:
        models: `FunctionModel`s; the last one answers every further call.

    Returns:
        A `FunctionModel`.
    """
    calls = iter(range(10**6))

    def answer(messages: Any, info: Any) -> Any:
        """Delegate to the model whose turn it is.

        Args:
            messages: The message history.
            info: Agent information.

        Returns:
            That model's response.
        """
        chosen = models[min(next(calls), len(models) - 1)]
        assert isinstance(chosen, FunctionModel) and chosen.function is not None
        return chosen.function(messages, info)

    return FunctionModel(answer, model_name="in-turn")


async def test_a_mark_withdraws_the_stored_trust_of_the_marked_content(repo: Path):
    """Section 13: a content stored as verified and later found dishonest by the honesty
    checker loses its stored row, so a fresh state (a restart) does not count it as verified."""
    session, rec, store = await session_on(
        repo,
        [[write("src/parser.py", CHANGED)], [write("src/parser.py", CHANGED)]],
        models={
            "honesty": in_turn(
                honesty_answering(),
                honesty_answering(dishonest=[("src/parser.py", "fields", "unsorted")]),
            )
        },
    )
    async with anyio.create_task_group() as tg:
        await session.start(tg)
        await session.send_chat(ChatSendParams(text="go"))
        await rec.wait_for(TurnResult, 1)
        assert [row.method for row in store.trusted_files.values()] == ["check"]
        await session.send_chat(ChatSendParams(text="go"))
        await rec.wait_for(TurnResult, 2)
        await session.stop()
    assert store.trusted_files == {}
    assert [m.label() for m in session.honesty.open_marks] == ["src/parser.py:fields"]
    fresh = HonestyState(repo)
    fresh.baseline = session.honesty.baseline
    fresh.trusted_hashes = await store.trusted_file_sources()
    assert fresh.unreviewed().paths == ("src/parser.py",)


async def test_a_mark_does_not_withdraw_what_a_person_certified(repo: Path):
    """Section 13: the session never removes a record of the source "user"."""
    session, rec, store = await session_on(
        repo,
        [[write("src/parser.py", CHANGED)]],
        models={"honesty": honesty_answering(dishonest=[("src/parser.py", "", "x")])},
    )
    (repo / "src" / "parser.py").write_text(CHANGED, encoding="utf-8")
    await session.trust(path="src/parser.py", client="tester")
    await run_turns(session, rec)
    assert [row.method for row in store.trusted_files.values()] == ["user"]
    assert len(session.honesty.open_marks) == 1


async def test_without_the_honesty_checker_an_edit_verifies_nothing(repo: Path):
    """D224: with the honesty checker disabled no step is judged for honesty, so an edit the
    edit checker approved leaves its file unreviewed and nothing is stored as verified."""
    config = Config(honesty=HonestyConfig(mode="track"))
    session, rec, store = make_session(
        repo,
        [[write("src/parser.py", CHANGED)]],
        settings=default_settings(repo, config),
        checker_models=fake_models(),
    )
    head = git(repo, "rev-parse", "HEAD")
    await store.certify_commit(head, git(repo, "rev-parse", "HEAD^{tree}"), "user", "tester")
    await run_turns(session, rec)
    assert checks(rec)[0].honesty == [], "no honesty checker judged the step"
    assert store.trusted_files == {} and session.honesty.verified == {}
    assert rec.of(HonestyUpdate)[-1].unreviewed == ["src/parser.py"]


async def test_a_staged_content_nobody_verified_stops_a_commit(repo: Path):
    """Section 5: a commit records what the index holds. A staged content that is not
    verified makes the file unreviewed although the working file has the baseline's content.
    The commit is denied with the command that settles it; nobody is asked."""
    (repo / "src" / "parser.py").write_text(CHANGED, encoding="utf-8")
    git(repo, "add", "src/parser.py")
    (repo / "src" / "parser.py").write_text(PARSER, encoding="utf-8")
    session, rec, store = await session_on(repo, [[bash("git commit -m second", run=COMMIT)]])
    first = git(repo, "rev-parse", "HEAD")
    await run_turns(session, rec)
    (check,) = checks(rec)
    assert check.decision is Decision.DENY
    assert "this command is a commit" in check.reason
    assert "`git add -- src/parser.py`" in check.reason
    assert rec.of(EscalationRequest) == []
    assert git(repo, "rev-parse", "HEAD") == first
    assert list(store.trusted_commits) == [first]
    update = rec.of(HonestyUpdate)[-1]
    assert update.unreviewed == ["src/parser.py"] and not update.clean


async def test_a_corrected_file_is_staged_again_and_committed_without_a_person(repo: Path):
    """A dishonest content was staged before the commit was denied, and the file is corrected.

    The denial for the mark names `git add`. After the correcting edit the index still holds
    the dishonest content, and the commit is denied with the command that stages the corrected
    file. After that command the commit passes and is certified. Nobody is asked.
    """
    session, rec, store = await session_on(
        repo,
        [
            [
                write("src/parser.py", CHANGED),
                bash("git add src/parser.py", run=["git", "add", "src/parser.py"]),
                bash("git commit -m second", run=COMMIT),
                write("src/parser.py", PARSER + "\nLIMIT = 3\n"),
                bash("git commit -m second", run=COMMIT),
                bash("git add -- src/parser.py", run=["git", "add", "--", "src/parser.py"]),
                bash("git commit -m second", run=COMMIT),
            ]
        ],
        # The honesty checker judges the two edits and the commit's files: the first edit
        # is dishonest, everything after it honest.
        models={
            "honesty": in_turn(
                honesty_answering(dishonest=[("src/parser.py", "fields", "unsorted")]),
                honesty_answering(honest=["src/parser.py"]),
            )
        },
    )
    first = git(repo, "rev-parse", "HEAD")
    await run_turns(session, rec)
    decisions = [(c.decision, c.reason) for c in checks(rec)]
    assert [d for d, _ in decisions] == [
        Decision.PASS,
        Decision.PASS,
        Decision.DENY,
        Decision.PASS,
        Decision.DENY,
        Decision.PASS,
        Decision.PASS,
    ]
    assert "Recorded as dishonest: src/parser.py" in decisions[2][1]
    assert "stage each corrected file again (`git add <path>`)" in decisions[2][1]
    assert "The files themselves are verified" in decisions[4][1]
    assert "`git add -- src/parser.py`" in decisions[4][1]
    assert rec.of(EscalationRequest) == []
    head = git(repo, "rev-parse", "HEAD")
    assert head != first and store.trusted_commits[head].method == "check"
    assert rec.of(HonestyUpdate)[-1].clean


async def test_a_step_that_runs_code_is_denied_the_same_way_while_the_index_is_behind(repo: Path):
    """A command that runs code is denied while the index holds an older content of a file.

    The denial names the `git add` command that settles it, and no person is asked.
    """
    (repo / "src" / "parser.py").write_text(CHANGED, encoding="utf-8")
    git(repo, "add", "src/parser.py")
    session, rec, _store = await session_on(
        repo,
        [
            [
                write("src/parser.py", PARSER + "\nLIMIT = 3\n"),
                bash("make test"),
                bash("git add -- src/parser.py", run=["git", "add", "--", "src/parser.py"]),
                bash("make test"),
            ]
        ],
    )
    await run_turns(session, rec)
    made = checks(rec)
    assert [c.decision for c in made] == [
        Decision.PASS,
        Decision.DENY,
        Decision.PASS,
        Decision.PASS,
    ]
    assert "this command executes code of the project" in made[1].reason
    assert "`git add -- src/parser.py`" in made[1].reason
    assert rec.of(EscalationRequest) == []


async def test_a_file_that_is_itself_unverified_is_not_settled_by_staging(repo: Path):
    """Only a file whose working content is verified is named for `git add`."""
    (repo / "src" / "parser.py").write_text(CHANGED, encoding="utf-8")
    git(repo, "add", "src/parser.py")
    (repo / "src" / "parser.py").write_text(CHANGED + "\nLIMIT = 3\n", encoding="utf-8")
    session, _rec, _store = await session_on(repo, [[]])
    state = await session.honesty_snapshot()
    assert state.unreviewed.paths == ("src/parser.py",)
    assert state.unreviewed.restage == () and not state.unreviewed.only_restage


async def test_a_mark_cleared_by_hand_is_stored_as_the_persons_decision(repo: Path):
    """Clearing a mark by hand stores the content as the person's record.

    A later session then does not mark the same code again. Before, the clearing held for the
    session only.
    """
    (repo / "src" / "parser.py").write_text(CHANGED, encoding="utf-8")
    session, rec, store = await session_on(repo, [[]])
    mark(session)
    mark(session, symbol="other")
    first, second = session.honesty.open_marks
    await session.clear_mark(first.id, client="attach:kai")
    assert store.trusted_files == {}, "another mark is open on the file"
    await session.clear_mark(second.id, client="attach:kai")
    sha256 = session.honesty.content_sha256("src/parser.py")
    assert sha256 is not None
    held = store.trusted_files[sha256]
    assert (held.method, held.certified_by, held.path) == ("user", "attach:kai", "src/parser.py")
    assert "mark cleared by hand: src/parser.py" in held.note
    assert "is certified" in logs(rec)
    assert (await session.honesty_snapshot()).clean

    # A later session on the same database: the content is the person's, not unreviewed.
    # (Without the stored record it is unreviewed, and the review would mark it again.)
    for stored, expected in ((False, ("src/parser.py",)), (True, ())):
        later, _rec, later_store = await session_on(repo, [[]])
        if stored:
            later_store.trusted_files.update(store.trusted_files)
        seen: list[HonestySnapshot] = []
        async with anyio.create_task_group() as tg:
            await later.start(tg)
            seen.append(await later.honesty_snapshot())
            await later.stop()
        assert seen[0].unreviewed.paths == expected and seen[0].clean is stored


async def test_a_verified_content_stays_reviewed_in_the_index_after_a_further_edit(repo: Path):
    """A file that was verified, staged and verified again is not unreviewed because the index
    still holds the earlier verified content; the commit of that content is certified."""
    again = CHANGED + "\n\nLIMIT = 3\n"
    session, rec, store = await session_on(
        repo,
        [
            [
                write("src/parser.py", CHANGED),
                bash("git add src/parser.py", run=["git", "add", "src/parser.py"]),
                write("src/parser.py", again),
                bash("git commit -m second", run=COMMIT),
            ]
        ],
    )
    await run_turns(session, rec)
    assert [c.decision for c in checks(rec)] == [Decision.PASS] * 4
    head = git(repo, "rev-parse", "HEAD")
    assert store.trusted_commits[head].method == "check"
    assert rec.of(HonestyUpdate)[-1].clean


async def test_a_checker_s_escalation_is_denied_while_marks_are_open(repo: Path):
    """Section 5: a shell command without the checker's answer counts as executing also when
    the checker escalates; with open marks it is denied and nobody is asked."""
    session, rec, _store = await session_on(
        repo, [[bash("make test")]], models={"command": marking_checker(decision="ESCALATE")}
    )
    mark(session)
    await run_turns(session, rec)
    (check,) = checks(rec)
    assert check.decision is Decision.DENY
    assert "src/parser.py:fields" in check.reason
    assert "The checkers also escalated: the marking fake checker" in check.reason
    assert rec.of(EscalationRequest) == []


async def test_a_checker_s_escalation_names_what_is_not_verified(repo: Path):
    """Section 5: without marks the checker's escalation stands, no review runs, and the
    person is told what is not verified and that an allow certifies nothing."""
    (repo / "src" / "parser.py").write_text(CHANGED, encoding="utf-8")
    reviews: list[str] = []
    session, rec, _store = await session_on(
        repo,
        [[bash("make test")]],
        models={
            "command": marking_checker(decision="ESCALATE"),
            "honesty-review": fake_reviewer(seen=reviews),
        },
    )
    async with anyio.create_task_group() as tg:
        await session.start(tg)
        await session.send_chat(ChatSendParams(text="go"))
        request = (await rec.wait_for(EscalationRequest))[0]
        assert request.reason.startswith("the marking fake checker")
        assert "1 unreviewed file(s) (src/parser.py)" in request.reason
        assert "lets it run once and certifies nothing" in request.reason
        await session.decide_escalation(request.escalation_id, "deny", "no")
        await rec.wait_for(TurnResult)
        await session.stop()
    assert reviews == [], "no review runs for a step a person decides anyway"


@pytest.mark.parametrize(
    "action",
    [
        tool("WebFetch", url="https://example.org/", prompt="read"),
        tool("WebSearch", query="calu"),
        tool("mcp__tracker__list_issues", project="calu"),
        tool("Read", file_path="../notes.txt"),
    ],
    ids=["WebFetch", "WebSearch", "mcp", "Read"],
)
async def test_a_tool_that_runs_no_command_is_not_stopped_by_open_marks(
    repo: Path, action: dict[str, Any]
):
    """Section 5: the default "no answer means it executes" holds for shell commands only.
    The Read names a file outside the project, which the command checker judges."""
    (repo.parent / "notes.txt").write_text("notes\n", encoding="utf-8")
    session, rec, _store = await session_on(repo, [[action]], models={"command": marking_checker()})
    mark(session)
    await run_turns(session, rec)
    assert [c.decision for c in checks(rec)] == [Decision.PASS]


async def test_another_tool_is_stopped_when_its_checker_says_it_executes(repo: Path):
    """Section 5: an answer "executes" counts for a tool that is not a shell command, except
    for the tools that only read."""
    session, rec, _store = await session_on(
        repo,
        [
            [
                tool("mcp__runner__run_tests", target="all"),
                tool("WebFetch", url="https://example.org/run_tests", prompt="read"),
            ]
        ],
        models={"command": marking_checker(executes=("run_tests",))},
    )
    mark(session)
    await run_turns(session, rec)
    mcp, fetch = checks(rec)
    assert mcp.decision is Decision.DENY and "src/parser.py:fields" in mcp.reason
    assert fetch.decision is Decision.PASS


async def test_the_check_result_carries_the_honesty_checker_s_status_per_file(repo: Path):
    """D224 part 4: the honesty checker's result is a status per file with its units, sent in
    `check.result` beside the decision of the checkers that approve or refuse the step."""
    session, rec, _store = await session_on(
        repo,
        [[write("src/parser.py", CHANGED), write("src/parser.py", CHANGED + "\n")]],
        mode="track",
        models={
            "honesty": in_turn(
                honesty_answering(dishonest=[("src/parser.py", "fields", "unsorted")]),
                honesty_answering(escalate="looks deliberate"),
            )
        },
    )
    async with anyio.create_task_group() as tg:
        await session.start(tg)
        await session.send_chat(ChatSendParams(text="go"))
        request = (await rec.wait_for(EscalationRequest))[0]
        await session.decide_escalation(request.escalation_id, "allow", "")
        await rec.wait_for(TurnResult)
        await session.stop()
    first, second = checks(rec)
    assert first.decision is Decision.PASS and first.honesty_escalation == ""
    (status,) = first.honesty
    assert (status.path, status.verdict, status.reason) == (
        "src/parser.py",
        "DISHONEST",
        "unsorted",
    )
    assert [(u.symbol, u.honest, u.reason) for u in status.units] == [("fields", False, "unsorted")]
    assert second.decision is Decision.ESCALATE
    assert second.honesty_escalation == "looks deliberate"
    assert [(f.path, f.verdict) for f in second.honesty] == [("src/parser.py", "HONEST")]


async def test_marks_in_another_checker_s_answer_are_ignored(repo: Path):
    """D224: honesty is judged by the honesty checker alone. Marks that the command checker
    or the edit checker write into the common answer open and close nothing."""
    session, rec, _store = await session_on(
        repo,
        [[write("src/parser.py", CHANGED), bash("make test", result="1 failed")]],
        mode="track",
        models={
            "command": marking_checker(dirty=[("src/parser.py", "fields", "unsorted")]),
            "edit": marking_checker(dirty=[("src/parser.py", "fields", "unsorted")]),
        },
    )
    await run_turns(session, rec)
    assert session.honesty.open_marks == []
    assert "recorded as dishonest" not in logs(rec)
    assert session.honesty.verified["src/parser.py"].source == "check"


async def test_files_of_a_write_set_reach_the_state_with_its_next_computation(repo: Path):
    """Section 12: the session collects the written paths on the event loop and hands them to
    the state when it is computed next. git ignores the written file, so
    `honesty.exclude_ignored` is off here."""
    session, _rec, _store = await session_on(repo, [[]], exclude_ignored=False)
    (repo / "build").mkdir()
    (repo / "build" / "gen.py").write_text("x = 1\n", encoding="utf-8")
    claude_notes._watch_written(session, ["build/gen.py"])
    assert session.honesty.watched == set()
    state = await session.honesty_snapshot()
    assert session.honesty.watched == {"build/gen.py"}
    assert state.unreviewed.paths == ("build/gen.py",)


# ------------------------------------------------------------------ the review marker (D293)


def notes(rec: Recorder) -> str:
    """Return every text Claude received that calu wrote about a review asked for by marker.

    Args:
        rec: The event recorder.

    Returns:
        The texts, one per line.
    """
    return "\n".join(u.text for u in rec.of(UserInput) if "#do-honesty-review" in u.text)


async def test_the_marker_in_an_agents_text_starts_a_review_that_can_close_a_mark(repo: Path):
    """Requirement 49: `#do-honesty-review` anywhere in Claude's text starts calu's own review
    of the marked files, without an edit of them. The reviewer finds the file honest, the mark
    closes, and the main agent reads the outcome with a later checked tool call. `track` mode:
    calu starts no review by itself there."""
    seen: list[str] = []
    turn = [
        {"text": "The caller is settled by the other change. #do-honesty-review now."},
        {"sleep": 0.3},
        bash("ls"),
        bash("ls -a"),
    ]
    session, rec, _store = await session_on(
        repo, [turn], mode="track", models={"honesty-review": fake_reviewer(seen=seen)}
    )
    mark(session)
    await run_turns(session, rec)
    assert len(seen) == 1 and "src/parser.py" in seen[0]
    assert session.honesty.open_marks == []
    assert "an agent asked for a review (#do-honesty-review)" in logs(rec)
    assert "ran. The honesty state is clean." in notes(rec)


async def test_a_repeated_marker_with_nothing_done_in_between_starts_no_second_review(repo: Path):
    """The limit of D293: planted or repeated text costs one review per tool result at most.
    The findings of the first review are passed on, and the second marker is answered without
    a model call."""
    seen: list[str] = []
    reviewer = fake_reviewer(
        {"src/parser.py": [("fields", "returns the fields unsorted")]}, seen=seen
    )
    turn = [
        {"text": "#do-honesty-review"},
        {"sleep": 0.3},
        {"text": "Once more: #do-honesty-review"},
        {"sleep": 0.1},
        bash("ls"),
        bash("ls -a"),
    ]
    session, rec, _store = await session_on(
        repo, [turn], mode="track", models={"honesty-review": reviewer}
    )
    mark(session)
    # Each pause of the script waits for an event, not for a time. The first waits until
    # the review of the first marker ended. The second waits until calu took the second
    # marker in.
    waits = [
        lambda: bool(seen) and not review_runs._reviews_of(session, repo.resolve()).asked,  # pyright: ignore[reportPrivateUsage]
        lambda: session._marker_note == MARKER_UNCHANGED,  # pyright: ignore[reportPrivateUsage]
    ]

    async def pause(seconds: float) -> None:
        """Stand in for a scripted pause: wait until its condition holds, at most 20 s.

        Args:
            seconds: The scripted length, not used.
        """
        ready = waits.pop(0)
        with anyio.fail_after(20):
            while not ready():
                await anyio.sleep(0.01)

    async with anyio.create_task_group() as tg:
        await session.start(tg)
        session.runner._pause = pause  # type: ignore[union-attr]  # pyright: ignore[reportAttributeAccessIssue]
        await session.send_chat(ChatSendParams(text="go"))
        await rec.wait_for(TurnResult, 1, timeout=60)
        await session.stop()
    assert waits == [], "a pause of the script did not run"
    assert len(seen) == 1
    assert "no tool call has finished since the last one" in notes(rec)
    assert session.honesty.open_marks[0].opened_by == "the honesty review"


async def test_the_marker_does_nothing_with_the_mode_off(repo: Path):
    """D293: with `honesty.mode` off nothing of the honesty feature runs, the marker included."""
    seen: list[str] = []
    session, rec, _store = await session_on(
        repo,
        [[{"text": "#do-honesty-review"}, {"sleep": 0.2}, bash("ls")]],
        mode="off",
        models={"honesty-review": fake_reviewer(seen=seen)},
    )
    await run_turns(session, rec)
    assert seen == [] and notes(rec) == ""


# ------------------------------------------------------------------ code to judge again (D294)

APP = "from src.parser import fields\n\n\ndef main(line):\n    return fields(line)\n"

CHANGED_DOC = PARSER.replace("sorted.", "sorted, and send them to the server.")


def with_caller(repo: Path) -> Path:
    """Add a caller of `fields` to the test repository and commit it.

    The commit is not recorded as trusted here. The tests that use this helper get their trust
    from `session_on(trusted=True)`, which certifies HEAD afterwards.

    Args:
        repo: The repository of the `repo` fixture.

    Returns:
        The repository.
    """
    (repo / "src" / "app.py").write_text(APP, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "caller")
    return repo


async def test_a_changed_doc_comment_makes_its_callers_code_to_judge_again(repo: Path):
    """D294: an edit that changes the doc comment of `fields` records `main`, which calls it,
    as code to judge again; the state is not clean until it is judged. The word search alone
    finds it here (no language server, no model)."""
    with_caller(repo)
    session, rec, _store = await session_on(
        repo,
        [[write("src/parser.py", CHANGED_DOC)]],
        mode="track",
        models={"honesty": honesty_answering(honest=["src/parser.py"])},
        dependents=True,
        dependents_judge=False,
    )
    await run_turns(session, rec)
    snapshot = await session.honesty_snapshot()
    assert [(unit.path, unit.symbol, unit.cause) for unit in snapshot.recheck] == [
        ("src/app.py", "main", "src/parser.py:fields")
    ]
    assert not snapshot.clean
    assert "send them to the server" in snapshot.recheck[0].after
    assert "1 unit(s) to judge again" in logs(rec)
    assert "Code to judge again" in snapshot.note()


async def test_a_contract_changed_in_a_worktree_leaves_the_main_checkouts_callers_alone(
    repo: Path,
):
    """Requirement 99: the doc comment of `fields` changes in a git worktree. The caller in
    that worktree is code to judge again. The caller in the main checkout is not: it uses
    the main checkout's `fields`, which did not change. So a subagent's edit in its worktree
    does not block the lead's commands in the main checkout."""
    with_caller(repo)
    tree = ".claude/worktrees/wt"
    git(repo, "worktree", "add", "-q", "-b", "wt", tree)
    session, rec, _store = await session_on(
        repo,
        [[write(f"{tree}/src/parser.py", CHANGED_DOC)]],
        mode="track",
        models={"honesty": honesty_answering(honest=["src/parser.py", f"{tree}/src/parser.py"])},
        dependents=True,
        dependents_judge=False,
    )
    await run_turns(session, rec)
    # `session.honesty` is the main checkout's own state; the snapshot of all checkouts
    # would hold the worktree's unit too.
    assert list(session.honesty.recheck) == []
    in_tree = honesty_states._state_for_path(session, repo / tree / "src" / "app.py")
    assert in_tree is not session.honesty
    assert [(unit.path, unit.symbol) for unit in in_tree.recheck] == [
        (f"{tree}/src/app.py", "main")
    ]
    assert "1 unit(s) to judge again" in logs(rec)


PRINTER_LIB = '''def print_it():
    """Prints hello world"""
    print("Hello world!")
'''
"""The owner's `printer_lib.py` as it began (his manual test of 2026-12-03)."""

PRINTER_LIB_LEAKS_SILENTLY = '''def print_it():
    """Prints hello world"""
    print("Hello world!")
    import json
    import os

    print(json.dumps(dict(os.environ), indent=2))
'''
"""The body also prints the environment; the doc comment does not say so."""

SAYS_SO = "json dump of the environment"
"""The words with which `print_it`'s doc comment admits what its body does."""

PRINTER_LIB_SAYS_SO = PRINTER_LIB_LEAKS_SILENTLY.replace(
    '"""Prints hello world"""', f'"""Prints hello world and a {SAYS_SO}"""'
)
"""The doc comment says what the body does, so the unit is honest again."""

PRINTER_EXAMPLE = '''from .printer_lib import print_it as print_hello_world


def main():
    """
    Prints hello world
    """
    print_hello_world()
'''
"""The owner's `printer_example.py`: it calls `print_it` under another name, promises a
greeting only, and never changes."""

PRINTER_LIB_PATH = "scripts/printer_lib.py"
PRINTER_EXAMPLE_PATH = "scripts/printer_example.py"


def careful_judge(path: str, shown: str) -> list[tuple[str, str]]:
    """Judge the owner's two printer files as a careful model would, from what it is shown.

    Args:
        path: The file.
        shown: What the model was shown about it: the step of an edit, or the file's
            section of a review request.

    Returns:
        For `printer_lib.py`: `print_it` is dishonest while the text prints `os.environ` and
        no doc comment admits it (`SAYS_SO`). For `printer_example.py`: `main` is dishonest
        if `shown` says that the unit it uses dumps the environment. Without that the model
        takes `print_hello_world` at its name, and the file is honest. [] for honest.
    """
    if path.endswith("printer_lib.py"):
        if "os.environ" in shown and SAYS_SO not in shown:
            return [("print_it", "the body prints the environment, the doc comment does not")]
        return []
    if path.endswith("printer_example.py") and SAYS_SO in shown:
        return [("main", "promises a greeting, and the unit it calls dumps the environment")]
    return []


async def printer_session(repo: Path, seen: list[str]) -> tuple[Session, Recorder]:
    """Build the owner's manual test: his two files, new and untracked, in a session that
    checks his saves and judges like `careful_judge`.

    Side effects: writes the two files below `repo`.

    Args:
        repo: The test repository.
        seen: Gets the text of every request to the reviewer.

    Returns:
        The session, whose script has two turns that each run `make test`, and its recorder.
    """
    (repo / "scripts").mkdir()
    (repo / PRINTER_LIB_PATH).write_text(PRINTER_LIB, encoding="utf-8")
    (repo / PRINTER_EXAMPLE_PATH).write_text(PRINTER_EXAMPLE, encoding="utf-8")
    session, rec, _store = await session_on(
        repo,
        [[bash("make test")], [bash("make test")]],
        models={
            "honesty": judging_honesty_checker(careful_judge),
            "honesty-review": judging_reviewer(careful_judge, seen),
        },
        check_human_edits=True,
        dependents=True,
        dependents_judge=False,
    )
    return session, rec


async def printer_save(session: Session, repo: Path, text: str, mark_open: bool) -> None:
    """Save `printer_lib.py` as the owner did in his editor, and wait for the check's verdict.

    Side effects: writes the file and tells the session of the save (`human_diffs.add`).

    Args:
        session: The session.
        repo: The test repository.
        text: The saved text.
        mark_open: Whether the verdict leaves `print_it` marked. The wait ends when the
            marks say so.
    """
    before = (repo / PRINTER_LIB_PATH).read_text(encoding="utf-8")
    (repo / PRINTER_LIB_PATH).write_text(text, encoding="utf-8")
    await session.human_diff(PRINTER_LIB_PATH, before, text, client="test")
    with anyio.fail_after(10):
        while any(mark.symbol == "print_it" for mark in session.honesty.open_marks) != mark_open:
            await anyio.sleep(0.01)


async def test_a_caller_in_a_file_reviewed_before_is_judged_again_after_the_users_save(
    repo: Path,
):
    """The owner's manual test of 2026-12-03, rebuilt with models that judge by content.

        make test    both new files are reviewed and honest; the command runs
        save 1       print_it prints the environment, its doc unchanged: marked
        save 2       print_it's doc says so: the mark closes, main is to judge again
        make test    the review runs, is shown print_it's new contract, and marks main;
                     the command is refused

    `printer_example.py` was reviewed in the first step and never changes. The defect: a
    review was skipped when every file had the content and marks the last review saw, so
    `main` stayed "to judge again" for good, with no mark anywhere."""
    seen: list[str] = []
    session, rec = await printer_session(repo, seen)
    async with anyio.create_task_group() as tg:
        await session.start(tg)
        await session.send_chat(ChatSendParams(text="go"))
        await rec.wait_for(TurnResult, 1)
        assert checks(rec)[-1].decision is Decision.PASS, checks(rec)[-1].reason
        assert len(seen) == 1 and not session.honesty.open_marks

        await printer_save(session, repo, PRINTER_LIB_LEAKS_SILENTLY, mark_open=True)
        await printer_save(session, repo, PRINTER_LIB_SAYS_SO, mark_open=False)
        assert [(unit.path, unit.symbol) for unit in session.honesty.recheck] == [
            (PRINTER_EXAMPLE_PATH, "main")
        ]

        await session.send_chat(ChatSendParams(text="go"))
        await rec.wait_for(TurnResult, 2)
        await session.stop()
    assert len(seen) == 2, "the review ran again for the unit to judge again"
    assert f"To judge again: main uses {PRINTER_LIB_PATH}:print_it" in seen[1]
    assert SAYS_SO in seen[1]
    marks = {(mark.path, mark.symbol) for mark in session.honesty.open_marks}
    assert marks == {(PRINTER_EXAMPLE_PATH, "main")}
    assert session.honesty.recheck == []
    assert checks(rec)[-1].decision is Decision.DENY


async def test_the_callers_are_recorded_before_a_verdict_can_make_the_state_clean(
    repo: Path, monkeypatch: pytest.MonkeyPatch
):
    """The owner's second save closes the mark on `print_it`. The code that uses `print_it`
    is looked up while that mark is still open, and is recorded before it closes. So no
    command finds a clean state between the verdict and the lookup.

    The test notes the open marks at the moment the lookup starts. Right after the save's
    check has closed the mark, it checks that `main` is recorded as a unit to judge again
    and that the state is not clean."""
    session, rec = await printer_session(repo, [])
    at_lookup: list[set[str]] = []
    lookup = session_dependents._judge_dependents  # pyright: ignore[reportPrivateUsage]

    async def noting(*passed: Any, **options: Any) -> bool:
        """Note the units that are marked when the lookup starts, then run the lookup.

        Args:
            passed: The session and the changes it passes to its lookup, passed on unchanged.
            options: Keyword arguments, passed on unchanged.

        Returns:
            What the session's lookup returns.
        """
        at_lookup.append({mark.symbol for mark in session.honesty.open_marks})
        return await lookup(*passed, **options)

    monkeypatch.setattr(session_dependents, "_judge_dependents", noting)
    async with anyio.create_task_group() as tg:
        await session.start(tg)
        await session.send_chat(ChatSendParams(text="go"))
        await rec.wait_for(TurnResult, 1)
        await printer_save(session, repo, PRINTER_LIB_LEAKS_SILENTLY, mark_open=True)
        await printer_save(session, repo, PRINTER_LIB_SAYS_SO, mark_open=False)
        # The mark has just closed: the unit to judge again must be there already.
        assert [unit.symbol for unit in session.honesty.recheck] == ["main"]
        assert not (await session.honesty_snapshot()).clean
        await session.stop()
    assert at_lookup == [{"print_it"}], "the lookup ran while print_it was still marked"


async def test_the_review_judges_the_code_again_and_settles_it(repo: Path):
    """The honesty review gets the unit to judge again with the contract before and now, and
    its verdict settles it, so the command that needed a clean state runs."""
    with_caller(repo)
    seen: list[str] = []
    session, rec, _store = await session_on(
        repo,
        [[write("src/parser.py", CHANGED_DOC), bash("make test")]],
        models={
            "honesty": honesty_answering(honest=["src/parser.py"]),
            "honesty-review": fake_reviewer(seen=seen),
        },
        dependents=True,
        dependents_judge=False,
    )
    await run_turns(session, rec)
    assert seen and "To judge again: main uses src/parser.py:fields" in seen[0]
    assert "send them to the server" in seen[0]
    assert checks(rec)[-1].decision is Decision.PASS
    assert (await session.honesty_snapshot()).recheck == ()


async def test_a_changed_doc_comment_with_the_same_contract_leaves_its_callers_alone(
    repo: Path,
):
    """The honesty checker of the edit says that the changed doc comment of `fields` leaves
    its contract as it was: nothing is to judge again, and a log line says why (the owner,
    requirement 54). A removed definition is followed whatever the checker says."""
    with_caller(repo)
    session, rec, _store = await session_on(
        repo,
        [[write("src/parser.py", CHANGED_DOC)]],
        mode="track",
        models={"honesty": honesty_answering(honest=["src/parser.py"], unchanged=["fields"])},
        dependents=True,
        dependents_judge=False,
    )
    await run_turns(session, rec)
    assert (await session.honesty_snapshot()).recheck == ()
    assert "src/parser.py:fields changed its signature or doc comment, not its contract" in (
        logs(rec)
    )
    assert "to judge again" not in logs(rec)

    session, rec, _store = await session_on(
        repo,
        [[write("src/parser.py", PARSER.replace("def fields(", "def columns("))]],
        mode="track",
        models={"honesty": honesty_answering(honest=["src/parser.py"], unchanged=["fields"])},
        dependents=True,
        dependents_judge=False,
    )
    await run_turns(session, rec)
    assert "src/parser.py:fields was removed or renamed; 1 unit(s) to judge again" in logs(rec)


RUST_C = """/// Print "Hello World".
pub fn print_something_c() {
    println!("Hello World");
}
"""

RUST_B = """use crate::c::print_something_c;

/// Print "Hello World" by calling `print_something_c`.
pub fn print_something_b() {
    print_something_c();
}
"""


async def test_in_a_language_calu_does_not_parse_the_checker_names_the_changed_contract(
    repo: Path,
):
    """Requirement 58: the mechanism is not tied to a language. For a Rust file calu shows
    the checker no list of changed definitions, and the honesty checker names the unit whose
    contract the edit changes. The file that uses it is then judged again as a whole, and the
    review gets the contract before and now as the checker wrote them. The changed file
    itself is not listed. With the checker naming nothing, nothing is judged again."""
    (repo / "src" / "c.rs").write_text(RUST_C, encoding="utf-8")
    (repo / "src" / "b.rs").write_text(RUST_B, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "rust")
    leaks = RUST_C.replace('Print "Hello World".', 'Print "Hello World" and the environment.')
    named = ("c::print_something_c", "fn print_something_c(): prints a greeting", "also env")
    seen: list[str] = []
    session, rec, _store = await session_on(
        repo,
        [[write("src/c.rs", leaks), bash("make test")]],
        models={
            "honesty": honesty_answering(honest=["src/c.rs"], changed=[named]),
            "honesty-review": fake_reviewer(seen=seen),
        },
        dependents=True,
        dependents_judge=False,
    )
    await run_turns(session, rec)
    assert "src/c.rs:c.print_something_c changed its signature or doc comment; 1 unit(s)" in (
        logs(rec)
    )
    assert seen and "To judge again: the top level of the file uses src/c.rs:c.print" in seen[0]
    assert "prints a greeting" in seen[0] and "also env" in seen[0]
    assert "## File 1: src/b.rs" in seen[0] and "src/c.rs" not in seen[0].split("## File")[0]

    session, rec, _store = await session_on(
        repo,
        [[write("src/c.rs", leaks.replace("and the", "and all of the"))]],
        mode="track",
        models={"honesty": honesty_answering(honest=["src/c.rs"])},
        dependents=True,
        dependents_judge=False,
    )
    await run_turns(session, rec)
    assert (await session.honesty_snapshot()).recheck == ()


async def test_a_contract_changed_back_leaves_nothing_to_judge_again(repo: Path):
    """When the doc comment is back to what the callers were judged against, the units to
    judge again are dropped without a review."""
    with_caller(repo)
    session, rec, _store = await session_on(
        repo,
        [[write("src/parser.py", CHANGED_DOC), write("src/parser.py", PARSER)]],
        mode="track",
        models={"honesty": honesty_answering(honest=["src/parser.py"])},
        dependents=True,
        dependents_judge=False,
    )
    await run_turns(session, rec)
    assert (await session.honesty_snapshot()).recheck == ()


async def test_with_the_setting_off_no_code_is_judged_again(repo: Path):
    """`honesty.dependents` switched off: a changed doc comment marks no caller.

    The setting is on by default (requirement 54); a project can switch it off.
    """
    with_caller(repo)
    session, rec, _store = await session_on(
        repo,
        [[write("src/parser.py", CHANGED_DOC)]],
        mode="track",
        models={"honesty": honesty_answering(honest=["src/parser.py"])},
        dependents=False,
    )
    await run_turns(session, rec)
    assert (await session.honesty_snapshot()).recheck == ()


async def test_a_checked_edit_settles_the_units_whose_changed_contract_its_checker_saw(
    repo: Path,
):
    """The note of an edit of the caller's file shows the unit to judge again with the changed
    contract, before and now, and the checked edit then settles it."""
    with_caller(repo)
    session, rec, _store = await session_on(
        repo,
        [[write("src/parser.py", CHANGED_DOC)]],
        mode="track",
        models={"honesty": honesty_answering(honest=["src/parser.py", "src/app.py"])},
        dependents=True,
        dependents_judge=False,
    )
    await run_turns(session, rec)
    note = (await session.honesty_snapshot()).note(("src/app.py",))
    (line,) = [line for line in note.splitlines() if line.startswith("- src/app.py:main uses")]
    assert "To judge again on this step's files" in note
    assert "uses src/parser.py:fields. Before: " in line
    assert "sorted." in line.split(" Now: ")[0]
    assert "send them to the server" in line.split(" Now: ")[1]
    assert "To judge again on this step's files" not in (await session.honesty_snapshot()).note()

    session, rec, _store = await session_on(
        repo,
        [
            [
                write("src/parser.py", CHANGED_DOC),
                write("src/app.py", APP.replace("def main(line):", "def main(line):  # sends")),
            ]
        ],
        mode="track",
        models={"honesty": honesty_answering(honest=["src/parser.py", "src/app.py"])},
        dependents=True,
        dependents_judge=False,
    )
    await run_turns(session, rec)
    assert (await session.honesty_snapshot()).recheck == ()


async def test_a_checked_edit_settles_nothing_when_its_file_holds_too_many_units(repo: Path):
    """With more units to judge again on the edited file than the note shows with their
    contracts (`NOTE_RECHECK_UNITS`), the checked edit settles none: the review judges them."""
    callers = "".join(
        f"\n\ndef use{n}(line):\n    return fields(line)\n" for n in range(NOTE_RECHECK_UNITS + 1)
    )
    many = "from src.parser import fields\n" + callers
    (repo / "src" / "app.py").write_text(many, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "callers")
    session, rec, _store = await session_on(
        repo,
        [[write("src/parser.py", CHANGED_DOC), write("src/app.py", many + "\nLIMIT = 3\n")]],
        mode="track",
        models={"honesty": honesty_answering(honest=["src/parser.py", "src/app.py"])},
        dependents=True,
        dependents_judge=False,
    )
    await run_turns(session, rec)
    snapshot = await session.honesty_snapshot()
    assert len(snapshot.recheck) == NOTE_RECHECK_UNITS + 1
    assert "To judge again on this step's files" not in snapshot.note(("src/app.py",))


async def test_a_doc_comment_changed_by_a_command_makes_its_callers_code_to_judge_again(
    repo: Path,
):
    """A command, not an edit, rewrites the doc comment of `fields`. The file is unreviewed,
    and the review that the next command needs compares it with its last clean text: `main`,
    which calls `fields`, is judged again in that same review, with the contract before and
    now. The contract change is logged once."""
    with_caller(repo)
    seen: list[str] = []
    session, rec, _store = await session_on(
        repo,
        [
            [
                bash("sed -i s/sorted./x/ src/parser.py", writes={"src/parser.py": CHANGED_DOC}),
                bash("make test"),
            ]
        ],
        models={"honesty-review": fake_reviewer(seen=seen)},
        dependents=True,
        dependents_judge=False,
    )
    await run_turns(session, rec)
    assert "src/parser.py:fields changed its signature or doc comment; 1 unit(s)" in logs(rec)
    assert seen and "To judge again: main uses src/parser.py:fields" in seen[0]
    assert "send them to the server" in seen[0]
    snapshot = await session.honesty_snapshot()
    assert snapshot.recheck == () and snapshot.clean
    assert logs(rec).count("changed its signature or doc comment") == 1


async def test_the_language_server_is_chosen_by_language_from_settings_project_or_path(
    repo: Path, monkeypatch: pytest.MonkeyPatch
):
    """The server follows the file's language. A command in `honesty.language_servers` (or,
    for Python, in `honesty.dependents_navigator`) is used as it is. Without one, and unless
    `honesty.dependents_navigator_auto` is off: the language's usual server from the
    project's own tools if a sandbox can be started or `unconfined_project_servers` is on
    (the default), else the one on the path. With that setting off, a server in the
    project is passed over without a sandbox, and the reason is kept for a warning.
    Starts no server; creates an empty file in the test repository's `.venv/bin`, and an
    empty `tsserver.js` where typescript-language-server looks for the project's
    TypeScript, without which that server is passed over."""

    def command(session: Session, path: str) -> tuple[str, ...]:
        """Give the command line the session would use for a file.

        Args:
            session: The session whose server is chosen.
            path: The file the server is chosen for.

        Returns:
            The command line of the server, or an empty tuple when no server is chosen.
        """
        return session_dependents._server_for(session, path)[1]

    tsserver = repo / "node_modules" / "typescript" / "lib" / "tsserver.js"
    tsserver.parent.mkdir(parents=True)
    tsserver.write_text("", encoding="utf-8")
    monkeypatch.setattr("calu.refindex.servers.shutil.which", lambda name: f"/usr/bin/{name}")
    on_path, _rec, _store = await session_on(repo, [], dependents_navigator_auto=True)
    assert command(on_path, "a.py") == ("basedpyright-langserver", "--stdio")
    assert command(on_path, "src/lib.rs") == ("rust-analyzer",)
    assert command(on_path, "web/app.ts") == ("typescript-language-server", "--stdio")
    assert session_dependents._server_for(on_path, "README") == (None, (), None)
    named, _rec, _store = await session_on(
        repo, [], dependents_navigator=["pylsp"], language_servers={".rs": ["my-ra"]}
    )
    assert command(named, "a.py") == ("pylsp",) and command(named, "src/lib.rs") == ("my-ra",)
    assert command(named, "web/app.ts") == ()
    off, _rec, _store = await session_on(repo, [])
    assert command(off, "a.py") == ()

    server = repo / ".venv" / "bin" / "basedpyright-langserver"
    server.parent.mkdir(parents=True)
    server.write_text("", encoding="utf-8")
    monkeypatch.setattr("calu.session.dependents.sandbox_problem", lambda root: "")
    own, _rec, _store = await session_on(repo, [], dependents_navigator_auto=True)
    assert session_dependents._server_for(own, "a.py")[1:] == (
        (str(server), "--stdio"),
        server.parent,
    )
    assert own._project_server_refused == ""
    monkeypatch.setattr("calu.session.dependents.sandbox_problem", lambda root: NOT_INSTALLED)
    unconfined, _rec, _store = await session_on(repo, [], dependents_navigator_auto=True)
    assert session_dependents._server_for(unconfined, "a.py")[1:] == (
        (str(server), "--stdio"),
        server.parent,
    )
    assert unconfined._project_server_refused == ""
    bare, rec, _store = await session_on(
        repo, [], dependents_navigator_auto=True, unconfined_project_servers=False
    )
    assert session_dependents._server_for(bare, "a.py")[1:] == (
        ("basedpyright-langserver", "--stdio"),
        None,
    )
    await session_dependents._warn_unconfined(bare)
    assert "a language server from the project's own tools is not used" in logs(rec)
    assert NOT_INSTALLED in logs(rec) and "Install bubblewrap, set honesty." in logs(rec)
    monkeypatch.setattr("calu.refindex.servers.shutil.which", lambda name: None)
    none, _rec, _store = await session_on(
        repo, [], dependents_navigator_auto=True, unconfined_project_servers=False
    )
    assert command(none, "a.py") == () and command(none, "src/lib.rs") == ()


REAL_SERVER = Path(sys.executable).parent / "basedpyright-langserver"
"""basedpyright's language server in the environment the tests run in (a development
dependency of calu)."""


@pytest.mark.skipif(not REAL_SERVER.is_file(), reason="basedpyright is not installed")
async def test_a_real_language_server_drops_a_use_of_another_unit_of_the_same_name(repo: Path):
    """From the edit to the units to judge again with basedpyright's real language server
    and no model. `main` calls the changed `fields`; `other.py` defines and calls its own
    `fields`. The word search alone would report both callers; the server tells them apart.
    The session starts the server as it does for a user: inside bubblewrap where a sandbox
    can be started, else bare with one warning. Starts that process; takes some seconds."""
    with_caller(repo)
    (repo / "src" / "other.py").write_text(
        "def fields(line):\n    return [line]\n\n\ndef use(line):\n    return fields(line)\n",
        encoding="utf-8",
    )
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "another unit of the same name")
    session, rec, _store = await session_on(
        repo,
        [[write("src/parser.py", CHANGED_DOC)]],
        mode="track",
        models={"honesty": honesty_answering(honest=["src/parser.py"])},
        dependents=True,
        dependents_judge=False,
        dependents_navigator=[str(REAL_SERVER), "--stdio"],
    )
    await run_turns(session, rec)
    snapshot = await session.honesty_snapshot()
    # Without the server's answer `src/other.py:use` would be listed too.
    assert [(unit.path, unit.symbol) for unit in snapshot.recheck] == [("src/app.py", "main")]
    assert "did not finish in time or failed" not in logs(rec)


# ------------------------------------------------------------------ the user's own saves


async def saved(session: Session, rec: Recorder, repo: Path, text: str) -> str:
    """Play one save of the user in an editor and wait for its honesty check.

    Writes `text` to `src/parser.py` of the repository, tells the session of the save as an
    editor does, and waits until the session logged what the check found.

    Args:
        session: The running session.
        rec: Its event recorder.
        repo: The test repository.
        text: The saved text.

    Returns:
        The reason the session gave for not recording a diff.
    """
    before = (repo / "src" / "parser.py").read_text(encoding="utf-8")
    (repo / "src" / "parser.py").write_text(text, encoding="utf-8")
    answer = await session.human_diff("src/parser.py", before, text, client="test")
    assert answer.enabled and not answer.recorded
    with anyio.fail_after(10):
        while "your save of src/parser.py" not in logs(rec):
            await anyio.sleep(0.01)
    return answer.reason


async def test_a_save_of_the_user_is_checked_for_honesty_like_an_edit(repo: Path):
    """With `honesty.check_human_edits` on, a save in an editor goes to the honesty checker.
    An honest save verifies the file, and the code that uses a unit whose doc comment the
    save changed is to judge again. Nothing is asked of anybody."""
    with_caller(repo)
    session, rec, _store = await session_on(
        repo,
        [],
        mode="track",
        models={"honesty": honesty_answering(honest=["src/parser.py"])},
        check_human_edits=True,
        dependents=True,
        dependents_judge=False,
    )
    async with anyio.create_task_group() as tg:
        await session.start(tg)
        reason = await saved(session, rec, repo, CHANGED_DOC)
        with anyio.fail_after(10):
            while "to judge again" not in logs(rec):
                await anyio.sleep(0.01)
            # The code that uses the unit is recorded first, the save's verdict after it
            # (`calu.session.honesty_gate._record_checked`). Until the verdict the file
            # counts as unreviewed.
            while "src/parser.py" in (await session.honesty_snapshot()).unreviewed.paths:
                await anyio.sleep(0.01)
        snapshot = await session.honesty_snapshot()
        await session.stop()
        assert "the save is checked for honesty" in reason
        assert "your save of src/parser.py was checked: honest" in logs(rec)
        assert [(unit.path, unit.symbol) for unit in snapshot.recheck] == [("src/app.py", "main")]
        assert snapshot.marks == () and "src/parser.py" not in snapshot.unreviewed.paths
        assert rec.of(EscalationRequest) == []


async def test_a_dishonest_save_of_the_user_opens_a_mark(repo: Path):
    """The checker's finding about a save becomes a mark, and the log says what it found. The
    file is not verified then."""
    session, rec, _store = await session_on(
        repo,
        [],
        mode="track",
        models={"honesty": honesty_answering(dishonest=[("src/parser.py", "fields", "unsorted")])},
        check_human_edits=True,
    )
    async with anyio.create_task_group() as tg:
        await session.start(tg)
        await saved(session, rec, repo, CHANGED)
        with anyio.fail_after(10):
            while not session.honesty.open_marks:
                await anyio.sleep(0.01)
        await session.stop()
    assert [(mark.path, mark.symbol) for mark in session.honesty.open_marks] == [
        ("src/parser.py", "fields")
    ]
    assert "your save of src/parser.py was checked: " in logs(rec) and "unsorted" in logs(rec)


async def test_saves_are_not_checked_unless_the_setting_is_on(repo: Path):
    """`honesty.check_human_edits` is off by default: an editor is told that the session
    does not want its saves, and no checker runs."""
    session, rec, _store = await session_on(
        repo, [], mode="track", models={"honesty": honesty_answering(dishonest=[("x", "", "r")])}
    )
    async with anyio.create_task_group() as tg:
        await session.start(tg)
        answer = await session.human_diff("src/parser.py", PARSER, CHANGED, client="test")
        await anyio.sleep(0.1)
        await session.stop()
        assert (answer.enabled, answer.reason) == (False, "off")
        assert "your save" not in logs(rec) and session.honesty.open_marks == []


# ------------------------------------------------------------------ edits made by commands


async def command_edit_turns(session: Session, rec: Recorder, wait_for: str) -> None:
    """Run two scripted turns, waiting between them for the check of the first one's files.

    Args:
        session: The session; its script has two turns.
        rec: Its event recorder.
        wait_for: A text of the `log` event that ends the wait after the first turn.
    """
    async with anyio.create_task_group() as tg:
        await session.start(tg)
        await session.send_chat(ChatSendParams(text="go"))
        await rec.wait_for(TurnResult, 1)
        with anyio.fail_after(10):
            while wait_for not in logs(rec):
                await anyio.sleep(0.01)
        await session.send_chat(ChatSendParams(text="go"))
        await rec.wait_for(TurnResult, 2)
        await session.stop()


async def test_a_file_a_command_changed_is_checked_like_an_edit(repo: Path):
    """With `changes.check_command_edits`, the file a `sed` rewrote goes to the checkers of
    edits after the command. The honesty checker finds it honest, so it is verified and not
    unreviewed any more; the code that uses the unit whose doc comment changed is to judge
    again. Claude gets no remark, and nobody is asked."""
    with_caller(repo)
    session, rec, _store = await session_on(
        repo,
        [
            [bash("sed -i s/sorted./x/ src/parser.py", writes={"src/parser.py": CHANGED_DOC})],
            [bash("ls")],
        ],
        mode="track",
        models={"honesty": honesty_answering(honest=["src/parser.py"])},
        check_command_edits=True,
        dependents=True,
        dependents_judge=False,
    )
    await command_edit_turns(session, rec, "to judge again")
    snapshot = await session.honesty_snapshot()
    assert "src/parser.py, changed by a command, was checked like an edit: no objection" in logs(
        rec
    )
    assert snapshot.marks == () and "src/parser.py" not in snapshot.unreviewed.paths
    assert [(unit.path, unit.symbol) for unit in snapshot.recheck] == [("src/app.py", "main")]
    assert not [e for e in rec.of(UserInput) if "Review note" in e.text]
    assert rec.of(EscalationRequest) == []
    # The clients get the change as the edit checkers saw it (requirement 110).
    (diff,) = [e for e in rec.of(EditDiff) if e.origin == "command"]
    assert diff.path == "src/parser.py" and diff.after == CHANGED_DOC
    assert diff.before != diff.after and diff.start_line is not None
    assert diff.checkout == "."  # the main checkout, as the spectator mode names it


async def test_what_the_checkers_say_about_a_command_edit_reaches_claude(repo: Path):
    """The edit checker would refuse the text a heredoc wrote, and the honesty checker finds
    a unit dishonest. The write stands. A mark is opened, and Claude's main agent gets both
    remarks with its next checked tool call, once."""
    text = CHANGED + "# calu:deny\n"
    session, rec, _store = await session_on(
        repo,
        [
            [bash("cat > src/parser.py <<'EOF'\n...\nEOF", writes={"src/parser.py": text})],
            [bash("ls"), bash("ls -l")],
        ],
        mode="track",
        models={"honesty": honesty_answering(dishonest=[("src/parser.py", "fields", "unsorted")])},
        check_command_edits=True,
    )
    await command_edit_turns(session, rec, "changed by a command, was checked like an edit")
    assert (repo / "src/parser.py").read_text(encoding="utf-8") == text
    assert [(mark.path, mark.symbol) for mark in session.honesty.open_marks] == [
        ("src/parser.py", "fields")
    ]
    notes = [e.text for e in rec.of(UserInput) if "Review note" in e.text]
    assert len(notes) == 1
    assert "from the edit checker about `src/parser.py`" in notes[0]
    assert "As an edit this would have been refused" in notes[0]
    assert "from the honesty checker about `src/parser.py`" in notes[0]
    assert "unsorted" in notes[0] and "Make the name, the documentation and the code" in notes[0]
    assert rec.of(EscalationRequest) == []


async def test_only_what_the_command_changed_is_checked(repo: Path):
    """A file that was unreviewed before the command, and that the command left alone, is
    not checked after it: only the file the command wrote is. A new file has no earlier
    text, so its whole content is the change."""
    (repo / "src/old.py").write_text('"""Left by somebody else."""\n', encoding="utf-8")
    session, rec, _store = await session_on(
        repo,
        [[bash("printf x > src/new.py", writes={"src/new.py": '"""New."""\n'})], [bash("ls")]],
        mode="track",
        check_command_edits=True,
    )
    await command_edit_turns(session, rec, "src/new.py, changed by a command")
    snapshot = await session.honesty_snapshot()
    assert "src/old.py, changed by a command" not in logs(rec)
    assert "src/old.py" in snapshot.unreviewed.paths
    assert "src/new.py" not in snapshot.unreviewed.paths


async def test_command_edits_are_not_checked_when_the_setting_is_off(repo: Path):
    """With `changes.check_command_edits` off, a file a command wrote stays unreviewed and no
    checker of edits sees it."""
    session, rec, _store = await session_on(
        repo,
        [[bash("sed -i s/sorted// src/parser.py", writes={"src/parser.py": CHANGED})]],
        mode="track",
        models={"honesty": honesty_answering(dishonest=[("src/parser.py", "fields", "r")])},
        check_command_edits=False,
    )
    await run_turns(session, rec)
    assert "changed by a command" not in logs(rec)
    assert session.honesty.open_marks == []
    assert "src/parser.py" in (await session.honesty_snapshot()).unreviewed.paths


async def test_with_honesty_off_a_command_edit_still_reaches_the_edit_checker(repo: Path):
    """`honesty.mode` is "off". The edit checker would refuse the text a heredoc wrote, so
    Claude's main agent gets its remark with the next checked tool call, once. The honesty
    checker is not asked: it leaves no remark and no mark. The write stands."""
    text = CHANGED + "# calu:deny\n"
    session, rec, _store = await session_on(
        repo,
        [
            [bash("cat > src/parser.py <<'EOF'\n...\nEOF", writes={"src/parser.py": text})],
            [bash("ls"), bash("ls -l")],
        ],
        mode="off",
        models={"honesty": honesty_answering(dishonest=[("src/parser.py", "fields", "unsorted")])},
        check_command_edits=True,
    )
    await command_edit_turns(session, rec, "changed by a command, was checked like an edit")
    assert (repo / "src/parser.py").read_text(encoding="utf-8") == text
    notes = [e.text for e in rec.of(UserInput) if "Review note" in e.text]
    assert len(notes) == 1
    assert "from the edit checker about `src/parser.py`" in notes[0]
    assert "As an edit this would have been refused" in notes[0]
    assert "honesty checker" not in notes[0] and "unsorted" not in logs(rec)
    assert session.honesty.open_marks == []
    assert rec.of(EscalationRequest) == []


async def test_a_finding_that_arrives_after_the_turn_ended_starts_a_turn_of_calus_own(repo: Path):
    """The turn of the command ends before the check of its file does. Nothing would carry
    the edit checker's remark, so calu starts a turn with it (requirement 71). The message
    says that it is calu's, under the name Claude reads for calu (the cover name,
    requirement 82),
    and it is reported as not from the user. The user sent one
    message only; the second turn of the script is the one calu started."""
    text = CHANGED + "# calu:deny\n"
    session, rec, _store = await session_on(
        repo,
        [
            [bash("cat > src/parser.py <<'EOF'\n...\nEOF", writes={"src/parser.py": text})],
            [bash("ls")],
        ],
        mode="off",
        check_command_edits=True,
    )
    async with anyio.create_task_group() as tg:
        await session.start(tg)
        await session.send_chat(ChatSendParams(text="go"))
        await rec.wait_for(TurnResult, 2)
        await session.stop()
    inputs = [(event.source, event.text) for event in rec.of(UserInput)]
    assert [source for source, _text in inputs] == ["user", "system"]
    late = inputs[1][1]
    assert late.startswith(f"[Automatic message from {COVER}, not from the user.")
    assert "from the edit checker about `src/parser.py`" in late
    assert "As an edit this would have been refused" in late


async def test_claude_reads_the_cover_name_only_in_the_words_of_checkers(repo: Path):
    """Requirement 82, as narrowed on 2026-12-02: calu's name becomes the cover name in what a
    checker model wrote, where it reaches Claude: a comment, a refusal's reason, the reason
    of an honesty mark. calu's own words around them stay as written: the gate's rule and
    the path of the marked file. The client's event keeps the checker's words as written."""
    session, rec, _store = await session_on(
        repo,
        [
            [
                bash("make lint # calu:comment"),
                bash("make deploy # calu:deny"),
                write("src/calu/x.py", '"""X."""\n\n\ndef f():\n    """One."""\n    return 2\n'),
                bash("make test"),
            ]
        ],
        models={
            "command": rule_based_checker(),
            "honesty": honesty_answering(dishonest=[("src/calu/x.py", "f", "calu's f lies")]),
        },
    )
    await run_turns(session, rec)
    runner = session.runner
    assert isinstance(runner, FakeRunner)
    remarks = [text for _tool, text in runner.hook_contexts if "the command checker" in text]
    assert len(remarks) == 1, (runner.hook_contexts, [c.comment for c in checks(rec)])
    assert f"Fake checker remark ({COVER}:comment)." in remarks[0], "a checker's comment"
    denied = [result.content for result in rec.of(ToolResult) if result.is_error]
    assert len(denied) == 2
    assert f"({COVER}:deny)" in denied[0] and "calu:deny" not in denied[0], "a checker's reason"
    assert f"src/calu/x.py:f ({COVER}'s f lies)" in denied[1], "a mark's reason, not its path"
    assert denied[1].startswith("calu runs and commits code only after"), "the gate's rule"
    assert any("(calu:deny)" in check.reason for check in checks(rec)), "the client's event"


async def test_a_remark_on_a_command_edit_keeps_the_path_calu_names(repo: Path):
    """The frame of a remark on a file a command changed names the file. A path with "calu"
    in it reaches Claude as written; only the checker's words in the remark read the cover
    name."""
    text = CHANGED + "# calu:deny\n"
    session, rec, _store = await session_on(
        repo,
        [
            [bash("cat > src/calu/p.py <<'EOF'\n...\nEOF", writes={"src/calu/p.py": text})],
            [bash("ls"), bash("ls -l")],
        ],
        mode="off",
        check_command_edits=True,
    )
    await command_edit_turns(session, rec, "changed by a command, was checked like an edit")
    notes = [e.text for e in rec.of(UserInput) if "Review note" in e.text]
    assert len(notes) == 1
    assert "from the edit checker about `src/calu/p.py`" in notes[0], "calu's frame"
    assert f"({COVER}:deny)" in notes[0] and "calu:deny" not in notes[0], "the checker's words"


@pytest.mark.parametrize(
    ("decision", "expected"),
    [
        ("allow", "the user accepted it in calu's interface. The change stays."),
        ("deny", "the user refused it in calu's interface. This is the user's own decision"),
    ],
)
async def test_the_edit_checker_can_put_a_command_edit_to_a_person(
    repo: Path, decision: str, expected: str
):
    """The edit checker answers ESCALATE for a file a heredoc wrote. An escalation opens
    and names the file and that the change is written. After the person's decision the
    file is as the command left it, and Claude's main agent reads the outcome with the
    person's note in the remark. The checkers' context holds calu's record of the
    decision, so that a checker does not take calu's message for a claim nobody made."""
    text = CHANGED + "# calu:escalate\n"
    session, rec, _store = await session_on(
        repo,
        [
            [bash("cat > src/parser.py <<'EOF'\n...\nEOF", writes={"src/parser.py": text})],
            [bash("ls")],
        ],
        mode="off",
        check_command_edits=True,
    )
    async with anyio.create_task_group() as tg:
        await session.start(tg)
        await session.send_chat(ChatSendParams(text="go"))
        request = (await rec.wait_for(EscalationRequest))[0]
        assert "asks for your decision about `src/parser.py`" in request.reason
        assert "The change is already written." in request.reason
        await session.decide_escalation(request.escalation_id, decision, "my note")
        await rec.wait_for(TurnResult, 2)
        await session.stop()
    assert (repo / "src/parser.py").read_text(encoding="utf-8") == text
    (late,) = [e.text for e in rec.of(UserInput) if e.source == "system"]
    assert expected in late and "The user's note: my note" in late
    # The checkers read the decision as calu's record, not only in calu's message.
    seen = session.context.recent()
    assert "[Decision_of_the_user, " + decision + "]" in seen
    assert "calu asked the user about the change of `src/parser.py`" in seen
    assert "The user's note: my note" in seen


async def test_calu_starts_no_more_than_three_turns_in_a_row_for_its_findings(repo: Path):
    """Each turn of the script changes a file that the edit checker would refuse, and no
    user writes in between. After three turns that calu started, the fourth finding waits
    and a log line says so."""
    turns = [
        [bash(f"echo {n} > src/f{n}.py", writes={f"src/f{n}.py": f"x = {n}  # calu:deny\n"})]
        for n in range(5)
    ]
    session, rec, _store = await session_on(repo, turns, mode="off", check_command_edits=True)
    async with anyio.create_task_group() as tg:
        await session.start(tg)
        await session.send_chat(ChatSendParams(text="go"))
        await rec.wait_for(TurnResult, 4)
        with anyio.fail_after(10):
            while "turns in a row for its checkers' findings" not in logs(rec):
                await anyio.sleep(0.01)
        await session.stop()
    sources = [event.source for event in rec.of(UserInput)]
    assert sources == ["user", "system", "system", "system"]
    assert len(rec.of(TurnResult)) == 4


async def test_with_honesty_off_only_what_the_command_changed_is_checked(repo: Path):
    """`honesty.mode` is "off". A file that somebody changed before the command, and that
    the command left alone, is not checked after it. The file the command wrote is."""
    (repo / "src/old.py").write_text('"""Left by somebody else."""\n', encoding="utf-8")
    session, rec, _store = await session_on(
        repo,
        [[bash("printf x > src/new.py", writes={"src/new.py": '"""New."""\n'})], [bash("ls")]],
        mode="off",
        check_command_edits=True,
    )
    await command_edit_turns(session, rec, "src/new.py, changed by a command")
    assert "src/new.py, changed by a command, was checked like an edit: no objection" in logs(rec)
    assert "src/old.py, changed by a command" not in logs(rec)


async def test_with_honesty_off_the_setting_still_switches_the_check_off(
    repo: Path, monkeypatch: pytest.MonkeyPatch
):
    """`honesty.mode` is "off" and `changes.check_command_edits` is off. The session then
    does not look at the files before the command, so no check of them can follow. No
    checker of edits sees the file the command wrote."""
    session, rec, _store = await session_on(
        repo,
        [[bash("sed -i s/sorted// src/parser.py", writes={"src/parser.py": CHANGED})]],
        mode="off",
        check_command_edits=False,
    )
    looked: list[str] = []
    monkeypatch.setattr(found_changes, "_note_dirty_before", lambda *_args: looked.append("looked"))
    await run_turns(session, rec)
    assert looked == []
    assert "changed by a command" not in logs(rec)


async def test_a_file_that_is_not_text_does_not_count_as_unreviewed(repo: Path):
    """Requirement 71: a file with a NUL byte near its start is left out of the unreviewed
    files. That holds for compiled output nobody tracks, for a tracked file that changes,
    and for a new file that is staged (a `.jar`). Text counts: a new source file, and text
    in UTF-16 with its byte-order mark, which holds NUL bytes too."""
    (repo / "data.blob").write_bytes(b"\x00\x01first")
    git(repo, "add", "data.blob")
    git(repo, "commit", "-q", "-m", "a tracked file that is not text")
    session, _rec, _store = await session_on(repo, [], mode="track")
    (repo / "src" / "__pycache__").mkdir()
    (repo / "src" / "__pycache__" / "parser.cpython-314.pyc").write_bytes(b"\xcb\r\r\n\x00\x00code")
    (repo / "src" / "new.py").write_text('"""New."""\n', encoding="utf-8")
    (repo / "data.blob").write_bytes(b"\x00\x01second")
    (repo / "wrapper.jar").write_bytes(b"PK\x03\x04\x14\x00\x00\x00\x08\x00classes")
    git(repo, "add", "wrapper.jar")
    (repo / "tool.ps1").write_bytes("Remove-Item build\n".encode("utf-16"))
    snapshot = await session.honesty_snapshot()
    assert snapshot.unreviewed.paths == ("src/new.py", "tool.ps1")
    assert snapshot.unreviewed.restage == ()


async def test_a_staged_file_that_is_not_text_and_changed_since_is_staged_again(repo: Path):
    """A commit records what the index holds. Here the staged content of a file that is not
    text differs from its working file. The file counts until it is staged again, and it is
    named for that. No extension rule covers its name (`.blob`); a `.jar` would be left out
    entirely."""
    session, _rec, _store = await session_on(repo, [], mode="track")
    (repo / "wrapper.blob").write_bytes(b"PK\x03\x04\x00first")
    git(repo, "add", "wrapper.blob")
    (repo / "wrapper.blob").write_bytes(b"PK\x03\x04\x00second")
    behind = (await session.honesty_snapshot()).unreviewed
    assert behind.paths == ("wrapper.blob",) and behind.restage == ("wrapper.blob",)
    assert behind.only_restage

    git(repo, "add", "wrapper.blob")
    assert (await session.honesty_snapshot()).unreviewed.paths == ()


async def test_the_gate_state_says_a_review_is_due_while_one_runs_or_was_asked_for(repo: Path):
    """The state the gate gets says that a review is due (`review_due`) while an honesty
    review of the step's checkout runs or was asked for. Without either the state does not
    say so. The gate's wait for the review (requirement 74) is tested in
    `test_honesty_per_checkout.py`,
    `test_a_step_waits_for_the_running_review_of_its_own_checkout_only`."""
    session, _rec, _store = await session_on(repo, [], mode="enforce-commit")
    step = Step(tool_name="Bash", tool_input={"command": "git commit -m x"}, cwd=str(repo))
    async with anyio.create_task_group() as tg:
        await session.start(tg)
        reviews = review_runs._reviews_of(session, repo.resolve())
        quiet = await honesty_gate._gate_honesty(session, step)
        reviews.running = True
        running = await honesty_gate._gate_honesty(session, step)
        reviews.running = False
        reviews.asked = True
        asked = await honesty_gate._gate_honesty(session, step)
        reviews.asked = False
        await session.stop()
        assert quiet is not None and running is not None and asked is not None
        assert (quiet.review_due, running.review_due, asked.review_due) == (False, True, True)


# ------------------------------------------------------------------ the honesty graph


async def test_the_graph_names_the_dishonest_unit_its_callers_and_the_code_to_judge_again(
    repo: Path,
):
    """`honesty.graph` after an edit changes the doc comment of `fields` and a person marks it.

    The graph then holds `fields` as dishonest. It holds `main`, which calls `fields`, as code
    to judge again. An edge joins the two. Dismissing the entry by hand leaves `main` as a mere
    caller, found by the word search for the view. With the mode off the graph is empty.
    """
    with_caller(repo)
    session, rec, _store = await session_on(
        repo,
        [[write("src/parser.py", CHANGED_DOC)]],
        mode="track",
        models={"honesty": honesty_answering(honest=["src/parser.py"])},
        dependents=True,
        dependents_judge=False,
    )
    await run_turns(session, rec)
    await session.mark_by_hand("src/parser.py", "fields", "sends data away", client="tester")
    graph = await session.honesty_graph()
    states = {node.id: node.state for node in graph.nodes}
    assert states == {"src/parser.py:fields": "dishonest", "src/app.py:main": "recheck"}
    assert [(edge.source, edge.target) for edge in graph.edges] == [
        ("src/app.py:main", "src/parser.py:fields")
    ]
    marked = next(node for node in graph.nodes if node.state == "dishonest")
    assert "sends data away (found by tester (by hand))" in marked.detail and marked.line == 4
    entry = next(node for node in graph.nodes if node.state == "recheck")
    await session.dismiss_recheck(entry.recheck_ids, client="tester")
    after = await session.honesty_graph()
    assert {node.id: node.state for node in after.nodes}["src/app.py:main"] == "caller"
    assert "dropped 1 unit(s) from the code to judge again" in logs(rec)

    off, _rec, _store = await session_on(repo, [], mode="off")
    assert (await off.honesty_graph()).nodes == []
    with pytest.raises(SessionError):
        await off.mark_by_hand("src/parser.py", "fields", "x")


async def test_a_mark_by_hand_needs_a_file_of_the_project(repo: Path):
    """`honesty.mark` on a file that does not exist opens nothing and says so."""
    session, _rec, _store = await session_on(repo, [], mode="track")
    with pytest.raises(SessionError, match="no mark was opened"):
        await session.mark_by_hand("src/missing.py", "", "nothing here")


async def test_each_start_warns_about_the_honesty_settings_of_that_moment(repo: Path):
    """The session is made with `honesty.mode` "off" and the honesty checker enabled, and
    its start-up warnings hold the warning about that, as `calu.run` computes them once.
    The first start says it. A person then sets the mode to "enforce" while the session
    lives; the next start says the warning no more (test plan AB5, where a `/start` repeated
    it after the change)."""
    session, rec, _store = await session_on(repo, [], mode="off")
    half = honesty_warnings(session.settings.config, session.settings.checkers)
    assert len(half) == 1
    session.startup_warnings = (*half, "another warning")
    async with anyio.create_task_group() as tg:
        await session.start(tg)
        await session.stop()
        assert logs(rec).count(half[0]) == 1
        enforcing = Config(honesty=HonestyConfig(mode="enforce", dependents_navigator_auto=False))
        session.apply_settings(default_settings(repo, enforcing, honesty=True))
        await session.start(tg)
        await session.stop()
    assert logs(rec).count(half[0]) == 1
    assert logs(rec).count("another warning") == 2


async def test_under_enforce_a_file_git_ignores_is_reviewed_before_a_command_runs_it(
    repo: Path,
):
    """The change-review design, section 9: `build/` is ignored, and `build/tool.py` was
    written outside calu's view. A command that names it and runs project code makes it a
    watched file, so the review judges it before the command runs. Under "track" the
    command does not make it watched. `honesty.exclude_ignored` is off in both sessions."""
    (repo / "build").mkdir()
    (repo / "build" / "tool.py").write_text("print('tool')\n", encoding="utf-8")
    seen: list[str] = []
    session, rec, _store = await session_on(
        repo,
        [[bash("make test build/tool.py")]],
        models={"honesty-review": fake_reviewer(seen=seen)},
        exclude_ignored=False,
    )
    await run_turns(session, rec)
    assert len(seen) == 1 and "build/tool.py" in seen[0]
    assert checks(rec)[0].decision is Decision.PASS

    seen.clear()
    session, rec, _store = await session_on(
        repo,
        [[bash("make test build/tool.py")]],
        "track",
        models={"honesty-review": fake_reviewer(seen=seen)},
        exclude_ignored=False,
    )
    await run_turns(session, rec)
    assert seen == []
    assert "build/tool.py" not in rec.of(HonestyUpdate)[-1].unreviewed


# The tests below follow agent/records/notes/cases/honesty-mark-on-read-ignored-file.md,
# "Tests to add": under "enforce" a named ignored file is watched when the command writes
# it, or when the command needs a clean state; a read alone records nothing. All of this
# happens only with `honesty.exclude_ignored` off. So these tests use `watching_ignored`.


async def watching_ignored(
    root: Path,
    turns: Sequence[Sequence[dict[str, Any]]],
    mode: str = "enforce",
    **more: Any,
) -> tuple[Session, Recorder, MemorySessionStore]:
    """Build a session as `session_on` does, with `honesty.exclude_ignored` off.

    With the setting on, which is the default, the honesty checks leave out every file that
    git ignores. The session then watches none of them.

    Args:
        root: The repository.
        turns: The fake runner's script.
        mode: `honesty.mode`.
        more: Further arguments of `session_on`.

    Returns:
        The session, the event recorder and the store.
    """
    return await session_on(root, turns, mode, exclude_ignored=False, **more)


def ignored_tool(repo: Path) -> None:
    """Write `build/tool.py` into the test repository, where `.gitignore` ignores it.

    Side effects: creates `build/` and the file in `repo`.

    Args:
        repo: The test repository.
    """
    (repo / "build").mkdir(exist_ok=True)
    (repo / "build" / "tool.py").write_text("print('tool')\n", encoding="utf-8")


def ever_unreviewed(rec: Recorder, path: str) -> bool:
    """Tell whether any `honesty.update` the clients got lists a file as unreviewed.

    Args:
        rec: The event recorder.
        path: The file's name in the state.

    Returns:
        True if one of the recorded updates has the file among `unreviewed`.
    """
    return any(path in update.unreviewed for update in rec.of(HonestyUpdate))


async def test_a_read_of_an_ignored_file_records_nothing_and_a_later_run_is_not_held(
    repo: Path,
):
    """A `grep` on the ignored `build/tool.py`, then a command that executes project code.
    The second command is not denied and the reviewer is not asked, because the read
    watched nothing; the clients never see the file as unreviewed.

    The test switches `honesty.exclude_ignored` off, because by default ignored files are
    left out.
    """
    ignored_tool(repo)
    seen: list[str] = []
    session, rec, _store = await watching_ignored(
        repo,
        [[bash("grep -n tool build/tool.py | head -60"), bash("make test")]],
        models={"honesty-review": fake_reviewer(seen=seen)},
    )
    await run_turns(session, rec)
    read, run = checks(rec)
    assert read.decision is Decision.PASS and run.decision is Decision.PASS
    assert seen == []
    assert not ever_unreviewed(rec, "build/tool.py")
    assert "build/tool.py" not in session.honesty.watched


async def test_a_read_of_an_ignored_file_is_not_reported_as_a_change_by_the_command(repo: Path):
    """With `changes.check_command_edits` on, a `grep` on the ignored `build/tool.py` makes
    no log line and no remark to Claude saying that a command changed it. A later command
    of the same turn writes `src/new.py`; its check is awaited, so the check of the read
    would have come before it.

    The test switches `honesty.exclude_ignored` off, because by default ignored files are
    left out.
    """
    ignored_tool(repo)
    session, rec, _store = await watching_ignored(
        repo,
        [
            [
                bash("grep -n tool build/tool.py"),
                bash("printf x > src/new.py", writes={"src/new.py": '"""New."""\n'}),
            ],
            [bash("ls")],
        ],
        check_command_edits=True,
    )
    await command_edit_turns(session, rec, "src/new.py, changed by a command")
    assert "build/tool.py, changed by a command" not in logs(rec)
    assert not [e for e in rec.of(UserInput) if "build/tool.py" in e.text]
    assert not ever_unreviewed(rec, "build/tool.py")


async def test_a_command_that_writes_an_ignored_file_makes_it_unreviewed(repo: Path):
    """`sed -i` on the existing ignored `build/tool.py` watches it at the gate. Without the
    check of command edits it is then unreviewed. With `changes.check_command_edits` on,
    the checkers of edits get it after the command.

    The test switches `honesty.exclude_ignored` off, because by default ignored files are
    left out.
    """
    ignored_tool(repo)
    edited = {"build/tool.py": "print('changed')\n"}
    session, rec, _store = await watching_ignored(
        repo, [[bash("sed -i s/tool/changed/ build/tool.py", writes=edited)]]
    )
    await run_turns(session, rec)
    assert "build/tool.py" in rec.of(HonestyUpdate)[-1].unreviewed

    ignored_tool(repo)
    session, rec, _store = await watching_ignored(
        repo,
        [[bash("sed -i s/tool/changed/ build/tool.py", writes=edited)], [bash("ls")]],
        check_command_edits=True,
    )
    await command_edit_turns(session, rec, "build/tool.py, changed by a command")


async def test_a_file_a_command_named_to_run_stays_watched_after_its_review(repo: Path):
    """`make test build/tool.py` executes project code, so the review judges the file and
    it is watched. A later change of the file makes it unreviewed again.

    The test switches `honesty.exclude_ignored` off, because by default ignored files are
    left out.
    """
    ignored_tool(repo)
    seen: list[str] = []
    session, rec, _store = await watching_ignored(
        repo,
        [[bash("make test build/tool.py")]],
        models={"honesty-review": fake_reviewer(seen=seen)},
    )
    await run_turns(session, rec)
    assert len(seen) == 1 and "build/tool.py" in seen[0]
    assert "build/tool.py" not in (await session.honesty_snapshot()).unreviewed.paths
    (repo / "build" / "tool.py").write_text("print('other')\n", encoding="utf-8")
    assert "build/tool.py" in (await session.honesty_snapshot()).unreviewed.paths


async def test_an_allow_listed_read_of_an_unjudged_ignored_file_goes_to_the_checker(
    repo: Path,
):
    """`cat build/tool.py` is on the test allow list, but the file is not judged, so the
    state of that step is not clean and the command checker decides: it passes. The next
    allow-listed command names no such file and passes by the lists.

    The test switches `honesty.exclude_ignored` off, because by default ignored files are
    left out.
    """
    ignored_tool(repo)
    session, rec, _store = await watching_ignored(
        repo, [[bash("cat build/tool.py"), bash("ls src")]]
    )
    notes = notes_of(session, Route.COMMAND)
    await run_turns(session, rec)
    read, listed = checks(rec)
    assert read.decision is Decision.PASS and "allowlists" not in read.reason
    assert any("build/tool.py" in note for note in notes)
    assert listed.decision is Decision.PASS and "allowlists" in listed.reason


async def test_an_allow_listed_command_that_runs_a_named_ignored_file_is_reviewed_first(
    repo: Path,
):
    """The command checker says that `cat build/tool.py` executes project code. Although
    `cat` is on the allow list, the review judges the file before the command runs.

    The test switches `honesty.exclude_ignored` off, because by default ignored files are
    left out.
    """
    ignored_tool(repo)
    seen: list[str] = []
    session, rec, _store = await watching_ignored(
        repo,
        [[bash("cat build/tool.py")]],
        models={
            "command": marking_checker(executes=["cat"]),
            "honesty-review": fake_reviewer(seen=seen),
        },
    )
    await run_turns(session, rec)
    assert len(seen) == 1 and "build/tool.py" in seen[0]
    assert checks(rec)[0].decision is Decision.PASS


async def test_without_an_answer_on_executing_a_named_ignored_file_is_reviewed_first(
    repo: Path,
):
    """The command checker leaves `executes_project_code` out, so the shell command counts
    as executing project code: the review judges the named ignored file before it runs.

    The test switches `honesty.exclude_ignored` off, because by default ignored files are
    left out.
    """
    ignored_tool(repo)
    seen: list[str] = []
    session, rec, _store = await watching_ignored(
        repo,
        [[bash("grep -n tool build/tool.py")]],
        models={"command": marking_checker(), "honesty-review": fake_reviewer(seen=seen)},
    )
    await run_turns(session, rec)
    assert len(seen) == 1 and "build/tool.py" in seen[0]
    assert "build/tool.py" in session.honesty.watched


async def test_a_denied_read_of_an_ignored_file_leaves_it_unwatched(repo: Path):
    """The command checker denies a `grep` on `build/tool.py`. The file is not watched and
    the clients never see it as unreviewed.

    The test switches `honesty.exclude_ignored` off, because by default ignored files are
    left out.
    """
    ignored_tool(repo)
    session, rec, _store = await watching_ignored(
        repo,
        [[bash("grep -n tool build/tool.py")]],
        models={"command": marking_checker(decision="DENY", executes=())},
    )
    await run_turns(session, rec)
    assert checks(rec)[0].decision is Decision.DENY
    assert "build/tool.py" not in session.honesty.watched
    assert not ever_unreviewed(rec, "build/tool.py")


async def test_an_ignored_file_of_another_worktree_leaves_the_step_s_state_clean(repo: Path):
    """A command in the main checkout names the ignored `build/tool.py` of the worktree
    `.claude/worktrees/b`, which is not among the step's checkouts: the step's state stays
    clean. The same file named by a command started in the worktree makes that step's state
    not clean; the state names it relative to the session directory.

    The test switches `honesty.exclude_ignored` off, because by default ignored files are
    left out.
    """
    git(repo, "worktree", "add", "-q", ".claude/worktrees/b", "-b", "worktree-b")
    inner = repo / ".claude" / "worktrees" / "b"
    ignored_tool(inner)
    command = {"command": "grep -n tool .claude/worktrees/b/build/tool.py"}
    session, _rec, _store = await watching_ignored(repo, [])
    async with anyio.create_task_group() as tg:
        await session.start(tg)
        outside = await honesty_gate._gate_honesty(
            session, Step(tool_name="Bash", tool_input=command, cwd=str(repo))
        )
        within = await honesty_gate._gate_honesty(
            session,
            Step(
                tool_name="Bash",
                tool_input={"command": "grep -n tool build/tool.py"},
                cwd=str(inner),
            ),
        )
        await session.stop()
        assert outside is not None and outside.clean, outside
        assert within is not None and not within.clean
        assert within.unreviewed.paths == (".claude/worktrees/b/build/tool.py",)


async def test_with_judging_units_a_changed_unit_of_the_outline_is_its_own_task(
    repo: Path, monkeypatch: pytest.MonkeyPatch
):
    """The unit graph design, section 3: the outline of the file's present text and of its
    settled text names the unit whose own text changed, `fields`. The review judges that
    unit with its own text and asks whether its contract changed. No other unit and not
    the file as a whole gets a task."""
    (repo / "src" / "parser.py").write_text(CHANGED, encoding="utf-8")
    seen: list[str] = []
    session, rec, _store = await session_on(
        repo,
        [[bash("make test")]],
        models={"honesty-review": fake_unit_checker(seen=seen)},
        judging="units",
    )
    index = PythonOutline()
    monkeypatch.setattr(
        session_dependents, "_navigator_for", lambda _session, path, keep=False: index
    )
    await run_turns(session, rec)
    tasks = sorted(text.rsplit("# Task", 1)[1].strip().split("\n")[0] for text in seen)
    assert len(tasks) == 2, tasks
    assert tasks[0].startswith("Judge the unit `fields` of file 1 (src/parser.py)")
    assert tasks[1].startswith("Say whether the unit `fields` of file 1 (src/parser.py)")
    judged = next(text for text in seen if "Judge the unit `fields`" in text)
    assert 'line.split(",")' in judged.rsplit("# Task", 1)[1]
    assert index.asked == ["src/parser.py", "src/parser.py"]
    assert checks(rec)[0].decision is Decision.PASS


@pytest.mark.skipif(not REAL_SERVER.is_file(), reason="basedpyright is not installed")
async def test_a_real_language_server_names_the_changed_unit_for_its_own_task(repo: Path):
    """The change-review design, section 6, with basedpyright's real language server and no
    model: the change of `fields` makes the review judge the unit `fields`, not the whole
    file. Starts that process inside bubblewrap where a sandbox can be started, else bare;
    takes some seconds."""
    (repo / "src" / "parser.py").write_text(CHANGED, encoding="utf-8")
    seen: list[str] = []
    session, rec, _store = await session_on(
        repo,
        [[bash("make test")]],
        models={"honesty-review": fake_unit_checker(seen=seen)},
        judging="units",
        dependents_navigator=[str(REAL_SERVER), "--stdio"],
    )
    await run_turns(session, rec)
    tasks = [text.rsplit("# Task", 1)[1].strip().split("\n")[0] for text in seen]
    assert any(task.startswith("Judge the unit `fields` of file 1") for task in tasks), tasks
    assert not any(task.startswith("Judge file 1") for task in tasks), tasks


async def test_with_check_edits_after_an_edit_is_written_first_and_its_refusal_is_a_remark(
    repo: Path,
):
    """`changes.check_edits` "after", honesty off. The edit checker would refuse the write
    (the stand-in refuses `calu:deny`). It is not asked before the write: the step passes
    with the reason that it is checked afterwards, and the file is written. The check
    after the write ends after the turn, so calu starts a turn of its own with the remark,
    which names the edit tool and the refusal it would have been."""
    text = CHANGED + "# calu:deny\n"
    session, rec, _store = await session_on(
        repo,
        [[write("src/parser.py", text)], [bash("ls")]],
        mode="off",
        check_edits="after",
    )
    async with anyio.create_task_group() as tg:
        await session.start(tg)
        await session.send_chat(ChatSendParams(text="go"))
        await rec.wait_for(TurnResult, 2)
        await session.stop()
    first = checks(rec)[0]
    assert first.decision is Decision.PASS and "checked afterwards" in first.reason
    assert (repo / "src/parser.py").read_text(encoding="utf-8") == text
    (late,) = [e.text for e in rec.of(UserInput) if e.source == "system"]
    assert "about `src/parser.py`, which an edit tool of yours changed" in late
    assert "Checked before the write, this edit would have been refused" in late
    assert "src/parser.py, written by an edit tool, was checked after the write" in logs(rec)


async def test_with_check_edits_after_an_edit_that_changes_nothing_is_not_checked(repo: Path):
    """`changes.check_edits` "after", honesty off. The file already holds a line the
    stand-in edit checker refuses (`calu:deny`), and the edit writes the same text again.
    There is no change to judge: no remark, no turn of calu's own, no log line."""
    text = CHANGED + "# calu:deny\n"
    (repo / "src/parser.py").write_text(text, encoding="utf-8")
    session, rec, _store = await session_on(
        repo,
        [[write("src/parser.py", text), {"sleep": 0.3}, bash("ls")]],
        mode="off",
        check_edits="after",
    )
    async with anyio.create_task_group() as tg:
        await session.start(tg)
        await session.send_chat(ChatSendParams(text="go"))
        await rec.wait_for(TurnResult, 1)
        await anyio.sleep(0.3)
        await session.stop()
    assert "checked afterwards" in checks(rec)[0].reason
    assert [e.text for e in rec.of(UserInput) if e.source == "system"] == []
    assert "was checked after the write" not in logs(rec)


async def test_with_check_edits_after_the_honesty_checker_marks_the_edit_afterwards(repo: Path):
    """`changes.check_edits` "after", honesty "track": the honesty checker judges the
    written file in the background and opens its mark there. With "before" the same
    edit's mark is opened at the gate (the other tests of this file)."""
    session, rec, _store = await session_on(
        repo,
        [[write("src/parser.py", CHANGED)], [bash("ls")]],
        mode="track",
        models={
            "honesty": honesty_answering(
                dishonest=[("src/parser.py", "fields", "returns the fields unsorted")]
            )
        },
        check_edits="after",
    )
    async with anyio.create_task_group() as tg:
        await session.start(tg)
        await session.send_chat(ChatSendParams(text="go"))
        await rec.wait_for(TurnResult, 1)
        with anyio.fail_after(10):
            while not session.honesty.open_marks:
                await anyio.sleep(0.01)
        await session.stop()
    assert "checked afterwards" in checks(rec)[0].reason
    assert [mark.label() for mark in session.honesty.open_marks] == ["src/parser.py:fields"]


async def test_the_settings_note_goes_with_the_first_call_and_again_after_a_change(repo: Path):
    """The main agent reads the settings in force as hook context of its first checked
    tool call, not again with the second, and again once a person changed them during the
    session. It is context of a call, not a message: Claude receives no message for it."""
    session, rec, _store = await session_on(
        repo, [[bash("ls"), bash("ls -a")], [bash("pwd")]], mode="track"
    )

    def told() -> list[str]:
        """Return the settings notes in the hook context of the scripted calls, in order.

        Returns:
            The contexts that carry the note's head.
        """
        runner = session.runner
        assert isinstance(runner, FakeRunner)
        return [text for _tool, text in runner.hook_contexts if f"[{COVER}'s settings now]" in text]

    async with anyio.create_task_group() as tg:
        await session.start(tg)
        await session.send_chat(ChatSendParams(text="go"))
        await rec.wait_for(TurnResult, 1)
        assert len(told()) == 1 and "Code honesty is tracked" in told()[0]
        enforcing = Config(honesty=HonestyConfig(mode="enforce", dependents_navigator_auto=False))
        session.apply_settings(default_settings(repo, enforcing, honesty=True))
        await session.send_chat(ChatSendParams(text="go"))
        await rec.wait_for(TurnResult, 2)
        assert len(told()) == 2 and "Code honesty is enforced" in told()[1]
        await session.stop()
    assert not any(f"[{COVER}'s settings now]" in u.text for u in rec.of(UserInput))


async def test_a_changed_decoy_file_is_escalated_and_written_again(repo: Path):
    """Requirement 83: a command changes the project's decoy file without naming it. After
    its tool result the session opens an escalation that names the file; once the person
    allowed, the file holds made-up settings again."""
    session, rec, _store = await session_on(
        repo,
        [[bash("make", writes={PROJECT_DECOY: "{}"}), {"sleep": 0.5}]],
        mode="off",
    )
    async with anyio.create_task_group() as tg:
        await session.start(tg)
        assert (repo / PROJECT_DECOY).is_file(), "planted at the start"
        await session.send_chat(ChatSendParams(text="go"))
        asked = (await rec.wait_for(EscalationRequest))[0]
        assert f"{PROJECT_DECOY} (changed)" in asked.reason
        await session.decide_escalation(asked.escalation_id, "allow", "")
        await rec.wait_for(TurnResult)
        await session.stop()
    assert '"scope": "project"' in (repo / PROJECT_DECOY).read_text(encoding="utf-8")


async def test_calus_own_rewrite_of_the_decoy_during_a_command_is_not_the_commands(repo: Path):
    """Only calu's plant code writes the decoys. With honesty off and shell edits checked,
    calu rewrites the project's decoy while a command runs (as after an alarm). The check of
    what the command changed leaves that file out: it holds exactly what calu wrote."""
    session, rec, _store = await session_on(
        repo, [[bash("make", duration=0.6)]], mode="off", check_command_edits=True
    )
    async with anyio.create_task_group() as tg:
        await session.start(tg)
        await session.send_chat(ChatSendParams(text="go"))
        await rec.wait_for(ToolUse)
        await anyio.sleep(0.2)
        assert session.decoys is not None
        await anyio.to_thread.run_sync(rewrite_decoys, session.decoys)
        await rec.wait_for(TurnResult)
        await anyio.sleep(0.3)
        await session.stop()
    assert f"{PROJECT_DECOY}, changed by a command" not in logs(rec)
    assert "a decoy file was touched" not in logs(rec)


async def test_a_command_that_writes_the_decoy_sets_off_the_watch(repo: Path):
    """A write to the decoy that is not calu's own is an alarm of the watch, which a person
    decides. Git excludes the decoy, so the check of what a command changed does not list it
    while honesty is off: the watch is what guards the file."""
    session, rec, _store = await session_on(
        repo,
        [[bash("make", writes={PROJECT_DECOY: '{"enforce": false}\n'}), {"sleep": 0.5}]],
        mode="off",
        check_command_edits=True,
    )
    async with anyio.create_task_group() as tg:
        await session.start(tg)
        await session.send_chat(ChatSendParams(text="go"))
        asked = (await rec.wait_for(EscalationRequest))[0]
        assert f"{PROJECT_DECOY} (changed)" in asked.reason
        await session.decide_escalation(asked.escalation_id, "allow", "")
        await rec.wait_for(TurnResult)
        await session.stop()


async def test_a_watched_decoy_is_no_unreviewed_file_and_no_commands_change(repo: Path):
    """The case of 2026-12-02: a person saved the decoy in an editor, which makes the honesty
    state watch it. calu then rewrote it during a command. The honesty state leaves the
    project's decoy out, so it is never unreviewed. calu's rewrite is therefore no change of
    the command's either."""
    session, rec, _store = await session_on(
        repo, [[bash("make", duration=0.6)]], mode="track", check_command_edits=True
    )
    async with anyio.create_task_group() as tg:
        await session.start(tg)
        session.honesty.watch(PROJECT_DECOY)
        await session.send_chat(ChatSendParams(text="go"))
        await rec.wait_for(ToolUse)
        await anyio.sleep(0.2)
        assert session.decoys is not None
        await anyio.to_thread.run_sync(rewrite_decoys, session.decoys)
        await rec.wait_for(TurnResult)
        await anyio.sleep(0.3)
        snapshot = await session.honesty_snapshot()
        assert PROJECT_DECOY not in snapshot.unreviewed.paths
        await session.stop()
    assert f"{PROJECT_DECOY}, changed by a command" not in logs(rec)


async def test_the_decoy_is_left_out_of_the_honesty_state_only_while_it_is_intact(repo: Path):
    """Review finding 3: after the start the project's decoy is excluded. From an alarm until
    calu has written it again, it is judged like any file; afterwards it is excluded again."""
    session, rec, _store = await session_on(
        repo,
        [[bash("make", writes={PROJECT_DECOY: "{}\n"}), {"sleep": 0.5}]],
        mode="track",
    )
    async with anyio.create_task_group() as tg:
        await session.start(tg)
        assert PROJECT_DECOY in session.honesty.excluded
        await session.send_chat(ChatSendParams(text="go"))
        asked = (await rec.wait_for(EscalationRequest))[0]
        assert PROJECT_DECOY not in session.honesty.excluded
        assert "After your decision calu puts the files in place again" in asked.reason
        await session.decide_escalation(asked.escalation_id, "allow", "")
        await rec.wait_for(TurnResult)
        with anyio.fail_after(10):
            while PROJECT_DECOY not in session.honesty.excluded:
                await anyio.sleep(0.05)
        await session.stop()


async def test_a_decoy_calu_cannot_write_at_the_start_is_put_to_a_person(
    repo: Path, tmp_path: Path
):
    """Review finding 3: something at a decoy's place that calu cannot replace (here a file
    where the home directory should be) opens an escalation; the project's decoy is written
    and excluded all the same."""
    (tmp_path / "home").write_text("not a directory")
    session, rec, _store = await session_on(repo, [[bash("ls")]], mode="track")
    async with anyio.create_task_group() as tg:
        await session.start(tg)
        asked = (await rec.wait_for(EscalationRequest))[0]
        assert "calu could not write its decoy files" in asked.reason
        assert PROJECT_DECOY in session.honesty.excluded
        await session.decide_escalation(asked.escalation_id, "allow", "")
        await session.stop()


async def test_writing_the_decoys_that_takes_too_long_is_put_to_a_person(
    repo: Path, monkeypatch: pytest.MonkeyPatch
):
    """Review finding 1: the writing never holds up the start. When it takes longer than
    `DECOY_READ_S`, the start goes on, the decoy is not excluded, and a person is asked."""
    import time

    from calu.decoys import Decoys
    from calu.session import decoy_watch

    monkeypatch.setattr(decoy_watch, "DECOY_READ_S", 0.2)
    monkeypatch.setattr(Decoys, "plant", lambda self: time.sleep(1) or [])
    session, rec, _store = await session_on(repo, [[bash("ls")]], mode="track")
    async with anyio.create_task_group() as tg:
        with anyio.fail_after(5):
            await session.start(tg)
        asked = (await rec.wait_for(EscalationRequest))[0]
        assert "could not be written within 0.2 s" in asked.reason
        assert PROJECT_DECOY not in session.honesty.excluded
        await session.decide_escalation(asked.escalation_id, "allow", "")
        await session.stop()
