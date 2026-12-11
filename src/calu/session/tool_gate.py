"""A tool call of Claude Code from the hook to the recorded decision (ToolGate).

The functions take the session as their first argument. `pre_tool_use` answers the
PreToolUse hook: it waits while an escalation is open, lets `calu.gate.StepGate` decide
(`_checked`), takes the call's locks, checks again when another call ended meanwhile
(`_check_again`) and records the decision (`_record_check`). `ask` and `_ask` put a step to
a person. The module also says which checkouts a step belongs to (`step_checkouts`,
`_refresh_checkouts`, `_enter_scope`) and sends the diffs of edits to the clients
(`_emit_edit_diff`, `_emit_found_diff`).
"""

import contextlib
import time
from collections.abc import Sequence
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

import anyio

from calu import debuglog
from calu.checkers import CheckDecision, Checker, CheckOutcome, Decision, Route, Step
from calu.checkers.policy import EDIT_TOOLS, HANDBACK_TOOL, READ_ONLY_TOOLS, SHELL_TOOLS
from calu.checkers.render import changed_lines, edited_file, safe_name
from calu.checkers.shell import parse_command
from calu.checkouts import Checkout, run_paths, worktree_name
from calu.claude.runner import GateResult, HumanAnswer, Verdict
from calu.claude.sdk_runner import HOOK_TIMEOUT_S
from calu.context import StepRecord
from calu.dependents import ContractChange
from calu.disguise import disguise, disguise_within
from calu.escalations import Asked
from calu.gate import Decided, PendingNarration, unrecorded
from calu.ignored_files import written_paths
from calu.protocol.messages import CheckResult as CheckResultEvent
from calu.protocol.messages import EditDiff, HonestyFileStatus, HonestyUnitStatus, Log
from calu.session import (
    arc_link,
    claude_notes,
    configuration,
    dependents,
    events,
    found_changes,
    honesty_gate,
    honesty_states,
    subagents,
    trace_files,
)
from calu.session.shared import log
from calu.steps import edit_place
from calu.store import StepDecision

if TYPE_CHECKING:
    from calu.session.core import Session


HARNESS_ASKED = (
    "Claude Code's own approval asked for a confirmation; calu's checkers had no objection to "
    "this step (PASS, see the check above). Whoever answers decides whether it runs."
)
"""Reason of an escalation that nothing in calu raised (agent/records/PLAN.md D38).

Claude Code's auto mode does not only allow and deny: it can also ask. A PASS leaves the
decision to it (D21). When it decides to ask, the SDK calls `can_use_tool`, which is calu's
wait for a human. So the step escalates even though no checker objected. Saying that plainly
matters, because the human would otherwise look for a checker's reason that does not exist.

What Claude Code itself says it is asking about goes **before** this (`Step.asked_about`,
D60), because that is the part a human acts on; this explains how the question got to them.
"""


CHECKER_COMMENT_TEMPLATE = (
    "[Review note from the {route} checker{about}, which reviews your steps on behalf of the "
    "user] {comment} Weigh this for your following steps; the decision is yours."
)
"""How a checker comment on an allowed step is framed for Claude. A reminder or a suggestion,
not an order (the owner's principle of 2026-11-22: the checker is usually a smaller model than
Claude). The earlier wording "Apply this to your following steps." was honored in 3 of 3 live
runs (sitl's `spike_checker_comment.py`); this one is not measured yet.

For an edit, `about` names its file and lines (`CHECKER_COMMENT_ABOUT`). Claude may send
several edits at once, and the note must say which one it is about (the owner, 2026-12-05).
For other steps `about` is ""."""


CHECKER_COMMENT_ABOUT = " on your edit of {place}"
"""The part of `CHECKER_COMMENT_TEMPLATE` that names an edit's place (`calu.steps.edit_place`)."""


DECISION_NOTE_TEMPLATE = (
    "[The user {decision} a {tool} step of this turn that waited for approval, and wrote this "
    "note to Claude]\n{note}"
)
"""How the note a human wrote with a decision about an escalation is recorded as user input
in the checkers' context. `decision` is "allowed" or "denied"."""


QUESTION_ANSWER_TEMPLATE = (
    "[The user's answer to a question Claude asked in this turn]\n{questions}\n\n"
    "The user's answer:\n{answer}"
)
"""How a human's answer to a question of the agent is recorded as user input: in the checkers'
context and in the stored turn that every history view shows. `questions` is what Claude asked
(`question_lines`), `answer` the user's own text (the chosen options and any free text)."""


def question_lines(tool_input: dict[str, Any]) -> str:
    """Render the questions of an `AskUserQuestion` call for the record of the user's answer.

    An answer alone ("Spaces", "Option 2") says nothing without its question, and the answers
    are authoritative input for the requirements. So the record keeps each question with its
    header and its options. The input is Claude's and is read defensively: entries that are not
    objects are skipped.

    Example: one question with the header "Indentation" and two options gives

        Question (Indentation): Tabs or spaces?
        Options: Tabs (tab characters); Spaces (space characters)

    Args:
        tool_input: The input of the `AskUserQuestion` call.

    Returns:
        One "Question ..." line per question, each followed by an "Options ..." line if it has
        options ("Options, several may be chosen: ..." for a multiple choice), the questions
        separated by a blank line. "Question: (not recorded)" if the input holds no question.
    """
    questions = tool_input.get("questions")
    blocks: list[str] = []
    for question in questions if isinstance(questions, list) else []:
        if not isinstance(question, dict):
            continue
        header = str(question.get("header") or "").strip()
        text = str(question.get("question") or "").strip() or "(no text)"
        lines = [f"Question ({header}): {text}" if header else f"Question: {text}"]
        options = question.get("options")
        shown: list[str] = []
        for option in options if isinstance(options, list) else []:
            if not isinstance(option, dict):
                continue
            label = str(option.get("label") or "").strip()
            description = str(option.get("description") or "").strip()
            if label:
                shown.append(f"{label} ({description})" if description else label)
        if shown:
            several = ", several may be chosen" if question.get("multiSelect") is True else ""
            lines.append(f"Options{several}: " + "; ".join(shown))
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks) if blocks else "Question: (not recorded)"


LOCK_HOOK_MARGIN_S = 30.0
"""Seconds kept back from the PreToolUse hook's timeout (`HOOK_TIMEOUT_S`) when an approved
call waits for its locks there, so that the hook answers before Claude Code gives up on it.
The second check of a command (`tool_gate._check_again`) ends at the same point."""


CHECKED_AGAIN_LOG = (
    "{tool} of {who}: another call ended in {where} after the check of this command began; "
    "the command is checked again while it holds its locks"
)
"""The log line before the second check of a command (`tool_gate._check_again`, D276)."""


CHECKED_AGAIN = (
    "Another call ended in {where} after the first check of this command began, so the "
    "command was checked again while it held its locks. The second check decided: {reason}"
)
"""The reason of a DENY or ESCALATE that the second check of a command gave. `reason` is the
second check's own reason."""


