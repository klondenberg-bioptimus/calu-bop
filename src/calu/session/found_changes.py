"""Changes found after a tool call: whose they are, their check, the remarks for Claude.

The functions take the session as their first argument. Before a call the session notes
the contents and git's status of the files (`_note_contents_before`, `_note_dirty_before`,
`_note_edit_before`). After it, the session finds what changed, decides whose change it is
with `calu.write_log` (`_attribute`) and checks it (`_check_found_changes`,
`_check_dirty_edits`, `_check_tool_edit`, `_check_command_edits`). The remarks of these
checks are kept per agent (`_add_remark`) and handed out with a later tool call
(`_take_remarks_for`), or in a turn that calu starts when no turn would carry them
(`_tell_late`).
"""

import hashlib
import os
from collections.abc import Awaitable, Callable, Collection, Sequence
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

import anyio

from calu import dirty_files
from calu.checkers import Step
from calu.checkers.policy import EDIT_TOOLS, SHELL_TOOLS
from calu.checkers.render import inline
from calu.checkouts import Checkout
from calu.decoys import is_project_decoy
from calu.disguise import disguise
from calu.honesty import GitError, expected_edit, read_regular
from calu.logfile import one_line
from calu.protocol.messages import Log
from calu.session import (
    claude_notes,
    decoy_watch,
    events,
    honesty_gate,
    honesty_states,
    human_edits,
    review_runs,
    tool_gate,
)
from calu.session.shared import COMMAND_EDIT_CALLS, MARKER_CLEAN, log
from calu.write_log import ABSENT, Attribution, Cause, attribute
from calu.written_by import (
    BY_EDIT_CALLS,
    BY_EDIT_TOOL,
    BY_WORKTREE,
    FOR_ENDED_SUBAGENT,
    WrittenBy,
    by_unknown,
)

if TYPE_CHECKING:
    from calu.session.core import Session


LATE_NOTE = disguise(
    "[Automatic message from calu, not from the user. calu's checkers finished after your "
    "last turn had ended. This is what they found. Where a note says that the user decided, "
    "the user made that decision in calu's interface, and calu passes it on.]\n\n{notes}\n\n"
    "Do now what these notes ask for, if anything, and tell the user in your answer what "
    "you did."
)
"""The message that starts a turn for notes no tool call would carry (`found_changes._tell_late`).
Its frame is worded with the cover name for calu (`calu.disguise`), because the briefing names its
label so (`calu.briefing.BRIEFING`); the notes inserted into it keep their own wording."""


LATE_NOTE_TURNS = 3
"""How many turns in a row calu starts for its own notes before it waits for the user."""


LATE_NOTE_LIMIT = (
    "calu started {limit} turns in a row for its checkers' findings. Further findings wait "
    "for Claude's next tool call, which needs a message of yours."
)
"""The log line when `LATE_NOTE_TURNS` is reached (`found_changes._tell_late`)."""


OPEN_EDIT_WAIT_S = 120.0
"""How long the check of a file changed while a command ran waits for an edit tool call of
that file that has not ended (`found_changes._edits_ended`). After that the file is checked as it
is."""


COMMAND_EDIT_NOTE = (
    "This change was made by a shell command of Claude, not by an edit tool. calu shows it "
    "as a Write of the file's new text; in your reason, call it the command's change, not a "
    "Write. It is already written to the file. The diff shows what changed since the file's "
    "content was last verified, which can be more than this one command wrote. Judge the "
    "file as it is now. "
    "A refusal does not undo the change: your reason is sent to Claude as a remark. "
    "ESCALATE only when a person has to decide about this change: the session then waits "
    "for that person. If Claude should ask the user something, PASS and say so in your "
    "comment."
)
"""The note the checkers of edits get with a file a command changed
(`found_changes._check_command_edits`), while `honesty.mode` is on."""


COMMAND_EDIT_NOTE_OFF = (
    "This change was made by a shell command of Claude, not by an edit tool. calu shows it "
    "as a Write of the file's new text; in your reason, call it the command's change, not a "
    "Write. It is already written to the file. The diff shows what the command changed. "
    "Judge the change as you judge an edit. A refusal does not undo the change: your reason "
    "is sent to Claude as a remark. ESCALATE only when a person has to decide about this "
    "change: the session then "
    "waits for that person. If Claude should ask the user something, PASS and say so in "
    "your comment."
)
"""The same note while `honesty.mode` is "off". The checkers then compare the file with its
content before the command ran (`found_changes._check_dirty_edits`)."""


DIRTY_RETRY_S = 300.0
"""For how long the session does not ask git for the changed files after git could not be
asked (`found_changes._dirty_look`, `honesty.mode` "off")."""


COMMAND_EDIT_FILES = 8
"""How many files one command changed are checked like edits (`found_changes._check_command_edits`).
The rest stays unreviewed for the honesty review."""


COMMAND_EDIT_BYTES = 200_000
"""A file a command changed is checked like an edit only up to this size."""


COMMAND_EDIT_CHECKED = "{path}, changed by a command, was checked like an edit: no objection"
"""The log line after the check of a file a command changed, when no checker objected."""


COMMAND_EDIT_FOUND = "{path}, changed by a command, was checked like an edit: {found}"
"""The log line after the check of a file a command changed, when a checker said something."""


COMMAND_EDIT_FAILED = "the check of {path}, changed by a command, failed ({error})"
"""The log line when the check of a file a command changed raised."""


COMMAND_EDITS_CUT = (
    "a command changed {count} more file(s) than the {limit} that are checked like edits "
    "(the first: {first}); they stay unreviewed for the honesty review"
)
"""The log line when a command changed more files than `COMMAND_EDIT_FILES`."""


COMMAND_EDITS_CUT_OFF = (
    "a command changed {count} more file(s) than the {limit} that are checked like edits "
    "(the first: {first}); no checker saw them"
)
"""The same log line while `honesty.mode` is "off", when no honesty review follows."""


