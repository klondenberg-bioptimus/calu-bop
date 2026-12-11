"""The runner's events, turns, state, the debug log and the session's own tasks.

The functions take the session as their first argument. `_on_runner_event` handles each
event of the Claude runner and `_on_turn_result` the end of a turn; `emit` sends an event to
the clients. The module also holds the narration of a record and the folding
of the chat summary (`_narrate_record`, `_fold`), the session's state as the clients see it
(`_derived_state`, `_set_state`), the start of the session's background tasks (`_spawn`),
the debug log's opening (`_open_debug_log`), and small lookups that several modules use:
`_identity`, `_git_head`, `_require_running`, `_own_agent`, `_find_agent`.
"""

import os
import platform
import socket
from collections.abc import Awaitable, Callable
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

import anyio

from calu import __version__, asuser, debuglog, machine
from calu.arc.commands import PREFIX as ARC_PREFIX
from calu.checkers import Step
from calu.checkers.appeal import APPEAL_MARKER
from calu.claude.runner import ClaudeRunner
from calu.claude.sdk_runner import AGENT_TOOLS
from calu.context import StepRecord, TurnRecord
from calu.context.narrator import ClaudeOutput
from calu.file_reads import reads_of
from calu.files import command_files
from calu.protocol.messages import (
    AgentInfo,
    AgentsUpdate,
    AssistantText,
    AssistantThinking,
    EscalationResolved,
    Event,
    FileRead,
    Log,
    PermissionModeChanged,
    SessionState,
    State,
    ToolFiles,
    ToolResult,
    ToolUse,
    TurnResult,
    UsageUpdate,
    UserInput,
)
from calu.protocol.messages import CheckResult as CheckResultEvent
from calu.session import (
    arc_link,
    claude_notes,
    configuration,
    decoy_watch,
    found_changes,
    honesty_gate,
    requests,
    tool_gate,
    trace_files,
)
from calu.session.shared import (
    BEDROCK_HINT,
    CLAUDE_SETUP_HINT,
    COMMAND_EDIT_CALLS,
    NARRATOR_DEADLINE_S,
    REVIEW_MARKER,
    SessionError,
    log,
    session_os_user,
)
from calu.steps import files_before as files_before
from calu.steps import result_summary
from calu.steps import workspace_relative_input as workspace_relative_input
from calu.store import SessionIdentity

if TYPE_CHECKING:
    from calu.session.core import Session


GIT_HEAD_TTL_S = 2.0
"""How long the git HEAD lookup is reused (steps come in bursts)."""


BACKGROUND_TIMEOUT_S = 120
"""How long `stop` waits for the background work of the last turn (narration, storing the turn,
folding the chat summary) before it gives up on it."""


TRACE_BLOCK_EVENTS = (
    UserInput,
    AssistantText,
    AssistantThinking,
    ToolUse,
    CheckResultEvent,
    EscalationResolved,
    ToolResult,
    TurnResult,
)
"""The events that add a block to the session trace (`calu.traces.render.TraceRenderer`; an
`escalation.request` follows a `check.result` or a `tool.use` of the same step). A change of
the `traces` settings in an idle session takes effect with the first of them
(`trace_files._follow_traces`)."""


MAX_PENDING_OUTPUTS = 500
"""Thinking/text blocks kept per agent until its next tool call (older ones are dropped)."""


LOGIN_ERROR = "please run /login"
"""Lower-case text of Claude Code's errors about a missing sign-in."""


def _debug_place(session: Session, path: Path) -> str:
    """Name a file or checkout for the debug log.

    Args:
        session: The session.
        path: An absolute path.

    Returns:
        The path relative to the session's directory, "the project" for the directory
        itself, and the absolute path for a place outside it.
    """
    try:
        relative = path.relative_to(session.workspace).as_posix()
    except ValueError:
        return str(path)
    return relative if relative != "." else "the project"