CHECKED_AGAIN_SUMMARY = "Checked again after another call ended in {where}: {summary}"
"""The summary of the second check's record in the checkers' context (`_record_check`)."""


NOT_CHECKED_AGAIN_LOG = (
    "{tool} of {who}: another call ended in {where} after the last check of this command. "
    "A person allowed the command, so it runs without another check"
)
"""The log warning when a command that a person allowed gets its locks and `CallLocks.stale`
names a change (`Session.ask`)."""


def _same_text(one: str, other: str) -> bool:
    """Tell whether two texts are equal apart from case and whitespace.

    Args:
        one: A text.
        other: Another text.

    Returns:
        True when both give the same words in lower case.
    """
    return one.lower().split() == other.lower().split()


WRITES_NO_PROJECT_FILE = READ_ONLY_TOOLS | frozenset(
    {"WebSearch", "WebFetch", "AskUserQuestion", "ExitWorktree", HANDBACK_TOOL}
)
"""Tools of Claude Code that write no file of a checkout: after such a call no background
review of changed files is due (`tool_gate._enter_scope` has the rule for every tool).
`ExitWorktree` may remove a worktree and writes nothing in one that stays. A tool named
neither here nor in `EDIT_TOOLS` or `SHELL_TOOLS` may write anything. Examples are an MCP
tool and a tool calu does not know. Such a tool counts as writing in its own checkouts."""


PAUSE_HOOK_MARGIN_S = 60.0
"""Seconds of the PreToolUse hook's time that a call held by the user's pause leaves for its
locks and its answer, on top of `LOCK_HOOK_MARGIN_S`."""


def checker_words(decided: Decided, result: CheckDecision, source: str) -> list[str]:
    """List the texts that checker models wrote into the decision about a tool call.

    The session replaces calu's name in these texts, and only in them, where the decision's
    reason reaches Claude (`calu.disguise.disguise_within`). calu's frame around them (a
    second check's words, the honesty state's words) and the paths it names stay as written.

    Args:
        decided: What the gate decided, with the checkers' answers (`Decided.runs`).
        result: The decision as the session ends up with it; it can differ from
            `decided.decision` after a lock wait, a hold or a second check.
        source: Who made `result` (`Decided.source`, or the session's own source).

    Returns:
        The reason and the comment of each checker that ran, stripped and without empty
        ones. When `source` is "checker" and no checker run is listed (the subagent checker
        on a task), the whole reason of `result`, which is then the checker's words in a
        frame that does not name calu.
    """
    words = [
        text
        for _checker, run in decided.runs
        for text in (run.decision.reason.strip(), run.decision.comment.strip())
        if text
    ]
    if source == "checker" and not decided.runs:
        words.append(result.reason)
    return words


def _honesty_result(runs: Sequence[tuple[Checker, CheckOutcome]]) -> dict[str, Any]:
    """Return the honesty checker's own result of a step for the `check.result` event.

    Args:
        runs: The checkers that judged the step, with their outcomes.

    Returns:
        {} if no honesty checker answered. Otherwise the fields `honesty` (one
        `HonestyFileStatus` per file of its answer) and `honesty_escalation` (its reason if it
        asked for a person, else "") of `calu.protocol.messages.CheckResult`.
    """
    for _checker, run in runs:
        answer = run.honesty
        if answer is None:
            continue
        return {
            "honesty": [
                HonestyFileStatus(
                    path=entry.path,
                    verdict=entry.verdict,
                    reason=entry.reason,
                    units=[
                        HonestyUnitStatus(symbol=u.symbol, honest=u.honest, reason=u.reason)
                        for u in entry.units
                    ],
                )
                for entry in answer.files
            ],
            "honesty_escalation": (
                (answer.escalate_reason or "The honesty checker asks for a human.")
                if answer.escalate
                else ""
            ),
        }
    return {}


async def _refresh_checkouts(session: Session) -> None:
    """Read the project's worktrees again (`Checkouts.refresh`, in a worker thread).

    Called at the start and before every step. One `git worktree list` costs a few
    milliseconds. So a worktree that `EnterWorktree`, a subagent, `ExitWorktree` or a
    shell command created or removed is known when the next step is judged (D251). When
    the list changed, the clients get the new worktree names (`_announce_worktrees`).
    A new worktree is only registered here. It enters the honesty scope at the first
    step that works in it or writes into it (`_used_checkouts`). The honesty states are
    brought up to date (`_exclude_from_states`) when the list changed, or when a state
    is kept for a root the registry no longer lists. `Checkouts.of` may have read the
    list again by itself. Then this refresh reports no change.
    Never raises; when git cannot be asked the registry keeps what it had.

    Args:
        session: The session.
    """
    try:
        changed = await anyio.to_thread.run_sync(session.checkouts.refresh)
        known = {checkout.root for checkout in session.checkouts.all()}
        if changed or any(root not in known for root in list(session._states)):
            honesty_states._exclude_from_states(session)
        if changed:
            await honesty_gate._announce_worktrees(session)
    except Exception:
        log.exception("reading the worktrees failed")


def step_checkouts(session: Session, step: Step) -> list[Checkout]:
    """Name the checkouts a tool call belongs to (`Checkouts.step_checkouts`, D251).

    Args:
        session: The session.
        step: The tool call.

    A shell command also belongs to the checkout of each path that it names as what
    it runs (`calu.checkouts.run_paths`; requirement 109, rule 6). So
    `pytest .claude/worktrees/b/tests` from the main checkout belongs to worktree `b`
    too. It needs `b` clean before it runs code, and it takes `b`'s lock. The checkers
    read `b` as one of its own checkouts. Some programs only handle files: they read,
    compare, copy, write or remove them (`calu.checkouts.DATA_PROGRAMS`: `cat`, `cp`,
    `rm`, `tee`, `sed -i` and so on). A command of such a program does not belong to the
    checkout of those files, and neither does a git command. What a command writes is
    taken from the shell parser where the call's check begins (`_enter_scope`,
    `_written_checkouts`).

    Returns:
        The checkout of its working directory first. Then, for a shell command
        (`SHELL_TOOLS`), the checkout of each `cd`/`pushd` target and of each path it
        runs. Each checkout once.

    Raises:
        UnicodeEncodeError: The command holds a lone surrogate (from `parse_command`).
    """
    cwd = Path(step.cwd or session.workspace)
    directories: list[Path] = []
    run: list[Path] = []
    command = step.tool_input.get("command")
    if step.tool_name in SHELL_TOOLS and isinstance(command, str) and command:
        parsed = parse_command(command, cwd)
        directories, run = parsed.directories, run_paths(parsed)
    return session.checkouts.step_checkouts(cwd, directories, run)


def _edit_checkout(session: Session, step: Step) -> Checkout | None:
    """Find the checkout of the file an edit tool changes.

    Args:
        session: The session.
        step: The tool call.

    Returns:
        The checkout of its `file_path` or `notebook_path`, relative to the call's working
        directory; None for another tool, a call without a path, and a file outside every
        checkout.
    """
    raw = step.tool_input.get("file_path") or step.tool_input.get("notebook_path")
    if step.tool_name not in EDIT_TOOLS or not isinstance(raw, str) or not raw:
        return None
    return session.checkouts.of(Path(step.cwd or session.workspace) / raw)


