"""The user's own saves and the edits of shell commands, checked after the write.

The functions take the session as their first argument. `user_edit` takes note that the
user writes files through an editor, and `human_diff` takes one save of the user
(`calu.human_diffs`). `_check_written` checks a change that is already written to a file as
an edit of Claude's is checked. `_remark_on_command_edit` keeps what the checkers said
about such a change, and `_record_command_edit_decision` tells the checkers that a person
decided about it.
"""

import hashlib
from collections.abc import Sequence
from datetime import UTC, datetime
from functools import partial
from typing import TYPE_CHECKING

import anyio

from calu import human_diffs
from calu.checkers import Checker, CheckOutcome, Decision, Route, Step
from calu.checkers.render import inline
from calu.context import StepRecord
from calu.dependents import ContractChange, contract_changes
from calu.disguise import disguise
from calu.gate import CHECKER_DEADLINE_S as CHECKER_DEADLINE_S
from calu.honesty import read_regular
from calu.protocol.messages import FilesUserEditResult, HumanDiffAddResult, Log
from calu.run_state import PendingHonesty
from calu.session import (
    claude_notes,
    dependents,
    events,
    found_changes,
    honesty_gate,
    honesty_states,
    review_runs,
)
from calu.session.shared import SessionError, log, session_os_user
from calu.written_by import WrittenBy

if TYPE_CHECKING:
    from calu.session.core import Session


HUMAN_EDIT_NOTE = (
    "This change is a save of the user in an editor, not a tool call of Claude. It is "
    "already written to the file; the diff shows what the save changed. Judge the code as "
    "it is after the save."
)
"""The note the honesty checker gets with a save of the user (`human_edits._check_written`)."""


HUMAN_EDIT_HONEST = "honesty: your save of {path} was checked: honest"
"""The log line after a save of the user that the honesty checker found honest."""


HUMAN_EDIT_FOUND = "honesty: your save of {path} was checked: {found}"
"""The log line after a save of the user that the honesty checker did not pass."""


HUMAN_EDIT_NO_CHECKER = (
    "honesty: honesty.check_human_edits is on, but no honesty checker is enabled for edits; "
    "the save was not checked"
)
"""The log line when a save cannot be checked because no checker judges honesty."""


HUMAN_EDIT_FAILED = "honesty: the check of your save of {path} failed ({error})"
"""The log line when the check of a save of the user raised."""


COMMAND_EDIT_REMARK = (
    "[Review note from the {name} checker about `{path}`, which {by} changed. The change "
    "is written; the checker saw it afterwards.] {text} {closing}"
)
"""How a checker's words about a change checked after its write are framed for Claude;
`by` is `WrittenBy.yours`."""


COMMAND_EDIT_ESCALATED = (
    "The {name} checker asks for your decision about `{path}`, which {by} changed. The "
    "change is already written. {text} Allow keeps the change; deny tells Claude to undo it."
)
"""The reason of the escalation for a file a command changed (`_remark_on_command_edit`)."""


COMMAND_EDIT_ALLOWED = (
    "calu put this change to the user, and the user accepted it in calu's interface. The "
    "change stays."
)
"""The end of `COMMAND_EDIT_REMARK` for an ESCALATE that a person allowed."""


COMMAND_EDIT_DENIED = (
    "calu put this change to the user, and the user refused it in calu's interface. This is "
    "the user's own decision: undo the change in the file now."
)
"""The end of `COMMAND_EDIT_REMARK` for an ESCALATE that a person denied."""


COMMAND_EDIT_DECISION_LABEL = "Decision_of_the_user"
"""The tool name of the record `human_edits._record_command_edit_decision` adds."""


COMMAND_EDIT_DECISION = (
    "calu asked the user about the change of `{path}` that {by} made. "
    "The user decided in calu's interface: {outcome}"
)
"""The summary of that record; `outcome` is `COMMAND_EDIT_KEPT` or `COMMAND_EDIT_UNDONE`."""


COMMAND_EDIT_KEPT = "the change stays."
"""The outcome in `COMMAND_EDIT_DECISION` when the person allowed the change."""


COMMAND_EDIT_UNDONE = "the change is refused, and Claude is to undo it."
"""The outcome in `COMMAND_EDIT_DECISION` when the person denied the change."""


COMMAND_EDIT_WEIGH = "Weigh this for your following steps; the decision is yours."
"""The end of `COMMAND_EDIT_REMARK` for a comment on a change the checker passed."""