def _open_debug_log(session: Session) -> debuglog.DebugLog:
    """Open the debug log of a run from the `debug_log` settings of now.

    Side effects: unless `debug_log.level` is "OFF", opens the file for appending, and
    creates it and its directory if needed (`debuglog.open_log`). Writes a first line at
    level INFO that names the session's directory, the model and the honesty settings.
    A file that cannot be opened is logged as a warning in calu's own log, and the run
    goes on without a debug log.

    Args:
        session: The session.

    Returns:
        The run's debug log; `debuglog.OFF` when the file could not be opened.
    """
    cfg = session.config.debug_log
    try:
        opened = debuglog.open_log(cfg.level, cfg.path, session.workspace.name)
    except (OSError, ValueError) as exc:
        log.warning("the debug log could not be opened (%s); this run has none", exc)
        return debuglog.OFF
    honesty = session.config.honesty
    opened.info(
        f"session: run starts in {session.workspace}: debug_log.level {cfg.level}, "
        f"model {session.config.claude.model or 'default'}, honesty.mode {honesty.mode}, "
        f"honesty.judging {honesty.judging}, honesty.settle_s {honesty.settle_s}"
    )
    return opened


async def _on_runner_event(session: Session, event: Event) -> None:
    """Update context, state and store from a runner event, then forward it to the clients.

    The session's state does not depend on the display: the event is forwarded, and the
    busy flag and the state are brought up to date, also when the handling of the event
    raised, and a client sink that raises is logged and changes nothing. After a
    `turn.result` the session is therefore never left "running" with a finished Claude,
    and the messages calu held during the turn are written to Claude Code then
    (`_release_held`, D283). If none was held and a note of calu's checkers waits, that
    note starts a turn of its own (`_tell_late`).

    A text of an agent that holds `REVIEW_MARKER` starts an honesty review in the
    background (`_marker_seen`, D293), and every tool result is counted for it. A text
    that holds `APPEAL_MARKER` starts an appeal of the open marks (`_appeal_seen`). In
    an appeal, a model can close marks.

    ARC, the agent relay chat, has three places here. A text of the main agent with a
    `/arc` line is carried out in the background (`_arc_said`), which can post a
    message to a chat channel. A message from calu that Claude received is searched
    for ARC's notes (`_arc_arrived`). After a `turn.result` a waiting channel message
    may start a turn (`_arc_wake`).

    After every tool result, the decoy files are compared in the background
    (`_check_decoys`). With `changes.check_edits` "after", an edit of the edit tools is
    then checked as well (`_check_tool_edit`). The status bar counts the interactions
    among the events (`Statusbar.note`). At level DEBUG the debug log gets a line with
    how long the call ran (`_note_call_result`).

    Args:
        session: The session.
        event: The event from the runner.

    Raises:
        Exception: Whatever the handling of the event itself raised (recording it in the
            context or the store); the forwarding and the state update have happened then.
    """
    session.statusbar.note(event)
    if isinstance(event, AssistantText) and APPEAL_MARKER in event.text:
        claude_notes._appeal_seen(session, event.text)
    if isinstance(event, AssistantText) and REVIEW_MARKER in event.text:
        claude_notes._marker_seen(session, event.agent_id)
    elif isinstance(event, ToolResult):
        session._results_since_marker += 1
    if isinstance(event, AssistantText) and event.agent_id is None and ARC_PREFIX in event.text:
        # A subagent's text is not read for `/arc` lines: only the main agent is a member.
        _spawn(session, partial(arc_link._arc_said, session), event.text)
    if isinstance(event, PermissionModeChanged):
        # Claude Code's report of its mode; no work of Claude, and repeated reports of the
        # same mode are not passed on.
        session._mode_reports += 1
        asked = session._mode_request
        await requests._note_permission_mode(
            session, event.mode, asked[1] if asked is not None and asked[0] == event.mode else None
        )
        return
    try:
        match event:
            case UserInput() if event.source != "user":
                # ARC's notes inside it become one entry per channel message; what is
                # left of the text is recorded as before.
                rest = arc_link._arc_arrived(session, event.text)
                if rest:
                    arc_link._record_cross_session(session, rest, event.source)
            case UserInput():
                # The user wrote: calu may start turns for late notes again (`_tell_late`),
                # and so may channel messages of agents (`_arc_wake`).
                session._late_turns = 0
                session.arc.user_spoke()
                # The checkers judge by the user's words. An image is part of what the
                # user said and they do not see it, so they are told that there was one.
                seen = event.text
                if event.images:
                    seen += (
                        f"\n[{len(event.images)} image(s) attached to this message; "
                        "calu does not show images to the checkers]"
                    )
                session.context.user_input(seen, event.uuid)
                started = session.context.current
                if started is not None and len(started.user_inputs) == 1 and not started.steps:
                    # The turn begins with this input. It is stored now, without an end,
                    # so that a conversation stopped during its first turn has its input
                    # and is listed; `_finish_turn` stores the same row again, complete.
                    await session.recorder.attempt(
                        "storing the start of a turn",
                        session.store.save_turn(started.model_copy(deep=True)),
                    )
                taken = await requests._take_from_queue(session, event.text)
                if len(taken) == 1 and taken[0].to != "main":
                    # Claude received the request to relay the text; the clients are
                    # told what the user wrote and to whom. A message joined from several
                    # is shown as Claude took it in.
                    relay = taken[0]
                    event = event.model_copy(update={"text": relay.text, "to": relay.to})
            case AssistantText() if event.agent_id is None and event.uuid:
                # Where a fork that keeps this turn resumes from (D36); the narrator case below
                # also wants this event, so this branch records and falls through to it.
                session.context.assistant_entry(event.uuid)
                if session.narrator is not None:
                    outputs = session._run_state.claude_outputs.setdefault(event.agent_id, [])
                    outputs.append(ClaudeOutput("text", event.text))
                    del outputs[:-MAX_PENDING_OUTPUTS]
            case AssistantText() | AssistantThinking() if session.narrator is not None:
                kind = "thinking" if isinstance(event, AssistantThinking) else "text"
                outputs = session._run_state.claude_outputs.setdefault(event.agent_id, [])
                outputs.append(ClaudeOutput(kind, event.text))
                del outputs[:-MAX_PENDING_OUTPUTS]
            case ToolUse() if event.name in AGENT_TOOLS:
                # The task, for the review of a report the subagent hands back (D252).
                session._run_state.agent_prompts[event.tool_use_id] = str(
                    event.input.get("prompt", "")
                )
                # The subagent's own id is this call's id; the caller is its parent (D29).
                await session.recorder.attempt(
                    "recording a subagent",
                    session.store.add_agent(event.tool_use_id, event.agent_id),
                )
            case AgentsUpdate():
                await session.recorder.attempt(
                    "recording the subagents", session.store.update_agents(event.agents)
                )
            case ToolResult():
                trace_files._release_commit_hold(session, event.tool_use_id)
                try:
                    await session.write_sets.snapshot_after(event.tool_use_id)
                finally:
                    # The call is over whatever the measurement did: it must not stay
                    # "running" in the state.
                    session.recorder.finish_time(event.tool_use_id)
                    tool_gate._note_call_result(session, event.tool_use_id, event.is_error)
                    call = session._run_state.peek(event.tool_use_id)
                    call.pending_reason = None
                    call.running = False
                    call.changeset = None
                    session._run_state.release(event.tool_use_id)
                    session.desk.call_ended(event.tool_use_id)
                    # After the write set was measured, so that no other call's edit lands
                    # in it (D276).
                    session.locks.call_ended(event.tool_use_id)
                # A runner that has no hook after the call (and every failed or denied
                # call) reaches the honesty state here; `_apply_honesty` never raises.
                await honesty_gate._apply_honesty(session, event.tool_use_id, ok=not event.is_error)
                if session.decoys is not None:
                    _spawn(session, partial(decoy_watch._check_decoys, session))
                edited = session._edit_before.pop(event.tool_use_id, None)
                if edited is not None and not event.is_error:
                    # `changes.check_edits` "after": the edit is written; its check
                    # runs next to Claude's next step.
                    # Its remarks go to the agent that made the edit.
                    _spawn(session, partial(found_changes._check_tool_edit, session), *edited)
                call = session._run_state.peek(event.tool_use_id)
                step_id, call.step_id = call.step_id, None
                session._run_state.release(event.tool_use_id)
                if step_id is not None:
                    await session.recorder.attempt(
                        "recording a step result",
                        session.store.finish_step(step_id, result_summary(event)),
                    )
            case TurnResult():
                session._last_cost = event.cost_usd
                session._last_turns = event.num_turns
                await _on_turn_result(session, event)
            case UsageUpdate():
                session._rate_limits = list(event.rate_limits)
            case _:
                pass
    finally:
        try:
            await _emit_safely(session, event)
            await _after_event(session, event)
        except Exception:
            log.exception("the follow-up of %s failed", event.method)
        finally:
            if isinstance(event, TurnResult):
                session._run_state.busy = False
                await _refresh_state(session)
                # Before the release, so that what it writes counts from this turn's end.
                await requests._drop_unseen(session)
                # The turn is over: what the user queued meanwhile goes to Claude now (D283).
                await requests._release_held(session)
                # A note that arrived during the turn's last moments has no tool call
                # left to travel with: it starts a turn, unless a queued message did.
                await found_changes._tell_late(session)
                # So does a channel message that may wake the session, if it is still idle.
                await arc_link._arc_wake(session)
            elif not isinstance(event, (UsageUpdate, Log)):
                # A report about the account's limits is no work of Claude, nor is a
                # diagnostic line: the one that follows a switch of the permission mode
                # between turns left the session "running" without a turn.
                await _mark_busy(session)