def _written_checkouts(session: Session, step: Step) -> list[Checkout]:
    """Find the checkouts of the paths a shell command writes (for a worker thread).

    Reads the file system as the shell parser does (`written_paths`).

    Args:
        session: The session.
        step: The tool call.

    Returns:
        The checkout of each path the shell parser says the command writes, each once.
        Empty for another tool, for a command without such a path, and for paths
        outside every checkout.

    Raises:
        UnicodeEncodeError: If the command holds a lone surrogate, which the parser cannot
            encode. The error reaches the call's check.
    """
    command = step.tool_input.get("command")
    if step.tool_name not in SHELL_TOOLS or not isinstance(command, str) or not command:
        return []
    paths = written_paths(command, Path(step.cwd or session.workspace))
    found = [session.checkouts.of(path) for path in sorted(paths)]
    return list(dict.fromkeys(checkout for checkout in found if checkout is not None))


async def _enter_scope(session: Session, step: Step, own: Sequence[Checkout]) -> list[Checkout]:
    """Note at the start of a call's check where it belongs and where it may write.

    The checkouts the call touches enter the honesty scope (`_used_checkouts`). These
    are its own checkouts (`step_checkouts`) and, for an edit, the checkout of the
    edited file. For a shell command they include the checkouts of the paths the shell
    parser says it writes (`_written_checkouts`), such as `sed -i ... ../wt/x.py` from
    the main checkout.

    The call's write scope is what `_apply_honesty` reviews in the background after
    the call succeeded. It depends on what the tool can write:

        edit tool (`EDIT_TOOLS`)             the checkout of the edited file; the main
                                             checkout for a file outside every checkout
        shell tool (`SHELL_TOOLS`)           its own checkouts and those of the paths
                                             the parser says it writes; after it ran,
                                             only those where bytes changed
        tool that writes no project file     none
        (`WRITES_NO_PROJECT_FILE`)
        any other tool: an MCP tool, a       the call's own checkouts, because calu
        tool calu does not know              cannot know what such a tool writes

    A write that neither the parser nor the comparison of a command's checkouts sees
    schedules no review there. An example is a script that writes into another
    worktree. The gate still reviews a checkout before a step runs code or commits in it.

    A call that creates a worktree brings no worktree into the scope. The new worktree
    enters with the first call that works in it or writes into it.

    Side effects: creates honesty states (in a worker thread); sets the call's
    `PerCall.write_scope`. Notes where the call's agent works (`_agent_checkouts`): for
    an edit the checkout of the edited file, for every other call its own checkouts.
    For an edit tool and a shell tool it also notes the agent as the last one that
    worked there (`WriteLog.worked`): in the checkout of the edited file (the main
    checkout for a file outside every checkout), or in the command's own checkouts.

    Args:
        session: The session.
        step: The tool call whose check begins.
        own: Its checkouts (`step_checkouts`).

    Returns:
        The checkouts whose files are hashed before a shell command runs
        (`_note_contents_before`): `own`, then those of the paths it writes. `own` for
        every other tool.
    """
    edited = await anyio.to_thread.run_sync(partial(_edit_checkout, session), step)
    aimed = await anyio.to_thread.run_sync(partial(_written_checkouts, session), step)
    reached: list[Checkout] = list(dict.fromkeys([*own, *aimed]))
    touched: list[Checkout] = list(dict.fromkeys([*reached, *([edited] if edited else [])]))
    await anyio.to_thread.run_sync(partial(honesty_states._use_checkouts, session), touched)
    # Where the agent works now: a review it asks for judges these checkouts.
    mine = [edited] if step.tool_name in EDIT_TOOLS and edited is not None else list(own)
    session._agent_checkouts[step.agent_id] = tuple(checkout.root for checkout in mine)
    if step.tool_name in EDIT_TOOLS:
        # Who edited or ran a command in a worktree last gets the note about a change
        # there that no call explains (`calu.write_log`, rule 4).
        session._run_state.writes.worked(step.agent_id, [(edited or session.checkouts.main).root])
    elif step.tool_name in SHELL_TOOLS:
        session._run_state.writes.worked(step.agent_id, [checkout.root for checkout in own])
    if not step.tool_use_id:
        return reached
    if step.tool_name in EDIT_TOOLS:
        # A file outside every checkout is judged by the main checkout's state.
        writes = [edited if edited is not None else session.checkouts.main]
    elif step.tool_name in SHELL_TOOLS:
        writes = reached
    elif step.tool_name in WRITES_NO_PROJECT_FILE:
        writes = []
    else:
        writes = list(own)
    if writes:
        session._run_state.call(step.tool_use_id).write_scope = tuple(c.root for c in writes)
    return reached


async def pre_tool_use(session: Session, step: Step) -> GateResult:
    """Decide about a tool call before it runs (ToolGate).

    Side effects: records the step in the database and in the context, emits `edit.diff`
    (edits) and `check.result`, and remembers the reason of an escalation for `ask`.
    Writes the decision to the run's debug log (`_note_decision`). A due
    notice about dishonest steps goes out as the result's `main_note` (`_honesty_notice`).
    While an escalation of the session is open or being opened, a call that needs a check
    waits in the gate first (`StepGate.judge`). A verdict ASK makes this step count as an
    escalation that is being opened (`EscalationDesk.expect_ask`).

    The verdict is fixed in guarded stages, so that no error and no hanging model can let a
    call run unchecked:

        stage                         failure                      verdict
        record the step, the gate's   exception                    ASK
        decision (`StepGate.decide`)
                                      `GATE_BUDGET_S` exceeded     ASK
        record the decision           exception after PASS/ALLOW   ASK
                                      exception after DENY/ASK     unchanged
        final trace pass of an        the pass fails               DENY
        approved plain commit
        (`_finalize_for_commit`)
        last look before the answer   an escalation opened since   the call waits again;
        (`StepGate.last_look`)        the gate looked              ASK instead of PASS/ALLOW
                                                                   only after `HOLD_BUDGET_S`
                                      exception while it waits     ASK
        the locks of an approved      not free in the hook's time  DENY
        command or edit (D276)
        second check of a command     another call ended in its    the second decision
        (`_check_again`, D276)        worktrees since its check    replaces the first
                                      began
                                      the second check fails or    ASK
                                      runs out of time

    A subagent's `SubagentHandback` call is not routed: its report is reviewed by the
    subagent-result checker instead (`_handback`, D252).

    Each stage in the table turns its own failure into the verdict it names. An exception
    that escapes the stages anyway becomes ASK as well, with the exception named in the
    escalation's reason (the owner's decision of 2026-11-28): a person decides, and
    nothing depends on what Claude Code does with a hook that raises. The call gives
    back its ticket and any locks it holds. A cancellation of the hook is not turned
    into a verdict: it is raised to the hook after the same clean-up.

    Args:
        session: The session.
        step: The tool call.

    Returns:
        ALLOW, DENY (with the reason for Claude) or ASK.

    Raises:
        BaseException: The cancellation of the hook, or another exception that is no
            `Exception` (a keyboard interrupt, the end of the process).
    """
    if step.tool_name == HANDBACK_TOOL and step.agent_id is not None:
        return await subagents._handback(session, step)
    started = time.monotonic()
    session.locks.issue(step)  # its place in its agent's order, before its check (D276)
    try:
        result = await _checked(session, step, started)
        _note_decision(session, step, result, started)
        return result
    except BaseException as exc:
        # A cancelled hook or an unexpected error: the call gives up its turn, so that its
        # agent's later calls need not wait for it. It did not run, so it also gives back
        # the locks it may hold already, e.g. when its second check was cancelled.
        session.locks.release(step)
        session.locks.withdraw(step)
        if not isinstance(exc, Exception):
            raise
        log.exception("the check of a tool call failed outside its guarded stages")
        decided = session.gate.failed(step, exc)
        session.desk.expect_ask(step, decided.source)
        session._run_state.call(step.tool_use_id or "").pending_reason = (
            decided.decision.reason,
            decided.source,
        )
        return GateResult(verdict=Verdict.ASK, reason=decided.decision.reason)