COMMAND_EDITS_TOO_MANY = (
    "More than {limit} files differ from the last commit. Until fewer do, calu does not "
    "look at what a command changes, and edits made by shell commands reach no checker."
)
"""The log line when `calu.dirty_files.look` gives up while `honesty.mode` is "off". It is
written once, and again only after a look has worked in between
(`Session._dirty_too_many_told`)."""


COMMAND_EDIT_REFUSED = (
    "As an edit this would have been refused: change the file accordingly, or say in your "
    "answer to the user why you leave it."
)
"""The end of `COMMAND_EDIT_REMARK` for a DENY."""


COMMAND_EDIT_ASKED = (
    "As an edit this would have waited for the user's decision, and nobody decided: tell "
    "the user about it in your answer."
)
"""The end of `COMMAND_EDIT_REMARK` for an ESCALATE that ended without a person's decision."""


BY_COMMAND = WrittenBy(
    note=COMMAND_EDIT_NOTE,
    note_off=COMMAND_EDIT_NOTE_OFF,
    yours="a shell command of yours",
    claudes="a shell command of Claude",
    refused=COMMAND_EDIT_REFUSED,
    asked=COMMAND_EDIT_ASKED,
    checked=COMMAND_EDIT_CHECKED,
    found=COMMAND_EDIT_FOUND,
    failed=COMMAND_EDIT_FAILED,
)
"""The phrases for a file a shell command changed (`calu.written_by`)."""


COMMAND_EDIT_COMMAND = (
    " The command was: {command} If that command is the build or the generator that writes "
    "this file, the change is no edit by hand; a command that patches the file is one."
)
"""What `by_command` adds to the checkers' note: the command that changed the file, so that
a checker can tell a generator's run from a patch of a generated file."""


COMMAND_EDIT_COMMAND_CHARS = 600
"""How much of the command `COMMAND_EDIT_COMMAND` shows."""