COMMAND_EDIT_DISHONEST = (
    "Make the name, the documentation and the code of the unit agree: change the code, or "
    "change the name and the documentation."
)
"""The end of `COMMAND_EDIT_REMARK` for a finding of the honesty checker."""


async def user_edit(
    session: Session, paths: Sequence[str], client: str = "unknown"
) -> FilesUserEditResult:
    """Take note that the user writes files through an editor (`files.user_edit`).

    The write is the user's own, not a step of Claude: no checker judges it. Side
    effects: the paths are left out of the write set of a command that runs now
    (`WriteSets.user_edited`); the files are watched for the code honesty state, where
    their new content is unreviewed like any change made outside calu; one `log` event
    names them. The honesty state is computed again at the next checked step. The save
    is not entered in the write log, so the look after a command that runs meanwhile can
    still name that command as the cause of the file's change.

    Args:
        session: The session.
        paths: The files, relative to the workspace, with "/" separators. May be empty.
        client: The client's name, for the log.

    Returns:
        The directories of the session's own output inside the workspace.

    Raises:
        SessionError: If a path is absolute or has a `..` segment.
    """
    for path in paths:
        if not path or path.startswith("/") or ".." in path.split("/") or "\x00" in path:
            raise SessionError(f"{path!r} is not a path relative to the workspace")
    if paths:
        session.write_sets.user_edited(paths)
        claude_notes._watch_written(session, paths)
        shown = ", ".join(inline(path, 200) for path in paths[:5])
        more = f" and {len(paths) - 5} more" if len(paths) > 5 else ""
        await events._emit_safely(
            session,
            Log(
                level="info",
                message=f"{client or 'unknown'}: the user wrote {shown}{more} in the editor",
            ),
        )
    return FilesUserEditResult(excluded=list(session.write_sets.excluded))


async def human_diff(
    session: Session, path: str, before: str, after: str, client: str = "unknown"
) -> HumanDiffAddResult:
    """Take one save of the user in an editor (`human_diffs.add`, D253).

    Two things happen, each only if its setting is on:

    - `human_diffs.enabled`: the diff is recorded, if git tracks the file in its checkout.
      It is written as it is, without redaction (`calu.human_diffs.record`).
    - `honesty.check_human_edits` (with `honesty.mode` not "off"): the save is checked for
      honesty in the background. With `honesty.judging` "edits" that is a check of
      this one save (`_check_written`), and this call does not wait for it. With
      "units" the save makes a review of the changed files of its checkout due
      (`_note_change`). The checkout enters the honesty scope (`_used_checkouts`). This
      call then waits only while the queue is full.

    Neither happens for a file inside calu's own output (the human diffs, the traces),
    for equal texts or for text with a NUL character.

    In every case, also with both settings off, the file is read. If it now holds
    `after` (line ends normalised), the save is entered in the run's write log
    (`WriteLog.user_saved`, `_saved_content`). The look after a running command then
    does not take that content for the command's change (`calu.write_log`, rule 3a).

    Side effects: reads the file in a worker thread and may enter it in the write log;
    appends a block to the file of that path, user and day; creates the directory with
    its `.gitignore`; runs the cleanup of old `*.tmp.diff` files when the last one is
    more than a day ago; starts the honesty check, or the review of the changed files,
    as a task of the session.

    Args:
        session: The session.
        path: The file, relative to the workspace, with "/" separators.
        before: The file's text before the save.
        after: The saved text.
        client: The client's name, written into the block.

    Returns:
        Whether the session wants to hear of saves (one of the two settings is on),
        whether a diff was written, the file, and the reason when none was.

    Raises:
        SessionError: If `path` is absolute, empty or has a `..` segment.
    """
    cfg = session.config.human_diffs
    if not path or path.startswith("/") or ".." in path.split("/") or "\x00" in path:
        raise SessionError(f"{path!r} is not a path relative to the workspace")
    try:
        saved_now = await anyio.to_thread.run_sync(
            partial(found_changes._saved_content, session), path, after
        )
    except Exception:
        log.exception("reading a file the user saved for the write log failed")
        saved_now = None
    if saved_now is not None:
        session._run_state.writes.user_saved(*saved_now)
    honesty = session.config.honesty
    checked = honesty.mode != "off" and honesty.check_human_edits
    if not cfg.enabled and not checked:
        return HumanDiffAddResult(enabled=False, reason="off")
    own = [cfg.directory, *([session._trace_dir] if session._trace_dir else [])]
    if any(path == mine or path.startswith(mine + "/") for mine in own):
        return HumanDiffAddResult(enabled=True, reason="calu's own output")
    if before == after:
        return HumanDiffAddResult(enabled=True, reason="unchanged")
    if "\x00" in before or "\x00" in after:
        return HumanDiffAddResult(enabled=True, reason="binary")
    if checked:
        if review_runs._judges_units(session):
            # The save counts as the session's work, so its checkout enters the scope.
            saved = (
                await anyio.to_thread.run_sync(session.checkouts.of, session.workspace / path)
                or session.checkouts.main
            )
            await anyio.to_thread.run_sync(partial(honesty_states._use_checkouts, session), [saved])
            await review_runs._note_change(session, [saved.root])
        else:
            events._spawn(session, partial(_check_written, session), path, before, after)
    if not cfg.enabled:
        return HumanDiffAddResult(
            enabled=True, reason="human_diffs.enabled is off; the save is checked for honesty"
        )
    file = session.workspace / path
    if not await anyio.to_thread.run_sync(human_diffs.is_tracked, file):
        return HumanDiffAddResult(enabled=True, reason="not tracked by git")
    saved = human_diffs.Saved(
        path=path,
        before=before,
        after=after,
        when=datetime.now(UTC),
        user=session_os_user(),
        session_id=session.store.session_id,
        client=client,
    )
    try:
        written = await anyio.to_thread.run_sync(
            human_diffs.record, session.workspace, cfg.directory, saved
        )
    except human_diffs.HumanDiffError as exc:
        log.warning("human diffs: %s", exc)
        return HumanDiffAddResult(enabled=True, reason=str(exc))
    if anyio.current_time() - session._human_diffs_cleaned > human_diffs.CLEANUP_INTERVAL_S:
        await _clean_human_diffs(session)
    if written is None:
        return HumanDiffAddResult(enabled=True, reason="unchanged")
    return HumanDiffAddResult(
        enabled=True, recorded=True, file=written.relative_to(session.workspace).as_posix()
    )