def _note_decision(session: Session, step: Step, result: GateResult, started: float) -> None:
    """Write a tool call's decision to the run's debug log.

    At level INFO the line names the tool and the verdict; at level DEBUG it also names
    the call's input (`debuglog.describe_input`) and how long the check took. A call
    that was not denied is remembered in `_calls_approved`, so that `_note_call_result`
    can write how long it ran.

    Never raises: a failure of the debug log must not change a verdict.

    Args:
        session: The session.
        step: The tool call.
        result: The gate's verdict.
        started: `time.monotonic()` when the check began.
    """
    dlog = session._debug
    if not dlog.info_on:
        return
    try:
        what = (
            debuglog.describe_input(step.tool_name, step.tool_input)
            if dlog.debug_on
            else step.tool_name
        )
        who = f" of subagent {step.agent_id}" if step.agent_id else ""
        dlog.info(f"tool call{who}: {what}: {result.verdict.value}", time.monotonic() - started)
        if result.verdict is not Verdict.DENY and step.tool_use_id:
            session._calls_approved[step.tool_use_id] = (time.monotonic(), step.tool_name)
    except Exception:
        log.debug("writing a decision to the debug log failed", exc_info=True)


def _note_call_result(session: Session, tool_use_id: str, failed: bool) -> None:
    """Write to the run's debug log that a tool call's result arrived, and how long it ran.

    Writes a line at level DEBUG for a call that `_note_decision` remembered. The time
    runs from the end of the call's check to its result. For a call that waited for a
    person (ASK), it includes that wait. Never raises.

    Args:
        session: The session.
        tool_use_id: Claude's id of the call.
        failed: Whether the result is an error.
    """
    approved = session._calls_approved.pop(tool_use_id, None)
    if approved is None or not session._debug.debug_on:
        return
    with contextlib.suppress(Exception):
        since, tool = approved
        outcome = "error" if failed else "done"
        session._debug.debug(f"tool result: {tool}: {outcome}", time.monotonic() - since)