def by_command(step: Step) -> WrittenBy:
    """Return the phrases for a file that the shell command of a step changed.

    Args:
        step: The shell command's tool call.

    Returns:
        `BY_COMMAND` with the command appended to both notes for the checkers
        (`COMMAND_EDIT_COMMAND`): on one line, in a code span, cut after
        `COMMAND_EDIT_COMMAND_CHARS` characters. `BY_COMMAND` itself if the step has no
        command text.
    """
    command = one_line(str(step.tool_input.get("command", "")), COMMAND_EDIT_COMMAND_CHARS)
    if not command:
        return BY_COMMAND
    shown = COMMAND_EDIT_COMMAND.format(command=f"`{command.replace('`', "'")}`.")
    return replace(BY_COMMAND, note=BY_COMMAND.note + shown, note_off=BY_COMMAND.note_off + shown)


@dataclass(frozen=True)
class FoundChange:
    """One file found changed after a shell command, with whose change it is."""

    path: str
    """The file, relative to the workspace (absolute for a file outside it)."""
    earlier: str
    """Its text before the change, as `human_edits._check_written` takes it."""
    text: str
    """Its text now."""
    file: str
    """Its name in the run's write log (`found_changes._file_id`)."""
    before: str
    """The SHA-256 of its bytes when the command's check began; `ABSENT` if it did not
    exist then."""
    content: str
    """The SHA-256 of its bytes now."""
    found: Attribution
    """Whose change it is (`calu.write_log.attribute`)."""


def _unix_line_ends(text: str) -> str:
    """Replace Windows and old Mac line ends by Unix ones.

    The VSCode extension does the same before it reports a save (`normaliseLineEnds`).

    Args:
        text: Any text.

    Returns:
        The text with no carriage return left.
    """
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _reachable(session: Session, agent: str) -> bool:
    """Say whether a subagent can still be told something with a tool call of its own.

    Args:
        session: The session.
        agent: The subagent's protocol id.

    Returns:
        True if the runner lists it as running and its result was not reviewed or
        handed back (`_ended_agents`). False for an agent the runner does not list,
        such as one a Workflow script started: calu does not learn when it ends.
    """
    info = session.runner.agents.get(agent) if session.runner is not None else None
    return info is not None and info.status == "running" and agent not in session._ended_agents


def _for_main(session: Session, agent: str, remark: str) -> str:
    """Frame a remark for a subagent so that the main agent can read it instead.

    Args:
        session: The session.
        agent: The subagent's protocol id.
        remark: The remark as the subagent would have read it.

    Returns:
        The remark after a line that names the subagent (`FOR_ENDED_SUBAGENT`): by the
        description of its task, or by its id if the runner knows none.
    """
    info = session.runner.agents.get(agent) if session.runner is not None else None
    label = (info.description if info is not None else "") or agent
    return FOR_ENDED_SUBAGENT.format(label=one_line(label, 120), remark=remark)


def _add_remark(session: Session, agent: str | None, remark: str) -> None:
    """Keep a remark for the agent it is for.

    Side effect: adds to `_remarks`. A remark for a subagent that cannot be reached
    (`_reachable`) is kept for the main agent, with the subagent named (`_for_main`).

    Args:
        session: The session.
        agent: The recipient's protocol id; None for the main agent.
        remark: The text.
    """
    if agent is not None and not _reachable(session, agent):
        agent, remark = None, _for_main(session, agent, remark)
    session._remarks.setdefault(agent, []).append(remark)


def _settle_remarks(session: Session, everyone: bool = False) -> None:
    """Give the main agent the remarks of subagents that can no longer be told.

    Side effect: moves those remarks in `_remarks` to the main agent's list, each with
    the subagent named (`_for_main`).

    Args:
        session: The session.
        everyone: True moves the remarks of every subagent, for the start of a run.
    """
    for agent in [one for one in session._remarks if one is not None]:
        if everyone or not _reachable(session, agent):
            moved = [_for_main(session, agent, remark) for remark in session._remarks.pop(agent)]
            session._remarks.setdefault(None, []).extend(moved)


def _take_remarks_for(session: Session, agent: str) -> list[str]:
    """Take the remarks that wait for a subagent, for the context of its tool call.

    Side effect: removes them from `_remarks`.

    Args:
        session: The session.
        agent: The subagent's protocol id.

    Returns:
        The remarks, oldest first; empty if there are none.
    """
    return session._remarks.pop(agent, [])


def _take_command_remarks(session: Session) -> str:
    """Take the remarks that wait for the main agent.

    They are what the checkers said about changes checked after their write
    (`_remark_on_command_edit`) and the marks of a background review
    (`_review_changes`), the main agent's own and those of subagents that have ended.

    Side effects: `_settle_remarks`; empties the main agent's list.

    Args:
        session: The session.

    Returns:
        The remarks, one per paragraph, for the main agent; "" if there are none.
    """
    _settle_remarks(session)
    return "\n\n".join(session._remarks.pop(None, []))


def _file_id(session: Session, path: str | Path) -> str:
    """Name a file for the run's write log (`calu.write_log`).

    Reads the file system (for a worker thread): the directory is resolved, so that an
    edit tool's path and a path from git name the same file. A link as the last
    component is not followed.

    Args:
        session: The session.
        path: Absolute, or relative to the session directory.

    Returns:
        The absolute path as a string.
    """
    absolute = Path(os.path.normpath(session.workspace / path))
    try:
        return str(absolute.parent.resolve() / absolute.name)
    except OSError:
        return str(absolute)


def _saved_content(session: Session, path: str, after: str) -> tuple[str, str] | None:
    """Check that a file holds the text an editor reported as saved (for a worker thread).

    The comparison normalises line ends on both sides (`_unix_line_ends`), as the
    VSCode extension does before it reports a save. A UTF-8 byte order mark is ignored.

    Args:
        session: The session.
        path: The file, relative to the session directory.
        after: The saved text the editor reported.

    Returns:
        (the file's id for the write log (`_file_id`), the SHA-256 of its bytes now) if
        the file's UTF-8 text equals `after`. None if the file is missing, cannot be
        read as a regular file, is not UTF-8 or holds another text.
    """
    file = _file_id(session, path)
    sha256, data = session._content_of(Path(file))
    if sha256 is None or data is None:
        return None
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return None
    if _unix_line_ends(text) != _unix_line_ends(after):
        return None
    return file, sha256


async def _note_call_begins(session: Session, step: Step, reached: Sequence[Checkout]) -> None:
    """Enter a shell command or an edit tool call in the run's write log.

    The log is kept in every honesty mode. For an edit it gets the hash of the file's
    bytes now and the hash of the content the tool input produces from them
    (`calu.honesty.expected_edit`). A file that cannot be read gets no prediction, so
    no later change is explained by this call.

    A subagent that makes a call has not ended: it is taken out of `_ended_agents`.

    Side effects: reads the edited file in a worker thread; adds to `RunState.writes`.
    Never raises: after a failure the call is not in the log, and a change it makes is
    checked like one nobody explains.

    Args:
        session: The session.
        step: The tool call whose check begins.
        reached: For a shell command, its own checkouts and those of the paths it
            writes (`_enter_scope`).
    """
    if step.agent_id is not None:
        session._ended_agents.discard(step.agent_id)
    writes = session._run_state.writes
    raw = step.tool_input.get("file_path") or step.tool_input.get("notebook_path")
    try:
        if not step.tool_use_id:
            return
        if step.tool_name in SHELL_TOOLS:
            roots = [checkout.root for checkout in reached]
            writes.command_begins(step.tool_use_id, step.agent_id, roots)
        elif step.tool_name in EDIT_TOOLS and isinstance(raw, str) and raw:
            target = Path(step.cwd or session.workspace) / raw

            def look() -> tuple[str, str | None, str | None]:
                """Read the file and predict the edit.

                Returns:
                    (the file's name in the log, the hash of its bytes now, the hash
                    of the predicted content or None).
                """
                before, data = session._content_of(target)
                after = (
                    expected_edit(step.tool_name, step.tool_input, data)
                    if before is not None
                    else None
                )
                predicted = hashlib.sha256(after).hexdigest() if after is not None else None
                return _file_id(session, target), before, predicted

            file, before, predicted = await anyio.to_thread.run_sync(look)
            writes.edit_begins(
                step.tool_use_id,
                step.agent_id,
                file,
                before if before is not None else ABSENT,
                predicted,
                whole=step.tool_name == "Write",
            )
    except Exception:
        log.exception("entering a tool call in the write log failed")


async def _note_call_ends(session: Session, tool_use_id: str) -> None:
    """Close a call's record in the run's write log.

    For an edit the file is read again, so the record holds what is on disk after the
    call, also after a call that failed or was denied. Only the first call for one
    tool call does anything.

    Side effects: reads the edited file in a worker thread; changes `RunState.writes`;
    wakes the checks that wait for an open edit (`_edits_ended`). Never raises.

    Args:
        session: The session.
        tool_use_id: Claude's id of the call.
    """
    writes = session._run_state.writes
    writes.command_ends(tool_use_id)
    record = writes.open_edit(tool_use_id)
    if record is None:
        return
    try:
        after, _data = await anyio.to_thread.run_sync(session._content_of, Path(record.file))
    except Exception:
        log.exception("reading an edited file for the write log failed")
        after = None
    writes.edit_ends(tool_use_id, after)
    ended, session._edit_ended = session._edit_ended, anyio.Event()
    ended.set()


async def _edits_ended(session: Session, files: Collection[str]) -> None:
    """Wait until no edit tool call of some files is open, at most `OPEN_EDIT_WAIT_S`.

    Args:
        session: The session.
        files: The files, named as in the write log (`_file_id`).
    """
    with anyio.move_on_after(OPEN_EDIT_WAIT_S):
        while any(session._run_state.writes.edit_open_on(file) for file in files):
            await session._edit_ended.wait()


def _attribute(
    session: Session, step: Step, file: str, before: str, now: str, wait: bool
) -> Attribution:
    """Attribute a change found after a command to its cause (`calu.write_log`).

    For a worker thread: asks the registry for the file's checkout.

    Args:
        session: The session.
        step: The command after which the change was found.
        file: The changed file (`_file_id`).
        before: The hash of its bytes when the command's check began; `ABSENT` if it
            did not exist then.
        now: The hash of its bytes now.
        wait: Whether an open edit call of the file makes the answer `OPEN_EDIT`.

    Returns:
        The attribution; `Cause.UNKNOWN` if it could not be computed.
    """
    try:
        checkout = session.checkouts.of(file)
        return attribute(
            session._run_state.writes,
            file=file,
            root=checkout.root if checkout is not None else None,
            before=before,
            now=now,
            command=step.tool_use_id or "",
            wait_for_edits=wait,
        )
    except Exception:
        log.exception("attributing a change found after a command failed")
        return Attribution(Cause.UNKNOWN)


def _found_change(
    session: Session,
    step: Step,
    path: str,
    earlier: str,
    text: str,
    before: str,
    now: str,
    wait: bool,
) -> FoundChange:
    """Describe one change found after a command, with its attribution.

    For a worker thread (`_file_id`, `_attribute`).

    Args:
        session: The session.
        step: The command after which the change was found.
        path: The file, relative to the workspace.
        earlier: Its text before the change (`_check_written`, `before`).
        text: Its text now.
        before: The hash of its bytes when the command's check began; `ABSENT` if it
            did not exist then.
        now: The hash of its bytes now.
        wait: Whether an open edit call of the file makes the cause `OPEN_EDIT`.

    Returns:
        The change.
    """
    file = _file_id(session, path)
    found = _attribute(session, step, file, before, now, wait)
    return FoundChange(path, earlier, text, file, before, now, found)


async def _check_found_changes(
    session: Session,
    step: Step,
    changes: Sequence[FoundChange],
    again: Callable[[Collection[str]], Awaitable[Sequence[FoundChange]]],
) -> None:
    """Check the changes found after a command, each as its attribution says.

    A file with an open edit call (`Cause.OPEN_EDIT`) is left for last. The method then
    waits until those calls have ended (`_edits_ended`), has the files looked at
    again, and checks what `again` finds: the content then, not the half-finished
    one. A failure of `again` is logged; those files then get no check here.

    Side effects: as `_check_found`. Never raises.

    Args:
        session: The session.
        step: The command.
        changes: The changes.
        again: Looks at files again after their edit calls ended. It gets their paths
            and returns the changes that are still there, attributed without
            `OPEN_EDIT`.
    """
    waiting = [change for change in changes if change.found.cause is Cause.OPEN_EDIT]
    for change in changes:
        if change.found.cause is not Cause.OPEN_EDIT:
            await _check_found(session, step, change)
    if not waiting:
        return
    await _edits_ended(session, [change.file for change in waiting])
    try:
        later = await again({change.path for change in waiting})
    except Exception:
        log.exception("looking again at files with an open edit failed")
        return
    for change in later:
        await _check_found(session, step, change)


async def _check_found(session: Session, step: Step, change: FoundChange) -> None:
    """Check one change found after a command, as its attribution says.

        attribution   checkers of edits   the remark goes to
        CHECKED       none                nobody
        EDITS         only the honesty    the agent of the last edit call
                      checker, and only
                      where it judges
                      Claude's written
                      changes
        USER_SAVE     none                nobody; one `log` event says that the
                                          content is the user's save in the editor
        COMMAND       all                 the command's agent ("a shell command of
                                          yours")
        WORKTREE      all                 the last agent of the file's worktree
        UNKNOWN,      all                 the main agent ("the cause is not known")
        OPEN_EDIT

    With `EDITS` the checkers of edits judged each edit call when it was made. The
    honesty checker still judges the file as a whole where it did so before: with
    `honesty.mode` on, `honesty.judging` "edits" and `changes.check_edits` "before". So
    the honesty state does not depend on the attribution. With `changes.check_edits`
    "after" each edit call has its own check (`_check_tool_edit`).

    With `USER_SAVE` the honesty state still counts the file as unreviewed, like any
    change made outside calu (`user_edit`).

    Side effects: as `_check_written`; for `USER_SAVE` one `log` event; for the
    attributions that go to all checkers of edits, `edit.diff` with `origin` "command"
    before the check (`_emit_found_diff`, requirement 110). Never raises.

    Args:
        session: The session.
        step: The command after which the change was found.
        change: The change with its attribution.
    """
    path, earlier, text, found = change.path, change.earlier, change.text, change.found
    judged = (change.file, change.before, change.content)
    match found.cause:
        case Cause.CHECKED:
            log.info("%s: this change was checked already", path)
        case Cause.EDITS:
            log.info("%s: changed by the edit calls %s", path, ", ".join(found.calls))
            if (
                session.config.honesty.mode != "off"
                and not review_runs._judges_units(session)
                and session.config.changes.check_edits == "before"
            ):
                await human_edits._check_written(
                    session,
                    path,
                    earlier,
                    text,
                    BY_EDIT_CALLS,
                    to=found.agent,
                    only_honesty=True,
                    content=judged,
                )
        case Cause.USER_SAVE:
            await events._emit_safely(
                session,
                Log(
                    level="info",
                    message=(
                        f"{inline(path, 200)}, changed while a command ran, holds what the "
                        "user saved in the editor; it is not checked as the command's change"
                    ),
                ),
            )
        case Cause.COMMAND:
            by = by_command(step) if found.alone else BY_COMMAND
            await tool_gate._emit_found_diff(session, step, path, earlier, text)
            await human_edits._check_written(
                session, path, earlier, text, by, to=found.agent, content=judged
            )
        case Cause.WORKTREE:
            await tool_gate._emit_found_diff(session, step, path, earlier, text)
            await human_edits._check_written(
                session, path, earlier, text, BY_WORKTREE, to=found.agent, content=judged
            )
        case Cause.UNKNOWN | Cause.OPEN_EDIT:
            await tool_gate._emit_found_diff(session, step, path, earlier, text)
            await human_edits._check_written(
                session, path, earlier, text, by_unknown(step.agent_id is None), content=judged
            )


async def _tell_late(session: Session) -> None:
    """Start a turn for what calu has to tell Claude, when no turn would carry it.

    The notes for the main agent (`_honesty_notice`, `_take_command_remarks`, the note
    of an appeal, and the note of a review an agent asked for, unless it only says that
    the state is clean) normally go out with Claude's next checked tool call. A
    background check can end after Claude's turn has ended. Then nothing would carry
    the note until the user writes again, and Claude may have reported success
    meanwhile (requirement 71).

    This method does nothing unless the session is idle and a note waits. Otherwise it
    sends the notes as one message of calu's own (`ClaudeRunner.send_note`), which
    starts a turn. The message says that it is not from the user, and the runner
    reports it with `NOT_FROM_USER`, so no checker takes it for the user's words.

    At most `LATE_NOTE_TURNS` such turns start in a row. A message of the user starts
    the count again. Beyond the limit the notes wait for the next checked tool call, as
    before, and one `log` line says so.

    A remark that waits for a running subagent starts no turn. That subagent gets it
    with its next tool call. The remarks of a subagent that has ended count as the
    main agent's (`_settle_remarks`).

    Side effects: moves the remarks of ended subagents to the main agent
    (`_settle_remarks`). Takes the notes; writes to the runner; marks the session busy;
    may emit a `log` event. Never raises: a failed write is logged, and the notes it
    took are lost.

    Args:
        session: The session.
    """
    runner = session.runner
    if runner is None or session._run_state.run_done.is_set() or session.state != "idle":
        return
    marker = "" if session._marker_note == MARKER_CLEAN else session._marker_note
    # A remark that waits for a running subagent starts no turn.
    _settle_remarks(session)
    if not (marker or session._appeal_note or session._notice_due or session._remarks.get(None)):
        return
    if session._late_turns >= LATE_NOTE_TURNS:
        if session._late_turns == LATE_NOTE_TURNS:
            session._late_turns += 1
            await events._emit_safely(
                session, Log(level="warning", message=LATE_NOTE_LIMIT.format(limit=LATE_NOTE_TURNS))
            )
        return
    if marker:
        session._marker_note = ""
    notes = [
        marker,
        claude_notes._take_appeal_note(session),
        honesty_gate._honesty_notice(session),
        _take_command_remarks(session),
    ]
    text = "\n\n".join(note for note in notes if note)
    if not text:
        return
    session._late_turns += 1
    try:
        await runner.send_note(LATE_NOTE.format(notes=text))
    except Exception:
        log.exception("sending a late note to Claude failed")
        return
    await events._mark_busy(session)


def _unreviewed_now(session: Session, checkouts: Sequence[Checkout]) -> dict[str, str]:
    """Name the unreviewed files of some checkouts with their contents' hashes.

    For a worker thread: asks git and reads the files.

    Args:
        session: The session.
        checkouts: The checkouts of a step.

    Returns:
        File name (`HonestyState.key`: relative to the session directory, or absolute
        for a file outside it) -> SHA-256 of the file's bytes, for each unreviewed
        regular file. A checkout where every file counts as unreviewed (no baseline,
        or git cannot be asked) adds nothing. A file that is unreviewed only because
        the index is behind (`Unreviewed.restage`) is left out.
    """
    found: dict[str, str] = {}
    for checkout in dict.fromkeys(checkouts):
        state = honesty_states._state_of(session, checkout)
        unreviewed = state.unreviewed()
        if unreviewed.everything:
            continue
        for key in unreviewed.paths:
            if key in unreviewed.restage:
                continue
            target = state.workspace / key
            data = read_regular(target) if target.is_file() else None
            if data is not None:
                found[key] = hashlib.sha256(data).hexdigest()
    return found


def _contents_now(session: Session, checkouts: Sequence[Checkout]) -> dict[Path, dict[str, str]]:
    """Hash the files of some checkouts (`HonestyState.contents`; for a worker thread).

    Args:
        session: The session.
        checkouts: The checkouts of a step.

    Returns:
        Checkout root -> file name (`HonestyState.key`) -> SHA-256 of the file's
        bytes. A checkout whose files git cannot list maps to an empty dict.
    """
    found: dict[Path, dict[str, str]] = {}
    for checkout in dict.fromkeys(checkouts):
        try:
            found[checkout.root] = honesty_states._state_of(session, checkout).contents()
        except GitError:
            found[checkout.root] = {}
    return found


async def _note_contents_before(
    session: Session, step: Step, checkouts: Sequence[Checkout]
) -> None:
    """Remember the files of a shell command's checkouts before it runs.

    What is remembered depends on `honesty.mode`:

    - on: the content hash of every file of the command's checkouts (`_contents_now`).
      `_check_command_edits` blames the command only for a file whose bytes differ
      after it. `_apply_honesty` reviews only the checkouts where some file differs.
    - "off": the files that differ from the last commit, from git's status
      (`_note_dirty_before`).

    Does nothing for another tool, a call without an id, or the level without checkers
    (`auto_escalate.unchecked`). With honesty on it also does nothing while both
    `changes.check_command_edits` is off and `honesty.judging` is not "units"
    (`_judges_units`). With honesty "off" it does nothing while
    `changes.check_command_edits` is off.

    Side effects: reads git and files in a worker thread; adds to `_contents_before`
    or `_dirty_before` and drops the oldest entry beyond `COMMAND_EDIT_CALLS`. Never
    raises: after a failure the command's changes are not checked like edits, and its
    background review covers all of its checkouts. With honesty on, the honesty review
    still judges the changes.

    Args:
        session: The session.
        step: The tool call whose check begins.
        checkouts: The checkouts it may write to (`_enter_scope`): its own, and those
            of the paths the shell parser says it writes.
    """
    cfg = session.config.honesty
    edits = session.config.changes.check_command_edits
    if (
        step.tool_name not in SHELL_TOOLS
        or not step.tool_use_id
        or session.config.auto_escalate.unchecked
    ):
        return
    if cfg.mode == "off":
        if edits:
            await _note_dirty_before(session, step.tool_use_id, checkouts)
        return
    if not edits and not review_runs._judges_units(session):
        return
    try:
        # Without `_honesty_lock`: `HonestyState.contents` reads neither the baseline
        # nor the trust, and the states' own lock orders the calls of one state.
        before = await anyio.to_thread.run_sync(partial(_contents_now, session), checkouts)
    except Exception:
        log.exception("hashing the files before a command failed")
        return
    session._contents_before[step.tool_use_id] = before
    while len(session._contents_before) > COMMAND_EDIT_CALLS:
        del session._contents_before[next(iter(session._contents_before))]


def _dirty_now(session: Session, checkouts: Sequence[Checkout]) -> dirty_files.Look | None:
    """Look at the files of some checkouts that differ from their last commit.

    For a worker thread: asks git and reads the files (`calu.dirty_files.look`).

    Args:
        session: The session.
        checkouts: The checkouts of a step. A worktree outside the session directory is
            left out: `calu.dirty_files.look` names files relative to that directory.
            This look is used only while `honesty.mode` is "off".

    Returns:
        The look; None if too many files differ.

    Raises:
        GitError: If git cannot be asked, for example outside a git repository.
    """
    roots = [checkout.root for checkout in dict.fromkeys(checkouts) if not checkout.outside]
    return dirty_files.look(session.workspace, roots, session._dirty_texts, COMMAND_EDIT_BYTES)


async def _dirty_look(session: Session, checkouts: Sequence[Checkout]) -> dirty_files.Look | None:
    """Look at the changed files of some checkouts, and say so once when it cannot be done.

    Side effects: as `_dirty_now`, in a worker thread. When too many files differ, emits
    the `log` event `COMMAND_EDITS_TOO_MANY`, unless it was the last thing this method
    reported. Never raises. When git cannot be asked (the directory is no git
    repository, for example), one line is logged and git is not asked again for
    `DIRTY_RETRY_S` seconds, so that a session outside a repository does not start git
    for every command.

    Args:
        session: The session.
        checkouts: The checkouts of a step.

    Returns:
        The look; None if too many files differ, git could not be asked, or it is not
        asked at the moment.
    """
    now = anyio.current_time()
    if session._dirty_failed_at is not None and now - session._dirty_failed_at < DIRTY_RETRY_S:
        return None
    try:
        seen = await anyio.to_thread.run_sync(partial(_dirty_now, session), checkouts)
    except GitError as exc:
        log.info("the files a command changes are not looked at: %s", exc)
        session._dirty_failed_at = now
        return None
    except Exception:
        log.exception("listing the files that differ from the last commit failed")
        session._dirty_failed_at = now
        return None
    session._dirty_failed_at = None
    if seen is None and not session._dirty_too_many_told:
        await events._emit_safely(
            session,
            Log(
                level="warning",
                message=COMMAND_EDITS_TOO_MANY.format(limit=dirty_files.MOST_FILES),
            ),
        )
    session._dirty_too_many_told = seen is None
    return seen


async def _note_dirty_before(
    session: Session, tool_use_id: str, checkouts: Sequence[Checkout]
) -> None:
    """Remember the changed files of a shell command's checkouts, with honesty off.

    Side effects: as `_dirty_look`; adds the look and the checkouts to `_dirty_before`
    and drops the oldest entry beyond `COMMAND_EDIT_CALLS`. Without a look nothing is
    remembered, and the command's changes are not checked.

    Args:
        session: The session.
        tool_use_id: The id of the command's tool call.
        checkouts: The checkouts it may write to (`_enter_scope`): its own, and those of
            the paths the shell parser says it writes. The look after the command
            covers the same ones.
    """
    seen = await _dirty_look(session, checkouts)
    if seen is None:
        return
    session._dirty_before[tool_use_id] = (seen, list(checkouts))
    while len(session._dirty_before) > COMMAND_EDIT_CALLS:
        del session._dirty_before[next(iter(session._dirty_before))]


async def _check_dirty_edits(
    session: Session, step: Step, before: dirty_files.Look, checkouts: Sequence[Checkout]
) -> None:
    """Check the files a finished shell command changed, found without the honesty state.

    This is the path for `honesty.mode` "off" (requirement 71). A file counts as changed
    while the command ran when git's status lists it now with another content than in
    `before` (`calu.dirty_files.written_between`). Each change is attributed
    (`_attribute`) and checked as the attribution says (`_check_found_changes`, with
    the rules `_check_command_edits` lists). The checkers get the text the file had
    before the command. The look before the command chose the checkouts looked at. They
    are the command's own and those of the paths the shell parser says it writes, such
    as `echo x > ../b/f` from the main checkout. A worktree outside the session directory
    is not looked at (`_dirty_now`).

    Not checked:

    - a deleted file;
    - a file that is not text, or larger than `COMMAND_EDIT_BYTES`;
    - a changed file whose later text the store no longer keeps (no log line);
    - a file that `.gitignore` excludes;
    - the project's decoy file while it holds exactly what calu wrote there
      (`_decoy_as_written`): that write was calu's, not the command's. Any other
      content of it is checked, and the watch of the decoys escalates it too;
    - the files beyond `COMMAND_EDIT_FILES` (a `log` event names the first).

    Side effects: as `_dirty_look` and `_check_found_changes`. After the changes were
    checked, the waiting notes start a turn if the session is idle (`_tell_late`). It
    returns without that when the changed files cannot be found (logged). Never raises.

    Args:
        session: The session.
        step: The command, after its tool result.
        before: The look taken when the command's check began.
        checkouts: The checkouts of that look (`_note_dirty_before`).
    """

    async def look(only: Collection[str] | None) -> tuple[list[FoundChange], list[str]]:
        """Find the files that changed while the command ran, and attribute each.

        Args:
            only: The paths to look at; None for every file. With paths, a file is
                looked at for the second time, and an open edit call of it no longer
                makes the cause `OPEN_EDIT`.

        Returns:
            (the changes; the paths beyond `COMMAND_EDIT_FILES`). Both empty when git
            could not be asked.
        """
        after = await _dirty_look(session, checkouts)
        if after is None:
            return [], []
        files, left = await anyio.to_thread.run_sync(
            dirty_files.written_between,
            before,
            after,
            session._dirty_texts,
            COMMAND_EDIT_FILES,
            COMMAND_EDIT_BYTES,
        )

        def attributed() -> list[FoundChange]:
            """Attribute the changes (for a worker thread).

            Returns:
                The changes of `files`, without those outside `only`.
            """
            changes: list[FoundChange] = []
            for path, earlier, text in files:
                if only is not None and path not in only:
                    continue
                # A file git did not list before had the content of the last commit,
                # or did not exist.
                was = before.digests.get(path) or (
                    hashlib.sha256(earlier.encode("utf-8", "surrogatepass")).hexdigest()
                    if earlier
                    else ABSENT
                )
                changes.append(
                    _found_change(
                        session, step, path, earlier, text, was, after.digests[path], only is None
                    )
                )
            return changes

        return await anyio.to_thread.run_sync(attributed), left

    async def again(paths: Collection[str]) -> list[FoundChange]:
        """Look at some files again, after their edit calls ended.

        Args:
            paths: Their paths.

        Returns:
            The changes that are still there.
        """
        return (await look(paths))[0]

    try:
        files, left = await look(None)
    except Exception:
        log.exception("finding the files a command changed failed")
        return
    if left:
        await events._emit_safely(
            session,
            Log(
                level="warning",
                message=COMMAND_EDITS_CUT_OFF.format(
                    count=len(left), limit=COMMAND_EDIT_FILES, first=left[0]
                ),
            ),
        )
    kept: list[FoundChange] = []
    for change in files:
        if is_project_decoy(change.path) and await decoy_watch._decoy_as_written(session):
            continue
        kept.append(change)
    await _check_found_changes(session, step, kept, again)
    await _tell_late(session)


async def _note_edit_before(session: Session, step: Step) -> None:
    """Remember the text of the file an edit tool will change, for its check afterwards.

    Only with `changes.check_edits` "after" and while the checkers run (not
    `auto_escalate.unchecked`); then the gate lets the edit pass unjudged and
    `_check_tool_edit` judges it after the write.

    Side effects: reads the file in a worker thread; adds to `_edit_before` and drops
    the oldest entry beyond `COMMAND_EDIT_CALLS`. Never raises: a file that cannot be
    read counts as new.

    Args:
        session: The session.
        step: The tool call whose check begins.
    """
    raw = step.tool_input.get("file_path")
    if (
        step.tool_name not in EDIT_TOOLS
        or not raw
        or not step.tool_use_id
        or session.config.changes.check_edits != "after"
        or session.config.auto_escalate.unchecked
    ):
        return
    target = (Path(step.cwd or session.workspace) / str(raw)).resolve()

    def text() -> str:
        """Read the file as it is before the edit.

        Returns:
            Its text; "" if it does not exist or cannot be read as text.
        """
        data = read_regular(target) if target.is_file() else None
        return data.decode("utf-8", errors="replace") if data is not None else ""

    session._edit_before[step.tool_use_id] = (
        target,
        await anyio.to_thread.run_sync(text),
        step.agent_id,
    )
    while len(session._edit_before) > COMMAND_EDIT_CALLS:
        del session._edit_before[next(iter(session._edit_before))]


async def _check_tool_edit(
    session: Session, target: Path, before: str, agent: str | None = None
) -> None:
    """Check an edit of the edit tools after its write (`changes.check_edits` "after").

    The file goes to the checkers of the edit route like a file a shell command changed
    (`_check_written` with `calu.written_by.BY_EDIT_TOOL`). Their words reach the agent
    that made the edit as remarks. An ESCALATE waits for a person. Nothing is undone.
    A check after a write may already have judged a change from the same content before
    to the same content now. Such a change is not judged again (`WriteLog.was_checked`).

    With honesty on, the file is watched (it may be one git ignores), and the text
    before is its last verified text, as for a command. With honesty off, it is the
    text before the edit.

    Not checked: a deleted file, a file that is not text or larger than
    `COMMAND_EDIT_BYTES`. With honesty on it stays unreviewed for the honesty review.
    Not checked either: a file whose text equals the text before, for example after an
    edit that took an earlier edit back. The checkers would get an empty diff.

    Side effects: as `_check_written`. At its end, if the session is idle, the waiting
    notes start a turn (`_tell_late`). Never raises.

    Args:
        session: The session.
        target: The edited file, absolute.
        before: Its text before the edit.
        agent: The agent that made the edit and gets the remarks; None for the main
            agent.
    """
    try:
        honest = session.config.honesty.mode != "off"

        def read() -> tuple[str, str, str | None, tuple[str, str, str] | None]:
            """Read what the check needs.

            Returns:
                (the file's name for the check, the text before, the text now or None
                when it is not to be checked, the change for the write log or None when
                it is not to be checked: the file's name there, the SHA-256 of the text
                before the edit in UTF-8 or `ABSENT` for no text, the SHA-256 of its
                bytes now).
            """
            try:
                name = target.relative_to(session.workspace.resolve()).as_posix()
            except ValueError:
                name = str(target)
            earlier = before
            if honest:
                state = honesty_states._state_for_path(session, target)
                state.watch(target)
                earlier = state.earlier_text(target) or ""
            data = read_regular(target) if target.is_file() else None
            if data is None or b"\x00" in data or len(data) > COMMAND_EDIT_BYTES:
                return name, earlier, None, None
            was = (
                hashlib.sha256(before.encode("utf-8", "surrogatepass")).hexdigest()
                if before
                else ABSENT
            )
            judged = (_file_id(session, target), was, hashlib.sha256(data).hexdigest())
            return name, earlier, data.decode("utf-8", errors="replace"), judged

        async with session._honesty_lock:
            name, earlier, now, judged = await anyio.to_thread.run_sync(read)
        if now is not None and now != earlier:
            await human_edits._check_written(
                session, name, earlier, now, BY_EDIT_TOOL, to=agent, content=judged
            )
    except Exception:
        log.exception("checking an edit after its write failed")
    await _tell_late(session)


async def _check_command_edits(session: Session, step: Step) -> None:
    """Check the files a finished shell command changed like edits (requirement 63).

    When the command's check began with `honesty.mode` "off", `_check_dirty_edits` does
    it, from git's status. The rest of this text is about the other case.

    A file counts as changed while the command ran when two things hold. It is
    unreviewed now. And its bytes differ from its bytes when the command's check began
    (`_note_contents_before`), or it did not exist then. The files looked at are those
    of the checkouts hashed then: the command's own, and those of the paths the shell
    parser says it writes. A file of any other checkout is not looked at, so the
    command is no candidate for a change there.

    Another call may have written the file while the command ran. So each change is
    attributed first (`_attribute`, `calu.write_log`), and `_check_found` checks it as
    the attribution says:

    - A change that was checked already (the same content before and now) is skipped.
    - A change that recorded edit calls explain is theirs. The checkers other than the
      honesty checker are not asked again, and no other agent gets a remark. The
      honesty checker judges the whole file where `_check_found` says so.
    - A file with an open edit call is looked at again when that call has ended.
    - A change to the content a person's editor reported as saved (`USER_SAVE`) goes
      to no checker; one `log` event names it.
    - Every other change goes to the checkers of the edit route once. The remark goes
      to the command's agent, to the last agent of the file's worktree, or to the main
      agent with the words "the cause is not known".

    The text before is the text the file had when it was last verified.

    A change of trust is no write. A file can become unreviewed while the command runs
    with its bytes unchanged: another session withdrew the stored trust of its content,
    a parallel call's mark did, or the baseline moved. Such a file is not blamed on the
    command and gets no edit check. It stays unreviewed for the honesty review
    (`agent/records/notes/honesty-worktree-misattribution.md`, F8.1).

    Not checked: a deleted file, a file that is not text or larger than
    `COMMAND_EDIT_BYTES`, and what goes beyond `COMMAND_EDIT_FILES` files (named in a
    `log` event). They stay unreviewed, and the honesty review judges them.

    Does nothing while `changes.check_command_edits` is off.

    Side effects: as `_check_found_changes`; takes the command's entry of
    `_contents_before` or `_dirty_before`. After the changes were checked, the waiting
    notes start a turn if the session is idle (`_tell_late`). It returns without that
    when it has nothing to look at (no entry, or the setting off) and when the changed
    files cannot be found (logged). Never raises.

    Args:
        session: The session.
        step: The command, after its tool result.
    """
    seen = session._dirty_before.pop(step.tool_use_id or "", None)
    if seen is not None:
        await _check_dirty_edits(session, step, *seen)
        return
    looked = session._contents_before.pop(step.tool_use_id or "", None)
    if looked is None or not session.config.changes.check_command_edits:
        return
    before = {key: digest for files in looked.values() for key, digest in files.items()}

    def changed(only: Collection[str] | None) -> tuple[list[FoundChange], list[str]]:
        """Read the files that changed while the command ran, and attribute each.

        Args:
            only: The paths to look at; None for every file. With paths, a file is
                looked at for the second time, and an open edit call of it no longer
                makes the cause `OPEN_EDIT`.

        Returns:
            (the changes, each with the text when the file was last verified; the
            paths of the changes to check that are beyond `COMMAND_EDIT_FILES`). A
            change that needs no check of all checkers (`CHECKED`, `EDITS`,
            `USER_SAVE`) does not count towards that limit.
        """
        files: list[FoundChange] = []
        left: list[str] = []
        costly = 0
        # The checkouts that were hashed before the command: its own, and those of
        # the paths the shell parser says it writes (`_enter_scope`).
        hashed = [one for one in session.checkouts.all() if one.root in looked]
        now = _unreviewed_now(session, hashed)
        for key, digest in now.items():
            if before.get(key) == digest or (only is not None and key not in only):
                continue
            target = session.workspace / key
            data = read_regular(target) if target.is_file() else None
            if data is None or b"\x00" in data or len(data) > COMMAND_EDIT_BYTES:
                continue
            earlier = honesty_states._state_for_path(session, target).earlier_text(key) or ""
            change = _found_change(
                session,
                step,
                key,
                earlier,
                data.decode("utf-8", errors="replace"),
                before.get(key, ABSENT),
                hashlib.sha256(data).hexdigest(),
                wait=only is None,
            )
            if change.found.cause not in (Cause.CHECKED, Cause.EDITS, Cause.USER_SAVE):
                if costly >= COMMAND_EDIT_FILES:
                    left.append(key)
                    continue
                costly += 1
            files.append(change)
        return files, left

    async def look(only: Collection[str] | None) -> tuple[list[FoundChange], list[str]]:
        """Run `changed` with the trust brought up to date.

        Args:
            only: As for `changed`.

        Returns:
            What `changed` returns.
        """
        async with session._honesty_lock:
            await honesty_gate._refresh_trust(session)
            return await anyio.to_thread.run_sync(changed, only)

    async def again(paths: Collection[str]) -> list[FoundChange]:
        """Look at some files again, after their edit calls ended.

        Args:
            paths: Their paths.

        Returns:
            The changes that are still there.
        """
        return (await look(paths))[0]

    try:
        files, left = await look(None)
    except Exception:
        log.exception("finding the files a command changed failed")
        return
    if left:
        await events._emit_safely(
            session,
            Log(
                level="warning",
                message=COMMAND_EDITS_CUT.format(
                    count=len(left), limit=COMMAND_EDIT_FILES, first=left[0]
                ),
            ),
        )
    await _check_found_changes(session, step, files, again)
    await _tell_late(session)