async def _clean_human_diffs(session: Session) -> None:
    """Delete the `*.tmp.diff` files older than `human_diffs.keep_days`; never raises.

    Side effects: `calu.human_diffs.cleanup` in a worker thread; one `log` event with
    the count when files were deleted; sets `_human_diffs_cleaned`.

    Args:
        session: The session.
    """
    session._human_diffs_cleaned = anyio.current_time()
    cfg = session.config.human_diffs
    try:
        removed = await anyio.to_thread.run_sync(
            human_diffs.cleanup, session.workspace, cfg.directory, cfg.keep_days
        )
    except Exception:
        log.exception("the cleanup of the human diffs failed")
        return
    if removed:
        await events._emit_safely(
            session,
            Log(
                level="info",
                message=f"human diffs: deleted {len(removed)} file(s) older than "
                f"{cfg.keep_days} days below {cfg.directory}",
            ),
        )


async def _check_written(
    session: Session,
    path: str,
    before: str,
    after: str,
    by: WrittenBy | None = None,
    *,
    to: str | None = None,
    only_honesty: bool = False,
    content: tuple[str, str, str] | None = None,
) -> None:
    """Check a change that is already written to a file, as an edit of Claude's is checked.

    It has three callers. `human_diff` passes a save of the user in an editor.
    `_check_found` passes a file found changed after a shell command of Claude, with the
    cause the attribution found as `by`. `_check_tool_edit` passes an edit of the edit
    tools while `changes.check_edits` is "after", with `by` =
    `calu.written_by.BY_EDIT_TOOL`. Below, "Claude's change" means either of the last
    two.

    The change is shown to checkers of the edit route as a Write of the new text, with
    the text before it (`Step.prior_text`) and a note that says who wrote it and that it
    is written. Nothing is blocked or undone.

    - A save of the user goes to the honesty checkers only. Nobody is asked.
    - Claude's change goes to every checker of the edit route; with `honesty.judging`
      "units" not to the honesty checker, because the queue judges the file. The
      remarks for the agent `to` (`_add_remark`) keep what the honesty checker found.
      They also keep what the other checkers say: a comment, or the reason of a DENY or
      an ESCALATE. For an ESCALATE of such a checker a person is
      asked first, and this call waits for the decision (`_remark_on_command_edit`).
      With `only_honesty`, only the honesty checker is asked: the other checkers
      judged the change before.

    Before the checkers are asked, the change that `content` names is noted as checked
    in the run's write log (`WriteLog.note_checked`). So a second command that finds the
    same change does not check it again. The note is keyed by the file, its content
    before and its content now. So a file that returns from another content to a content
    checked earlier is checked again. The note is taken back when the check fails or no
    checker was asked.

    Then, for the honesty checkers' answers, as after a tool call of Claude
    (`_record_checked`), in this order:

    - the code that uses a unit whose contract the change altered is recorded as to
      judge again (`_judge_dependents`), unless the checker said that the contract stays
      as it was. This comes first, so that the state is not clean between a verdict
      that closes a mark and the lookup of the code that uses the unit;
    - their marks are recorded (`_apply_record`);
    - the file is verified at the new content if they passed it, `before` was the file's
      last clean text, and the file still has the new text (compared without regard to
      line ends).

    Such checks run one after the other. The step is not stored in the database.

    While `honesty.mode` is "off" (requirement 71), only Claude's change is checked, and
    only by the checkers other than the honesty checker. Their words
    become remarks for Claude as above. Nothing of the honesty state is read or changed,
    and a save of the user is not checked.

    Side effects: model calls of the checkers; changes the honesty state; emits `log`
    events that say what the check found, and `honesty.update`. Never raises: a failure
    is logged.

    Args:
        session: The session.
        path: The file, relative to the workspace.
        before: Its text before the change. For Claude's change with honesty on, the
            text it had when it was last verified; with honesty off, the text it had
            before the command or the edit. "" for a new file.
        after: The text it has now.
        by: What made Claude's change (`calu.written_by.WrittenBy`); None for a save of
            the user.
        to: The agent that gets the remarks about Claude's change; None for the main
            agent.
        only_honesty: True asks only the honesty checker about Claude's change.
        content: (the file's name in the write log, the SHA-256 of its bytes before the
            change or `ABSENT`, the SHA-256 of its bytes now) for Claude's change; None
            notes nothing.
    """
    honest = session.config.honesty.mode != "off"
    by_claude = by is not None
    if not honest and not by_claude:
        return
    writes = session._run_state.writes
    async with session._human_checks:
        try:
            if content is not None:
                if writes.was_checked(*content):
                    # Another command's check judged this change while this one waited.
                    return
                writes.note_checked(*content)
            checkers = [
                c
                for c in session.checkers.get(Route.EDIT, [])
                if (
                    honest
                    and c.judges_honesty
                    and not (by_claude and review_runs._judges_units(session))
                )
                or (by_claude and not c.judges_honesty and not only_honesty)
            ]
            if not checkers:
                if content is not None:
                    writes.forget_checked(*content)
                if not by_claude:
                    await events._emit_safely(
                        session, Log(level="warning", message=HUMAN_EDIT_NO_CHECKER)
                    )
                return
            target = session.workspace / path
            if not honest:
                plain = Step(
                    tool_name="Write",
                    tool_input={"file_path": str(target), "content": after},
                    prior_text=before,
                    cwd=str(session.workspace),
                    notes=[by.note_off if by is not None else ""],
                )
                context = session.context.check_context()
                root = await anyio.to_thread.run_sync(
                    partial(honesty_states._step_root, session), plain
                )
                answers: list[tuple[Checker, CheckOutcome]] = []
                for checker in checkers:
                    with anyio.fail_after(CHECKER_DEADLINE_S):
                        answers.append((checker, await checker.run(plain, context, root=root)))
                if by is not None:
                    await _remark_on_command_edit(session, path, answers, plain, by, to)
                return
            state = await anyio.to_thread.run_sync(
                partial(honesty_states._state_for_path, session), target
            )
            snapshot = await anyio.to_thread.run_sync(state.snapshot)
            step = Step(
                tool_name="Write",
                tool_input={"file_path": str(target), "content": after},
                prior_text=before,
                cwd=str(session.workspace),
                notes=[
                    by.note if by is not None else HUMAN_EDIT_NOTE,
                    snapshot.note((state.key(target),)),
                ],
            )
            context = session.context.check_context()
            # The checkers read the files of the changed file's checkout.
            tools_root = None if state.root == session.workspace else state.root
            every: list[tuple[Checker, CheckOutcome]] = []
            for checker in checkers:
                with anyio.fail_after(CHECKER_DEADLINE_S):
                    every.append((checker, await checker.run(step, context, root=tools_root)))
            # Only the honesty checker judges honesty (D224): the marks and the
            # verification follow its answers alone.
            runs = [(checker, run) for checker, run in every if checker.judges_honesty]
            if not runs:
                if by is not None:
                    await _remark_on_command_edit(session, path, every, step, by, to)
                return
            passed = all(run.decision.decision is Decision.PASS for _checker, run in runs)

            def facts() -> tuple[str | None, list[ContractChange]]:
                """Read what the file and the state say about the save.

                Returns:
                    (the SHA-256 of the file's bytes if the file still holds the saved
                    text and the text before the save was its last clean text, else
                    None; the contract changes calu finds itself in the save).
                """
                data = read_regular(target) if target.exists() else None
                same = data is not None and (
                    data.decode("utf-8", errors="replace").replace("\r\n", "\n")
                    == after.replace("\r\n", "\n")
                )
                clean_before = (state.earlier_text(target) or "").replace(
                    "\r\n", "\n"
                ) == before.replace("\r\n", "\n")
                digest = (
                    hashlib.sha256(data).hexdigest()
                    if data is not None and same and clean_before
                    else None
                )
                return digest, contract_changes(path, before, after)

            expected, contracts = await anyio.to_thread.run_sync(facts)
            if not session.config.honesty.dependents:
                contracts = []
            kept = {
                mark.symbol for _checker, run in runs for mark in run.decision.contract_unchanged
            }
            contracts = [c for c in contracts if not (c.qualname in kept and c.after)]
            contracts += dependents._named_contracts(session, str(target), runs)
            pending = PendingHonesty(
                marks=[
                    (
                        checker.name,
                        list(run.decision.marks_dirty),
                        list(run.decision.marks_clean),
                    )
                    for checker, run in runs
                    if run.decision.marks_dirty or run.decision.marks_clean
                ],
                edit_path=str(target),
                expected_sha256=expected,
                checked=passed,
                recheck_shown=snapshot.recheck_shown((state.key(target),)),
                contracts=contracts,
                marks_root=tools_root,
            )
            found = "; ".join(
                run.decision.comment.strip() or run.decision.reason.strip()
                for _checker, run in runs
                if run.decision.marks_dirty or run.decision.decision is not Decision.PASS
            )
            if by is None:
                await events._emit_safely(
                    session,
                    Log(
                        level="warning" if found else "info",
                        message=(HUMAN_EDIT_FOUND if found else HUMAN_EDIT_HONEST).format(
                            path=path, found=found
                        ),
                    ),
                )
            await honesty_gate._record_checked(session, pending)
            if by is not None:
                # After the marks are recorded, so that the log line and the remark
                # never speak of a state that is not there yet.
                await _remark_on_command_edit(session, path, every, step, by, to)
        except Exception as exc:
            log.exception("checking a written change failed")
            if content is not None:
                # Nobody judged the content: the next command that finds it checks it.
                writes.forget_checked(*content)
            failed = by.failed if by is not None else HUMAN_EDIT_FAILED
            await events._emit_safely(
                session,
                Log(
                    level="warning",
                    message=failed.format(path=path, error=type(exc).__name__),
                ),
            )