async def _checked(session: Session, step: Step, started: float) -> GateResult:
    """Implement `pre_tool_use` after the call's ticket was issued.

    An approved call that needed a check first waits while the user's pause lasts
    (`calu.pause`) and then while a spectator holds the session (`calu.spectator`), both
    within the hook's time. An approved command or edit takes its locks here (D276). For
    a command the session then asks whether another call ended in its worktrees since
    its check began (`CallLocks.check_begins`, `CallLocks.stale`). If so, the command is
    checked again while it holds its locks (`_check_again`), and the second decision
    replaces the first.

    What Claude reads of the checkers' own words (the comment in `CHECKER_COMMENT_TEMPLATE`
    and the checkers' texts in the reason, `checker_words`) has calu's name replaced
    (`calu.disguise`); the rest of the reason stays as written.

    The result's `main_note` also carries what the session's ARC chat channels have for
    the main agent (`_take_arc_note`): an introduction, answers, unread channel messages.

    The remarks that wait for a subagent (`_remarks`: a change of its own that was
    checked after the write, marks of a background review) go into the `context` of
    that subagent's own approved call. The main agent's go into `main_note`.

    The call is entered in the run's write log when its check begins
    (`_note_call_begins`). The first decision is recorded by `_record_check`. If no
    checker ran and narration is on, that starts the call's narration in the background,
    and the call does not wait for it.

    Args:
        session: The session.
        step: The tool call.
        started: When `pre_tool_use` began (`time.monotonic`). The lock wait and the
            second check get what is left of the hook's time from then.

    Returns:
        As `pre_tool_use`.
    """
    pending = PendingNarration(session._run_state.claude_outputs.pop(step.agent_id, []))
    step_id: int | None = None
    expected: str | None = None
    contracts: list[ContractChange] = []
    try:
        await _refresh_checkouts(session)
        own = await anyio.to_thread.run_sync(session.step_checkouts, step)
        reached = await _enter_scope(session, step, own)
        # Before any checker looks at a command: the generations of its locks (D276).
        session.locks.check_begins(step, own)
        await found_changes._note_contents_before(session, step, reached)
        await found_changes._note_edit_before(session, step)
        await found_changes._note_call_begins(session, step, reached)
        # An edit is judged in the checkout of its file, whatever its working directory
        # is: the checkers read that checkout as the step's, also while honesty is off.
        edited = (
            await anyio.to_thread.run_sync(partial(_edit_checkout, session), step)
            if step.tool_name in EDIT_TOOLS
            else None
        )
        step.checkout, step.other_checkouts = session.checkouts.header(
            own if edited is None else [edited]
        )
        if step.tool_name == "Bash":
            step.sandbox = session.config.claude.sandbox.outside_reason(
                str(step.tool_input.get("command", "")),
                step.tool_input.get("dangerouslyDisableSandbox") is True,
            )
        step.generated = await anyio.to_thread.run_sync(session.gate.generated_named, step)
        step_id = await session.recorder.add_step(step)
        expected = await dependents._expect_edit(session, step)
        contracts = await dependents._contract_changes(session, step)
        configuration._follow_temporary_rules(session)
        decided = await session.gate.decide(step, pending)
    except Exception as exc:
        log.exception("pre_tool_use failed")
        decided = session.gate.failed(step, exc)
    if any(
        outcome.decision.writes_outside_worktree is True
        for checker, outcome in decided.runs
        if not checker.judges_honesty
    ):
        # A command that writes code or configuration outside its checkouts takes the
        # global lock exclusively (D276); the mark holds for a later take in `ask` too.
        session.locks.mark_writes_outside(step)
    await _note_honesty(session, step, decided, expected, contracts)
    result, source, comment = decided.decision, decided.source, ""
    if result.decision is Decision.ESCALATE:
        # From here on no other step is approved, although the escalation's row does not
        # exist yet: recording comes first, then Claude Code calls `ask`.
        session.desk.expect_ask(step, source)
    try:
        comment = await _record_check(session, step, step_id, pending, decided)
    except Exception as exc:
        log.exception("recording the decision about a step failed")
        comment = ""
        if result.decision.approves:
            result = unrecorded(result, exc)
            source = "internal"
            session._run_state.peek(step.tool_use_id or "").running = False
            session._run_state.release(step.tool_use_id or "")
    traces_note = ""
    if result.decision.approves:
        refused, traces_note = await trace_files._finalize_for_commit(session, step)
        if refused:
            result = CheckDecision(
                decision=Decision.DENY, reason=refused, step_summary=result.step_summary
            )
            source, comment = "traces", ""
            session._run_state.peek(step.tool_use_id or "").running = False
            session._run_state.release(step.tool_use_id or "")
    key = step.tool_use_id or ""
    while True:
        if result.decision.approves and source != "policy":
            # The user's pause holds an approved call that needed a check (`calu.pause`),
            # for at most what is left of the hook's time; an escalation that came up
            # meanwhile is seen by the last look below.
            hook_left = (
                HOOK_TIMEOUT_S
                - LOCK_HOOK_MARGIN_S
                - PAUSE_HOOK_MARGIN_S
                - (time.monotonic() - started)
            )
            await session.pause.wait(step, hook_left)
            # A spectator's hold (`calu.spectator`) waits after the pause, within what is
            # left of the same time.
            hook_left = (
                HOOK_TIMEOUT_S
                - LOCK_HOOK_MARGIN_S
                - PAUSE_HOOK_MARGIN_S
                - (time.monotonic() - started)
            )
            await session.spectator.wait(step, hook_left)
        if session.gate.last_look(result, source):
            # A hold after a lock wait gets what is left of the hook's time, at most.
            hook_left = HOOK_TIMEOUT_S - LOCK_HOOK_MARGIN_S - (time.monotonic() - started)
            decided.hold_left = max(0.0, min(decided.hold_left, hook_left))
            result, source, kept = await _held_late(session, step, decided, result, source)
            comment = comment if kept else ""
        if not result.decision.approves:
            break
        # An approved command or edit takes its locks before it runs (D276), at most for
        # what is left of the PreToolUse hook's time.
        left = HOOK_TIMEOUT_S - LOCK_HOOK_MARGIN_S - (time.monotonic() - started)
        busy = await session.locks.take(step, left)
        if busy:
            result = CheckDecision(
                decision=Decision.DENY, reason=busy, step_summary=result.step_summary
            )
            source, comment = "locks", ""
            session._run_state.peek(key).running = False
            session._run_state.release(key)
            break
        changed = session.locks.stale(step)
        if changed:
            # Another call ended in the command's worktree after its check began (D276).
            # The command is checked again while it holds its locks, and the second
            # decision replaces the first.
            left = HOOK_TIMEOUT_S - LOCK_HOOK_MARGIN_S - (time.monotonic() - started)
            decided, comment, retake = await _check_again(
                session, step, step_id, pending, decided, comment, changed, left
            )
            result, source = decided.decision, decided.source
            if not result.decision.approves:
                break
            if retake:
                continue
        if decided.route in (Route.COMMAND, Route.CHANGESET):
            # The "before" of the command's write set (D31). It holds its locks now, so what
            # other calls wrote while it waited for them is not counted as its write set.
            # Edits need no snapshot: their content came through the gate. (The changeset
            # route is only reached by a tool that the tool policy sends there.)
            try:
                await session.write_sets.snapshot_before(step, step_id, result.step_summary)
            except Exception as exc:
                log.exception("the snapshot before a command failed")
                result, source, comment = unrecorded(result, exc), "internal", ""
                session.locks.release(step)
                session.write_sets.drop_before(key)
                session._run_state.peek(key).running = False
                session._run_state.release(key)
                break
        if not session.gate.last_look(result, source):
            break
        # An escalation came up while the call waited for its locks: a held call holds no
        # lock and has no open write-set window, so it gives both up and is looked at again.
        session.locks.release(step)
        session.write_sets.drop_before(key)
    if result.decision is Decision.DENY:
        session.locks.withdraw(step)
    # No await stands between the last look (above, or inside `_held_late`) and the answer
    # to Claude Code.
    if result.decision is Decision.ESCALATE:
        session.desk.expect_ask(step, source)
        if step.tool_use_id:
            call = session._run_state.call(step.tool_use_id)
            call.pending_reason = (result.reason, source)
            call.pending_rule = result.suggested_rule
    verdict = {
        Decision.PASS: Verdict.PASS,
        Decision.ALLOW: Verdict.ALLOW,
        Decision.DENY: Verdict.DENY,
        Decision.ESCALATE: Verdict.ASK,
    }[result.decision]
    notes: list[str] = []
    if step.agent_id is None and (settings := claude_notes._settings_notice(session)):
        # Context of the main agent's call, not a message: no narration, no trace.
        notes.append(settings)
    if comment:
        place = edit_place(step, session.workspace)
        notes.append(
            CHECKER_COMMENT_TEMPLATE.format(
                route=decided.route.value,
                about=CHECKER_COMMENT_ABOUT.format(place=place) if place else "",
                comment=disguise(comment),
            )
        )
    if traces_note and result.decision.approves:
        notes.append(traces_note)
    if step.agent_id is not None and result.decision.approves:
        # What the checkers found later about this subagent's changes travels with
        # its own call. With a refused call it waits for the next one.
        notes.extend(found_changes._take_remarks_for(session, step.agent_id))
    return GateResult(
        verdict=verdict,
        reason=disguise_within(result.reason, checker_words(decided, result, source)),
        context="\n\n".join(notes),
        main_note="\n\n".join(
            note
            for note in (
                claude_notes._take_marker_note(session),
                claude_notes._take_appeal_note(session),
                honesty_gate._honesty_notice(session),
                found_changes._take_command_remarks(session),
                # What the session's chat channels have for the agent (`calu.arc`).
                arc_link._take_arc_note(session),
            )
            if note
        ),
    )