async def _after_event(session: Session, event: Event) -> None:
    """Emit what follows from a forwarded runner event: a login hint, a command's files.

    Args:
        session: The session.
        event: The event that was just forwarded to the clients.
    """
    if isinstance(event, AssistantText) and event.agent_id is None:
        await _hint_on_login_error(session, event.text)
    if isinstance(event, TurnResult) and event.is_error:
        await _hint_on_login_error(session, event.result)
    if isinstance(event, ToolUse) and event.name == "Bash":
        await _emit_command_files(session, event)
    if isinstance(event, ToolUse) and event.name in ("Bash", "Read"):
        await _note_reads(session, event)
    if isinstance(event, ToolResult):
        await _emit_reads(session, event)


async def _on_turn_result(session: Session, event: TurnResult) -> None:
    """Record Claude's session id, send the honesty state if it changed, close the turn.

    Args:
        session: The session.
        event: The turn result.
    """
    await _record_claude_session(session, event.session_id)
    # The clients see the honesty state as it is when the turn ends (a command may have
    # written files since the last step was judged).
    await session.announce_honesty()
    outputs = session._run_state.claude_outputs.pop(None, [])
    if session.context.current is not None:
        # Recorded (and persisted) with the turn: never show the verbatim answer.
        session.context.current.narrated = session.narrator is not None
    turn = session.context.end_turn(event.result)
    if turn is not None and session._run_state.tg is not None:
        _spawn(session, partial(_finish_turn, session), turn, outputs)