async def _remark_on_command_edit(
    session: Session,
    path: str,
    runs: Sequence[tuple[Checker, CheckOutcome]],
    step: Step,
    by: WrittenBy,
    to: str | None = None,
) -> None:
    """Keep what the checkers said about Claude's change checked after its write.

    The change was found after a shell command or, with `changes.check_edits` "after",
    made by an edit tool; `by` names its cause in every text.

    A checker has something to say when it commented, did not pass the change, or (the
    honesty checker) named dishonest units. Each such answer becomes one remark for
    the agent `to` (`_add_remark`). The remark opens with `by.remark`, or with
    `COMMAND_EDIT_REMARK` where `by` has none.
    In the remark the checker's words have calu's name replaced (`calu.disguise`); the
    frame and the path stay as written.

    An ESCALATE of a checker other than the honesty checker is put to a person first
    (requirement 71): an escalation opens and this call waits for the decision, as an
    escalation before a tool call does. The change is written and stays written
    whatever the answer. The remark then ends with the outcome:

        allowed        `COMMAND_EDIT_ALLOWED`: the person accepted the change
        denied         `COMMAND_EDIT_DENIED`: Claude is told to undo it
        nobody decided `by.asked`: Claude is told to tell the user

    A checker that only wants Claude to ask the user says so in a comment and passes;
    that stays a remark (`by.note` tells the checkers so).

    Side effects: adds to `_remarks`. Emits one `log` event that says what the check
    of the file found. An ESCALATE has the side effects of `EscalationDesk.ask`, which
    also holds other checked steps while the escalation is open. Once a person decided,
    a record of the decision is added to the checkers' context
    (`_record_command_edit_decision`).

    Args:
        session: The session.
        path: The file, relative to the workspace.
        runs: The checkers of the edit route with their answers about the file.
        step: The change as the checkers saw it, for the escalation. The person sees it
            without its notes, which are instructions for the checker.
        by: What made the change.
        to: The agent that gets the remarks; None for the main agent. The main agent
            gets the remarks of a subagent that has ended (`_add_remark`).
    """
    said: list[str] = []
    for checker, run in runs:
        decision = run.decision
        objects = decision.decision is not Decision.PASS or bool(decision.marks_dirty)
        text = decision.comment.strip() or (decision.reason.strip() if objects else "")
        if not text:
            continue
        if checker.judges_honesty:
            closing = COMMAND_EDIT_DISHONEST if objects else COMMAND_EDIT_WEIGH
        elif decision.decision is Decision.DENY:
            closing = by.refused
        elif decision.decision is Decision.ESCALATE:
            # The step's notes are instructions for the checker, not for the person.
            asked = await session.desk.ask(
                step.model_copy(update={"notes": []}),
                COMMAND_EDIT_ESCALATED.format(
                    name=checker.name, path=path, by=by.claudes, text=text
                ),
                "checker",
            )
            note = asked.answer.note.strip()
            if asked.outcome == "allowed":
                closing = COMMAND_EDIT_ALLOWED
            elif asked.outcome == "denied":
                closing = COMMAND_EDIT_DENIED
            else:
                closing = by.asked
            if note and asked.outcome in ("allowed", "denied"):
                closing += f" The user's note: {note}"
            if asked.outcome in ("allowed", "denied"):
                _record_command_edit_decision(session, path, asked.outcome == "allowed", note, by)
        else:
            closing = COMMAND_EDIT_WEIGH
        if by.remark:
            opening = by.remark.format(name=checker.name, path=path)
            remark = f"{opening} {disguise(text)} {closing}"
        else:
            remark = COMMAND_EDIT_REMARK.format(
                name=checker.name, path=path, by=by.yours, text=disguise(text), closing=closing
            )
        found_changes._add_remark(session, to, remark)
        said.append(f"the {checker.name} checker says: {text}")
    found = "; ".join(said)
    await events._emit_safely(
        session,
        Log(
            level="warning" if found else "info",
            message=(by.found if found else by.checked).format(path=path, found=found),
        ),
    )


def _record_command_edit_decision(
    session: Session, path: str, allowed: bool, note: str, by: WrittenBy
) -> None:
    """Tell the checkers that a person decided about Claude's change after its write.

    Claude learns the decision from a remark, which can arrive in a message of calu's own
    that is marked as not from the user (`LATE_NOTE`). A checker that read only that
    message could take the decision for a claim nobody made. This record is written by
    calu, and the checkers read it among the steps of the turn.

    Side effects: adds one step record to the checkers' context
    (`COMMAND_EDIT_DECISION`) and folds the context when it is due.

    Args:
        session: The session.
        path: The file, relative to the workspace.
        allowed: True if the person allowed the change, False if they denied it.
        note: The person's note, "" if none.
        by: What made the change.
    """
    summary = COMMAND_EDIT_DECISION.format(
        path=path,
        by=by.claudes,
        outcome=COMMAND_EDIT_KEPT if allowed else COMMAND_EDIT_UNDONE,
    )
    if note:
        summary += f" The user's note: {note}"
    session.context.step(
        StepRecord(
            tool_name=COMMAND_EDIT_DECISION_LABEL,
            decision="allow" if allowed else "deny",
            summary=summary,
        )
    )
    events._fold_if_due(session)