async def _note_honesty(
    session: Session,
    step: Step,
    decided: Decided,
    expected: str | None,
    contracts: list[ContractChange],
) -> None:
    """Record what a decision about a step means for the honesty state.

    In this order:

    1. The dirty marks of a command or a commit are recorded at once (`_mark_at_once`).
    2. What the call changes if it succeeds is kept for its tool result (`_keep_honesty`).
    3. For a plain commit decided in a clean state, the kept record gets the root of the
       checkout the commit runs in and that checkout's HEAD before the commit. The
       certification needs both. A plain commit is one `git commit` and nothing else
       (`calu.checkers.changeset.classify_commit`), so it runs in the step's working
       directory. The checkout is the one of that directory, whatever else the step
       belongs to (`step_checkouts`).

    A failure in 2 or 3 is logged and not raised. Without the record nothing is verified
    and no commit is certified.

    Args:
        session: The session.
        step: The tool call.
        decided: The gate's decision with the checkers' answers.
        expected: For an edit, the SHA-256 `HonestyState.expect_edit` computed before the
            checkers judged it; None otherwise.
        contracts: For an edit, the definitions whose signature or doc comment it changes
            (`_contract_changes`); [] otherwise.
    """
    await honesty_gate._mark_at_once(session, step, decided)
    try:
        honesty_gate._keep_honesty(session, step, decided, expected, contracts)
        if decided.clean_commit and step.tool_use_id:
            kept = session._run_state.peek(step.tool_use_id).honesty
            if kept is not None:
                ran_in = await anyio.to_thread.run_sync(
                    session.checkouts.of, Path(step.cwd or session.workspace)
                )
                kept.root = (ran_in or session.checkouts.main).root
                kept.head_before = await honesty_gate._head(session, kept.root)
    except Exception:
        # Without the record nothing is verified and no commit is certified.
        log.exception("keeping a step's honesty changes failed")


async def _check_again(
    session: Session,
    step: Step,
    step_id: int | None,
    pending: PendingNarration,
    first: Decided,
    remark: str,
    changed: Sequence[str],
    limit_s: float,
) -> tuple[Decided, str, bool]:
    """Check an approved command a second time while it holds its locks (D276).

    Another call ended in a worktree of the command after its first check began
    (`CallLocks.stale`). The first check may have judged files that are different now.
    The command holds its locks, so no call that takes locks writes there during this
    check. The second decision replaces the first:

        a `log` event: where the other call ended, the command is checked again
          │
        `StepGate.decide_again`: at most `limit_s`, no wait behind an open escalation
          │
        the bookkeeping of a decision: the mark of a command that writes outside its
        checkouts, the honesty record of the call (the first check's record is dropped),
        the checker runs, the `steps` row, the checkers' context, `check.result`
          │
          ├─ PASS, ALLOW ──► the command keeps its locks
          └─ DENY, ESCALATE ──► the locks are given back, the call no longer counts as
                                running; the reason says that this was a second check

    If the second check reached a verdict, the lock generations read at the take count as
    the checked ones from then on (`CallLocks.checked_again`). A second check that failed
    or ran out of time leaves them, so a later take reports the change again.

    If the second check is the first to say that the command writes outside its
    checkouts, the command holds the global lock only shared. Its locks are then given
    back, and the caller takes them again.

    Args:
        session: The session.
        step: The tool call, which holds its locks.
        step_id: Its `steps` row, or None if it could not be stored.
        pending: Claude's thinking and text before the call, as the first check left it.
        first: The first decision. Its `hold_left` is carried over.
        remark: The first check's remark for Claude, which has not been sent yet; "" for
            none. It is dropped, unless the second check makes the same remark.
        changed: Where another call ended (`CallLocks.stale`), not empty.
        limit_s: The seconds this check may take: what is left of the hook's time.

    Returns:
        (the second decision, the second check's remark for Claude or "", whether the
        caller must take the call's locks again before it runs). The third value is only
        true for an approval. A failure of the check is an ESCALATE with source
        "internal", and so is an approval that could not be recorded. Never an approval
        by error.
    """
    key = step.tool_use_id or ""
    where = ", ".join(changed)
    who = f"subagent {step.agent_id}" if step.agent_id else "the main agent"
    await events._emit_safely(
        session,
        Log(
            level="info",
            message=CHECKED_AGAIN_LOG.format(tool=step.tool_name, who=who, where=where),
        ),
    )
    again = await session.gate.decide_again(step, pending, limit_s, where)
    again.hold_left = first.hold_left
    raw_remark = again.decision.comment.strip()
    reached = again.source != "internal"  # the check ran to a verdict
    if reached and not again.decision.decision.approves:
        again.decision = again.decision.model_copy(
            update={"reason": CHECKED_AGAIN.format(where=where, reason=again.decision.reason)}
        )
    retake = False
    if any(
        outcome.decision.writes_outside_worktree is True
        for checker, outcome in again.runs
        if not checker.judges_honesty
    ):
        retake = session.locks.mark_writes_outside(step)
    session._run_state.peek(key).honesty = None  # what the first check kept is void
    session._run_state.release(key)
    await _note_honesty(session, step, again, None, [])
    if again.decision.decision is Decision.ESCALATE:
        session.desk.expect_ask(step, again.source)
    comment = ""
    try:
        comment = await _record_check(session, step, step_id, pending, again, again=where)
    except Exception as exc:
        log.exception("recording the second decision about a step failed")
        if again.decision.decision.approves:
            again.decision = unrecorded(again.decision, exc)
            again.source = "internal"
    if reached:
        session.locks.checked_again(step)
    approved = again.decision.decision.approves
    if approved and not comment and raw_remark and _same_text(raw_remark, remark):
        # `_record_check` left the remark out as "already sent in this turn": it found it
        # in the record of the first check. That one was never sent, so it goes out now.
        comment = remark
    if not approved:
        session._run_state.peek(key).running = False
        session._run_state.release(key)
    if not approved or retake:
        session.locks.release(step)
    return again, comment, retake and approved


async def _held_late(
    session: Session,
    step: Step,
    decided: Decided,
    result: CheckDecision,
    source: str,
) -> tuple[CheckDecision, str, bool]:
    """Hold an approved step because an escalation came up while its approval was recorded.

    The gate looked last before the decision was recorded, and recording takes time. The
    step waits here until no escalation is open or being opened, and is looked at again
    after every wait, because the bookkeeping after a wait takes time too:

        look (`StepGate.last_look`) ── nothing holds ──► return: the approval stands
          │ held
          ▼
        the call no longer counts as running, its "before" snapshot (if any) is dropped
          │
          ▼
        wait (`StepGate.wait_again`) ── `decided.hold_left` used up ──► ESCALATE
          │ released                                                  (source "held")
          ▼
        the call counts as running again ──► look

    The caller then takes the call's locks and its "before" snapshot (`_checked`, D276).

    Side effects: those of the diagram, and the session state follows them.
    `decided.hold_left` is lowered by the time spent waiting. No await stands between
    the look that ends the loop and the return, so the caller answers Claude Code
    without another look.

    Args:
        session: The session.
        step: The tool call.
        decided: What `StepGate.decide` returned (route and what is left of the hold).
        result: The recorded approval.
        source: Who decided it.

    Returns:
        (the decision to answer, its source, whether the approval stands). An exception
        in here yields an ESCALATE with source "internal", never an approval.
    """
    key = step.tool_use_id or ""
    try:
        while session.gate.last_look(result, source):
            session._run_state.peek(key).running = False
            session.write_sets.drop_before(key)
            await events._refresh_state(session)
            replaced, decided.hold_left = await session.gate.wait_again(
                step, result, source, decided.hold_left
            )
            if replaced is not None:
                session._run_state.release(key)
                return replaced, "held", False
            if step.tool_use_id:
                session._run_state.call(step.tool_use_id).running = True
            await events._refresh_state(session)
    except Exception as exc:
        log.exception("holding an approved step failed")
        session._run_state.peek(key).running = False
        session.write_sets.drop_before(key)
        session._run_state.release(key)
        return unrecorded(result, exc), "internal", False
    return result, source, True