async def _record_claude_session(session: Session, claude_session_id: str | None) -> None:
    """Write Claude's own session id to the `sessions` row, once and on every change.

    The id is what `calu run --resume` and `session.history` need, so it is recorded as soon
    as Claude Code reports it (at the start, not only after the first turn): a session that
    ends before its first turn must still be resumable (D27).

    Args:
        session: The session.
        claude_session_id: The id Claude Code reports, or None if it is not known yet.
    """
    if not claude_session_id or claude_session_id == session.session_id:
        return
    session.session_id = claude_session_id
    await session.recorder.attempt(
        "recording Claude's session id",
        session.store.set_claude_session(claude_session_id, session.config.claude.model),
    )


async def _hint_on_login_error(session: Session, text: str) -> None:
    """After Claude Code's "Please run /login" error, send a setup hint once per process.

    Args:
        session: The session.
        text: An answer of the main agent or the result of a failed turn.
    """
    if session._login_hint_sent or LOGIN_ERROR not in text.lower():
        return
    session._login_hint_sent = True
    bedrock = (
        "Claude Code runs through AWS Bedrock here (use_bedrock is on): check the AWS "
        "credentials and the region on this machine."
        if session.config.claude.use_bedrock
        else BEDROCK_HINT
    )
    await session.emit(
        Log(
            level="warning",
            message=f"Claude Code is not signed in. {CLAUDE_SETUP_HINT} {bedrock}",
        )
    )


async def _emit_command_files(session: Session, event: ToolUse) -> None:
    """Send `tool.files` with the existing text files that a Bash command names.

    Relative paths resolve against the workspace (Claude's working directory); errors are
    logged, never raised, because links are optional.

    Args:
        session: The session.
        event: The Bash `tool.use` event.
    """
    try:
        files = command_files(str(event.input.get("command", "")), session.workspace, session.rules)
    except Exception:
        log.exception("finding the files of a command failed")
        return
    if files:
        await session.emit(
            ToolFiles(agent_id=event.agent_id, tool_use_id=event.tool_use_id, files=files)
        )


async def _note_reads(session: Session, event: ToolUse) -> None:
    """Keep the files and lines a `Read` or `Bash` call reads until its result arrives.

    Side effects: looks at the file system in a worker thread (`calu.file_reads`). Keeps
    at most `COMMAND_EDIT_CALLS` calls; the oldest goes first. Never raises.

    Args:
        session: The session.
        event: The call's `tool.use` event.
    """
    try:
        reads = await anyio.to_thread.run_sync(
            reads_of, event.name, dict(event.input), session.workspace
        )
    except Exception:
        log.exception("finding the reads of a tool call failed")
        return
    if not reads:
        return
    session._reads[event.tool_use_id] = (event.agent_id, reads)
    while len(session._reads) > COMMAND_EDIT_CALLS:
        session._reads.pop(next(iter(session._reads)))


async def _emit_reads(session: Session, event: ToolResult) -> None:
    """Send `file.read` for each file the call read, if it did not fail.

    The path is relative to the workspace when the file lies in it. Never raises.

    Args:
        session: The session.
        event: The call's `tool.result` event.
    """
    kept = session._reads.pop(event.tool_use_id, None)
    if kept is None or event.is_error:
        return
    agent_id, reads = kept
    for read in reads:
        try:
            path = str(read.path.relative_to(session.workspace.resolve()))
        except ValueError:
            path = str(read.path)
        await _emit_safely(
            session,
            FileRead(
                tool_use_id=event.tool_use_id,
                agent_id=agent_id,
                path=path,
                start_line=read.start_line,
                end_line=read.end_line,
                checkout=await tool_gate._checkout_name(session, path),
            ),
        )


async def _narrate_safely(session: Session, outputs: list[ClaudeOutput]) -> str:
    """Narrate `outputs`; never raises (errors are logged).

    Side effect: while traces are on (`traces`), queues a block with `outputs` and the
    narration for the session's trace file, also when the narration is "".

    Args:
        session: The session.
        outputs: The blocks of one agent: Claude's thinking and text, and the messages,
            notices and channel messages the session passes in.

    Returns:
        The narration, or "" if narration is off, there is nothing to narrate, or the
        narrator failed or took longer than `NARRATOR_DEADLINE_S`.
    """
    if session.narrator is None or not outputs:
        return ""
    narrator = session.narrator
    narration = ""
    try:
        async with configuration._checking_scope(session):
            with anyio.fail_after(NARRATOR_DEADLINE_S):
                narration = await narrator.narrate(outputs)
    except Exception:
        log.exception("narrating Claude's output failed")
    if session.traces is not None:
        # The trace of a narrated session holds what the checkers read (D232).
        session.traces.narration(outputs, narration)
    return narration