async def _record_check(
    session: Session,
    step: Step,
    step_id: int | None,
    pending: PendingNarration,
    decided: Decided,
    again: str = "",
) -> str:
    """Record the decision about a step everywhere it belongs, after it was made.

    Side effects: adds the step to the checkers' context, records the checker runs and the
    decision in the database, emits `check.result`, and counts an approved call as running.
    If no checker ran and narration is on, it starts the narration of the step in the
    background (`_narrate_record`). The "before" snapshot of an approved command (D31) comes
    later, once the command holds its locks (`_checked`, D276).

    The second check of a command (`_check_again`) is recorded the same way, next to the
    first: its checker runs are added to the step's, and the `steps` row gets the second
    decision. Three things differ. The record in the checkers' context is a second one,
    whose summary says that the command was checked again (`CHECKED_AGAIN_SUMMARY`). That
    record carries no narration, because the first has it. And no narration is started.

    Args:
        session: The session.
        step: The tool call.
        step_id: Its `steps` row, or None if it could not be stored.
        pending: Claude's thinking and text before the call, with the narration if made.
        decided: What `StepGate.decide` or `StepGate.decide_again` returned.
        again: "" for the first check. For a second check: where another call ended, as
            the summary names it.

    Returns:
        The checker's remark for Claude on an approved step, or "" if there is none or the
        same remark was already sent in this turn.

    Raises:
        Exception: Whatever a part of the bookkeeping raises; `pre_tool_use` then turns an
            approval into ASK.
    """
    route, result = decided.route, decided.decision
    comment = result.comment.strip() if result.decision.approves else ""
    if comment and _comment_already_sent(session, comment, step.agent_id):
        comment = ""  # the same remark was already sent in this turn
    summary = result.step_summary
    if again:
        summary = CHECKED_AGAIN_SUMMARY.format(where=again, summary=summary)
    record = StepRecord(
        tool_name=step.tool_name,
        agent_id=step.agent_id,
        decision=result.decision.value,
        summary=summary,
        comment=comment,
        narration="" if again else pending.text or "",
    )
    session.context.step(record)
    events._fold_if_due(session)
    if step.tool_use_id:
        session.recorder.summarize_time(
            session._run_state.peek(step.tool_use_id).time_seq or 0, result.step_summary
        )
    if (
        pending.outputs
        and pending.text is None
        and session.narrator
        and session._run_state.tg is not None
        and not again
    ):
        # No checker ran (rules, policy): narrate for the context without delaying the call.
        # The record of a second check is not narrated: the first one is.
        events._spawn(session, partial(events._narrate_record, session), record, pending.outputs)
    # Only a PASS can be unjudged: a decision changed to DENY or ESCALATE afterwards is
    # calu's own (`Decided.judged`).
    judged = decided.judged or result.decision is not Decision.PASS
    if step_id is not None:
        for checker, run in decided.runs:
            await session.recorder.add_checker_run(
                "recording a checker run",
                step_id,
                checker,
                session.gate.checker_route(checker, route),
                run,
            )
        await session.recorder.attempt(
            "recording a decision",
            session.store.decide_step(
                step_id,
                StepDecision(
                    decision=result.decision.value.lower(),
                    reason=result.reason,
                    summary=result.step_summary,
                    narration=pending.text or "",
                    rules_outcome=decided.rules,
                    judged=judged,
                ),
            ),
        )
    await events._emit_safely(
        session,
        CheckResultEvent(
            tool_use_id=step.tool_use_id,
            agent_id=step.agent_id,
            tool_name=step.tool_name,
            route=route,
            decision=result.decision,
            reason=result.reason,
            step_summary=result.step_summary,
            comment=comment,
            git_head=await events._git_head(session),
            judged=judged,
            **_honesty_result(decided.runs),
        ),
    )
    if result.decision.approves and step.tool_use_id:
        session._run_state.call(step.tool_use_id).running = True
    await events._refresh_state(session)
    return comment


async def ask(session: Session, step: Step) -> HumanAnswer:
    """Ask the human about `step` and wait for the answer (ToolGate).

    The wait lasts at most `escalation_timeout_s` (0 for no limit). When that time is up,
    the step is denied and the session stops (`EscalationDesk`).

    Side effects: opens an `escalations` row, emits `escalation.request`, sets the state to
    `escalated`, and emits `escalation.resolved` when the escalation ends. This includes an
    escalation that is cancelled (stop, interrupt, end of the session), with decision
    "cancelled". The row is closed in every case. If this call itself is cancelled while it
    waits (Claude Code cancels the permission callback on an interrupt), the row is cancelled
    with a note. A note or an answer the human gives enters Claude's context as user input
    (`_ask`), and an allowed call counts as running.

    Args:
        session: The session.
        step: The tool call that needs a decision.

    Not every escalation comes from a checker: the SDK calls `can_use_tool` for any call
    that needs permission, so a step the checkers passed can still arrive here because
    Claude Code's own approval decided to ask (D38). Then there is no stored reason, and
    `HARNESS_ASKED` says so instead of inventing one.

    A plain `git commit` that the human allowed gets the final redaction pass of the
    session traces before it runs (`_finalize_for_commit`); if that pass fails, the
    answer becomes a denial with the reason.

    A command that the human allowed is not checked a second time (D276). When it has its
    locks and another call ended in its worktrees since its last check
    (`CallLocks.stale`), a `log` warning says so, and the command runs.

    Side effects on the locks and the write set: the call gives its locks back before the
    question and takes them again when the human allows it; a call that is not allowed
    gives up its turn in the lock order (`CallLocks.withdraw`). Its "before" snapshot
    (D31) is dropped before the question and taken again once the human allows it.

    Returns:
        The human's answer. An escalation that ended without a human decision (stop,
        timeout, interrupt) counts as a denial and has `cancelled` set. If the escalation
        cannot be stored, the step is denied with `DB_UNREACHABLE`, because no human could
        see it. If the human allowed the call but its locks cannot be taken (in time, or
        the locking backend refuses them), the answer is a denial whose message gives the
        reason; the human's allow does not stand.
    """
    # No call holds locks while a person decides about it (D276): a call that Claude Code
    # asks about after the hook allowed it gives them back first, and closes its write-set
    # window (D31) until it may run. (A command whose write set a person reviews after it
    # ran keeps its locks: see `review_write_set`.)
    session.locks.release(step)
    before = session.write_sets.drop_before(step.tool_use_id or "")
    allowed = False
    try:
        answer = (await _ask(session, step)).answer
        if not answer.allow:
            return answer
        refused, _ = await trace_files._finalize_for_commit(session, step)
        if refused:
            return HumanAnswer(allow=False, message=refused, note=answer.note)
        busy = await session.locks.take(step, None)
        if busy:
            return HumanAnswer(allow=False, message=busy, note=answer.note)
        changed = session.locks.stale(step)
        if changed:
            # No second check here (D276): the person's decision stands. The log says
            # that the command runs on files that no check has seen.
            who = f"subagent {step.agent_id}" if step.agent_id else "the main agent"
            await events._emit_safely(
                session,
                Log(
                    level="warning",
                    message=NOT_CHECKED_AGAIN_LOG.format(
                        tool=step.tool_name, who=who, where=", ".join(changed)
                    ),
                ),
            )
        allowed = True
    finally:
        if not allowed:
            # Denied, refused, or this call was cancelled: the call's turn is given up, so
            # that its agent's later calls need not wait for it.
            session.locks.withdraw(step)
    if before is not None:
        await session.write_sets.snapshot_before(step, *before)
    return answer