async def _narrate_record(
    session: Session, record: StepRecord, outputs: list[ClaudeOutput]
) -> None:
    """Narrate the thinking and text before an unchecked step into its record; never raises.

    Args:
        session: The session.
        record: The step record (already in the context); its `narration` is set.
        outputs: Claude's thinking and text before the step.
    """
    record.narration = await _narrate_safely(session, outputs)


async def _finish_turn(session: Session, turn: TurnRecord, outputs: list[ClaudeOutput]) -> None:
    """Narrate the end of a turn, store it, then fold old turns if due; never raises.

    Folding waits for the narration, so the chat summary is made from the narrated answer.

    Args:
        session: The session.
        turn: The finished turn; its `answer_narration` is set if narration is on.
        outputs: The main agent's thinking and text after its last tool call.
    """
    if session.narrator is not None and outputs:
        turn.answer_narration = await _narrate_safely(session, outputs)
    await session.recorder.attempt("storing a turn", session.store.save_turn(turn))
    if session.context.needs_fold():
        await _fold(session)


def _fold_if_due(session: Session) -> None:
    """Start a fold in the background when the context outgrew its limit mid-turn (D272).

    A step can make the unfolded turns and the running turn longer than
    `context.max_recent_chars`; folding then must not wait for the end of the turn. At most
    one such fold runs at a time (`_folding`); `ContextBuilder.fold` checks again whether it
    is still due.

    Args:
        session: The session.
    """
    if session._folding or not session.context.over_limit():
        return
    session._folding = True
    _spawn(session, partial(_fold, session))


async def _fold(session: Session) -> None:
    """Fold old turns into the chat summary; never raises (errors are logged).

    Args:
        session: The session.
    """
    try:
        await session.context.fold()
    except Exception:
        log.exception("folding the context failed")
    finally:
        session._folding = False


async def _store_summary(session: Session, summary: str, covered_turns: int) -> None:
    """Store the chat summary after a fold and mark the folded turns (never raises).

    Args:
        session: The session.
        summary: The new chat summary.
        covered_turns: Number of the newest folded turn.
    """
    await session.recorder.attempt(
        "storing the chat summary", session.store.save_summary(summary, covered_turns)
    )
    await session.recorder.attempt("marking folded turns", session.store.mark_folded(covered_turns))


def _identity(session: Session) -> SessionIdentity:
    """Describe where this session runs, for the `sessions` row.

    Args:
        session: The session.

    Returns:
        Host name, operating system, OS user, directory, process id, git commit, project,
        Claude model and effort, and the identity of this machine's process table.
    """
    return SessionIdentity(
        hostname=socket.gethostname(),
        os_user=session_os_user(),
        directory=str(session.workspace),
        pid=os.getpid(),
        os=f"{platform.system()} {platform.release()}".strip(),
        git_commit=session._git_head_value,
        project=session.project,
        model=session.config.claude.model,
        effort=session.config.claude.effort,
        machine=machine.here().text(),
    )


def _escalation_row_context(session: Session, step: Step, rendered: str) -> dict[str, Any]:
    """Return the context that is stored with the `escalations` row of a step.

    The context holds what an operator needs to decide and what an evaluation case needs
    to reproduce the step later (`calu.evals.cases`):

    - the rendered step;
    - the tool name and the tool input with workspace-relative paths;
    - the id of the agent that made the call;
    - the current content of the file an edit would change;
    - the diff a commit would record, if the step is a commit;
    - the recent turns and the chat summary;
    - the calu version.

    Args:
        session: The session.
        step: The tool call.
        rendered: The step rendered as Markdown, for the operator.

    Returns:
        The context, as `SessionStore.open_escalation` stores it.
    """
    return {
        "rendered": rendered,
        "tool_name": step.tool_name,
        "tool_input": workspace_relative_input(step.tool_input, session.workspace),
        "agent_id": step.agent_id,
        "files": files_before(step, session.workspace),
        "changeset": session._run_state.peek(step.tool_use_id or "").changeset or "",
        "recent": session.context.recent(),
        "chat_summary": session.context.summary,
        "calu_version": __version__,
    }