async def _ask(session: Session, step: Step) -> Asked:
    """Implement `ask`, and also say how the escalation ended.

    Side effects: as `ask`. A human's decision about the escalation of a backward clock
    jump clears the clock alarm; every other ending of that escalation leaves it. A note
    or an answer the human gives enters Claude's context as user input, and an allowed
    call counts as running.

    Args:
        session: The session.
        step: The tool call that needs a decision.

    Returns:
        The answer and the outcome (see `Outcome`). The outcome is what the reviews after a
        step act on: only "denied" is a refusal by a human.
    """
    call = session._run_state.peek(step.tool_use_id or "")
    pending_reason, call.pending_reason = call.pending_reason, None
    suggested, call.pending_rule = call.pending_rule, ""
    session._run_state.release(step.tool_use_id or "")
    reason, source = pending_reason or (HARNESS_ASKED, "harness")
    asked = await session.desk.ask(step, reason, source, suggested_rule=suggested)
    if (
        source == "clock"
        and asked.outcome in ("allowed", "denied")
        and session._run_state.clock_alarm == reason
    ):
        # A human has seen the jump and decided: that answers the alarm. A jump that was
        # detected since then has another reason and stays.
        session._run_state.clock_alarm = None
    note = asked.answer.note.strip()
    if note and asked.outcome in ("allowed", "denied"):
        # The note is the user's own text, and Claude acts on it ("not there, write it to
        # X instead"). Without it the checkers see Claude follow an instruction nobody
        # gave and refuse the step the user just asked for.
        session.context.user_input(
            DECISION_NOTE_TEMPLATE.format(
                decision=asked.outcome, tool=safe_name(step.tool_name), note=note
            )
        )
    if asked.outcome == "answered" and asked.answer.answer.strip():
        # The same holds for the answer to a question: Claude acts on it next. The
        # question goes with it, because an answer alone ("Spaces") means nothing in the
        # stored history, and these answers decide requirements.
        session.context.user_input(
            QUESTION_ANSWER_TEMPLATE.format(
                questions=question_lines(step.tool_input),
                answer=asked.answer.answer.strip(),
            )
        )
    if asked.answer.allow and step.tool_use_id:
        session._run_state.call(step.tool_use_id).running = True
        await events._refresh_state(session)
    return asked


def _clock_alarm(session: Session) -> str | None:
    """Tell the gate the pending clock alarm (`clock_jumped`, D32).

    Args:
        session: The session.

    Returns:
        The reason of a backward clock jump that no human has answered yet, or None if
        there is none. `_ask` forgets it when a human has decided its escalation.
    """
    return session._run_state.clock_alarm


def _keep_changeset(session: Session, tool_use_id: str, text: str) -> None:
    """Remember the rendered changeset of a commit, for the escalation's row.

    Args:
        session: The session.
        tool_use_id: Claude's id of the commit's tool call.
        text: The changeset as the escalation's context shows it.
    """
    session._run_state.call(tool_use_id).changeset = text


async def _emit_found_diff(
    session: Session, step: Step, path: str, before: str, after: str
) -> None:
    """Emit `edit.diff` for a file a shell command changed, as the edit checkers see it.

    The event carries the command's `tool_use_id` and agent, `origin` "command" and the
    file's checkout (`_checkout_name`); a
    client keys it by `tool_use_id` and `path`, because one command can change several
    files (requirement 110). Never raises.

    Args:
        session: The session.
        step: The command after which the change was found.
        path: The file, relative to the workspace (absolute outside it).
        before: Its text before the change.
        after: Its text now.
    """
    await events._emit_safely(
        session,
        EditDiff(
            tool_use_id=step.tool_use_id,
            agent_id=step.agent_id,
            path=path,
            before=before,
            after=after,
            origin="command",
            checkout=await _checkout_name(session, path),
            **dict(zip(("start_line", "end_line"), changed_lines(before, after), strict=False)),
        ),
    )


async def _emit_edit_diff(session: Session, step: Step) -> None:
    """Emit `edit.diff` with the file content before and after an edit; never raises.

    The event names the file's checkout (`_checkout_name`), for the spectator mode.

    Args:
        session: The session.
        step: The edit tool call.
    """
    try:
        edited = edited_file(step, session.workspace)
    except Exception:
        log.exception("rendering an edit failed")
        return
    if edited is None:
        return
    path, before, after = edited
    await events._emit_safely(
        session,
        EditDiff(
            tool_use_id=step.tool_use_id,
            agent_id=step.agent_id,
            path=path,
            before=before,
            after=after,
            checkout=await _checkout_name(session, path),
            **dict(zip(("start_line", "end_line"), changed_lines(before, after), strict=False)),
        ),
    )


async def _checkout_name(session: Session, path: str) -> str | None:
    """Name the checkout a file belongs to, as `HonestyInfo.worktrees` names worktrees.

    Side effects: the registry may read git's worktrees once (`Checkouts.of`), in a
    worker thread.

    Args:
        session: The session.
        path: The file, relative to the workspace or absolute.

    Returns:
        "." for the main checkout, `worktree_name` of a worktree's label, None outside
        every checkout or when the lookup fails.
    """
    try:
        found = await anyio.to_thread.run_sync(session.checkouts.of, path)
    except Exception:
        log.exception("finding the checkout of %s failed", path)
        return None
    return None if found is None else worktree_name(found.label)


def _comment_already_sent(session: Session, comment: str, agent_id: str | None) -> bool:
    """Tell whether the same checker comment was already sent in the running turn.

    Comparison ignores case and whitespace, so a checker that repeats itself for similar
    steps reaches Claude only once. Only steps of the same agent count: a subagent has its
    own context and has not seen comments that went to the main agent.

    Args:
        session: The session.
        comment: The new comment.
        agent_id: The agent of the step (None for the main agent).

    Returns:
        True if an equal comment is recorded for the same agent in the running turn.
    """

    def norm(text: str) -> str:
        """Normalize a comment for comparison.

        Args:
            text: The comment.

        Returns:
            The text in lower case with single spaces.
        """
        return " ".join(text.lower().split())

    turn = session.context.current
    return turn is not None and any(
        s.agent_id == agent_id and norm(s.comment) == norm(comment) for s in turn.steps
    )