def _spawn(session: Session, func: Callable[..., Awaitable[None]], *args: Any) -> None:
    """Start a background task that `stop` waits for.

    Without a run's task group (`RunState.tg` is None) it does nothing: the work is
    dropped.

    Narration, storing a turn and folding the chat summary run next to the next tool call,
    so they must not delay Claude; `stop` and the end of the session wait for them, so that
    a finished session has recorded its last turn.

    Args:
        session: The session.
        func: The coroutine function to run.
        *args: Its arguments.
    """
    if session._run_state.tg is None:
        return
    if session._pending == 0:
        session._quiet = anyio.Event()
    session._pending += 1
    session._run_state.tg.start_soon(partial(_tracked, session), func, *args)


async def _tracked(session: Session, func: Callable[..., Awaitable[None]], *args: Any) -> None:
    """Run a background task and report when the last one has finished.

    The task runs with the run's debug log as the current one (`debuglog.use`), also
    when a client's request started it.

    Args:
        session: The session.
        func: The coroutine function to run.
        *args: Its arguments.
    """
    try:
        with debuglog.use(session._debug):
            await func(*args)
    finally:
        session._pending -= 1
        if session._pending <= 0:
            session._quiet.set()


async def _wait_quiet(session: Session) -> None:
    """Wait up to `BACKGROUND_TIMEOUT_S` seconds for the background tasks to finish.

    Args:
        session: The session.
    """
    if session._quiet.is_set():
        return
    with anyio.move_on_after(BACKGROUND_TIMEOUT_S):
        await session._quiet.wait()
    if not session._quiet.is_set():
        log.warning("%d background tasks did not finish in time", session._pending)


async def emit(session: Session, event: Event) -> None:
    """Send `event` to the clients.

    Side effects, before the event goes to the clients:

    - For an `escalation.resolved` event, the name of whoever resolved the escalation is
      removed from `desk.resolved_by` and passed to the trace, if one is written.
    - If the `traces` settings changed while the session was idle, an event that adds a
      block to the trace ends the running trace file and starts a new one
      (`_switch_traces`).
    - While a session trace is written, the event is queued for it
      (`calu.traces.TraceWriter.feed`, which neither waits nor raises).

    Args:
        session: The session.
        event: The event.

    Raises:
        Exception: Whatever the client sink raises (e.g. a closed connection).
    """
    resolved_by = ""
    if isinstance(event, EscalationResolved):
        resolved_by = session.desk.resolved_by.pop(event.escalation_id, "")
    if session._trace_stale and isinstance(event, TRACE_BLOCK_EVENTS):
        # The `traces` settings changed while the session was idle (`_follow_traces`).
        trace_files._switch_traces(session)
    if session.traces is not None:
        session.traces.feed(event, resolved_by)
    await session._sink(event)


def _derived_state(session: Session) -> State:
    """Return the state that the running work implies (see the module docstring).

    Args:
        session: The session.

    Returns:
        "escalated", "checking", "tool_call", "running" or "idle".
    """
    if session.desk.escalations:
        return "escalated"
    if session._run_state.checking > 0:
        return "checking"
    if session._run_state.any_running():
        return "tool_call"
    return "running" if session._run_state.busy else "idle"


async def _refresh_state(session: Session) -> None:
    """Set the state to what the running work implies, unless the session is not active.

    Args:
        session: The session.
    """
    if session.state in ("stopped", "failed", "starting"):
        return
    await _set_state_safely(session, _derived_state(session))


async def _set_state(session: Session, state: State) -> None:
    """Change the state, record it in the database and emit `session.state`.

    Does nothing if the state is unchanged.

    Args:
        session: The session.
        state: The new state.

    Raises:
        Exception: Whatever the client sink raises.
    """
    if state == session.state:
        return
    session.state = state
    # "starting" is the state the session row is created in, "stopped" and "failed" are
    # written by `store.end`, so only the states in between need an update.
    if session.store.session_id is not None and state not in (
        "starting",
        "stopped",
        "failed",
    ):
        await session.recorder.attempt(
            "recording the session state", session.store.set_state(state)
        )
    sid = session.session_id or (session.runner.session_id if session.runner else None)
    await session.emit(SessionState(state=state, session_id=sid))


async def _set_state_safely(session: Session, state: State) -> None:
    """Like `_set_state`, but errors of the client sink are logged, not raised.

    Args:
        session: The session.
        state: The new state.
    """
    try:
        await _set_state(session, state)
    except Exception:
        log.exception("emitting the session state failed")


async def _mark_busy(session: Session) -> None:
    """Note that Claude is working and update the state.

    Args:
        session: The session.
    """
    session._run_state.busy = True
    await _refresh_state(session)


async def _emit_safely(session: Session, event: Event) -> None:
    """Emit `event`; errors of the client sink are logged, not raised.

    Args:
        session: The session.
        event: The event to send.
    """
    try:
        await session.emit(event)
    except Exception:
        log.exception("emitting %s failed", event.method)


async def _git_head(session: Session) -> str | None:
    """Return the commit id of the workspace's git HEAD, cached for `GIT_HEAD_TTL_S`.

    Args:
        session: The session.

    Returns:
        The full commit id, or None if the workspace is not a git repository (or git fails).
    """
    now = anyio.current_time()
    if now - session._git_head_time < GIT_HEAD_TTL_S:
        return session._git_head_value
    value: str | None = None
    try:
        with anyio.fail_after(5):
            done = await anyio.run_process(
                ["git", "rev-parse", "--verify", "--quiet", "HEAD"],
                cwd=session.workspace,
                check=False,
                **asuser.child(),
            )
        if done.returncode == 0:
            value = done.stdout.decode().strip() or None
    except OSError, TimeoutError:
        value = None
    session._git_head_value, session._git_head_time = value, now
    return value


def _require_running(session: Session) -> ClaudeRunner:
    """Return the active runner.

    Args:
        session: The session.

    Returns:
        The runner of the running session.

    Raises:
        SessionError: If no session accepts messages (stopped or still starting).
    """
    if session.state in ("stopped", "failed", "starting") or session.runner is None:
        raise SessionError("no Claude session is running (send session.start first)")
    return session.runner


def _own_agent(session: Session, step: Step) -> bool:
    """Tell whether a `SendMessage` call addresses a subagent of this session (D69).

    `SendMessage` is unchecked because it is how calu relays a client's message to one of
    the session's own subagents (`chat.send {to: <agent id>}`), whose every tool call is
    checked anyway. Claude Code's tool can also reach other sessions on this machine, and
    their steps are outside this gate, so only a message to a known subagent keeps the
    free route. calu's own relay always matches: the id it tells the main agent to use
    comes from this registry.

    A call without a target counts as foreign: a message that names nobody calu knows is
    not a relay.

    Args:
        session: The session.
        step: The tool call; its `tool_input` is expected to carry `to`.

    Returns:
        True if `to` is the protocol id, the SDK id or the description of a subagent of
        this session; False for anything else, including when no session runs.
    """
    target = str(step.tool_input.get("to", "")).strip()
    if not target or session.runner is None:
        return False
    known: set[str] = set()
    for agent in session.runner.agents.values():
        known.update(
            value for value in (agent.agent_id, agent.sdk_agent_id, agent.description) if value
        )
    return target in known


def _find_agent(session: Session, agent_id: str) -> AgentInfo:
    """Return the running background subagent `agent_id`.

    Args:
        session: The session.
        agent_id: Protocol agent id (id of the Agent tool call).

    Returns:
        The subagent's record.

    Raises:
        SessionError: If no session runs, the subagent is unknown, or it is not a running
            background subagent.
    """
    agent = _require_running(session).agents.get(agent_id)
    if agent is None:
        raise SessionError(f"unknown subagent {agent_id!r}")
    if not agent.background or agent.status != "running":
        raise SessionError(
            "messages can only be sent to running background subagents; "
            "a foreground subagent blocks the main agent until it finishes"
        )
    return agent
