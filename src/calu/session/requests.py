"""The requests of a session's clients.

The functions take the session as their first argument. Most of them answer one request of
the protocol. Some read: the snapshot, the history, usage. Some send: the chat with its
queue of held messages (`send_chat`, `retract_queued`, `send_queued_now`), side questions
and comments. Some change the session: the model, the conversation's settings, the
permission mode, the pause and the decision of an escalation. Three functions here are not
requests: `review_write_set` reviews what a
finished command wrote, `beat` tells the database that the process still runs, and
`clock_jumped` takes a backward jump of the clock.
"""

import functools
from collections.abc import Sequence
from functools import partial
from typing import TYPE_CHECKING, Literal

import anyio

from calu import __version__, conversation_settings
from calu.checkers import Step
from calu.checkers.tools import StepTime
from calu.claude.runner import (
    ModelChangeFailed,
    PermissionModeChangeFailed,
    SideQuestionFailed,
    UsageReport,
    joined_run,
)
from calu.clock import ClockJump
from calu.comments import Comment, format_comment, map_selection
from calu.comments.mapping import excerpt, split_lines
from calu.context.foreign import RELAY_TEMPLATE as RELAY_TEMPLATE
from calu.escalations import EscalationError
from calu.logfile import one_line
from calu.protocol.messages import (
    REFUSED_PERMISSION_MODES,
    SWITCHABLE_PERMISSION_MODES,
    ChatQueue,
    ChatSendParams,
    CheckerContextResult,
    CheckerInfo,
    CheckerListResult,
    CommentAddParams,
    ConversationSettingsChanged,
    ConversationSettingsInfo,
    EscalationContextResult,
    HistoryText,
    InitializeResult,
    Log,
    PauseInfo,
    PermissionModeChanged,
    QueuedMessage,
    SessionHistoryResult,
    SessionSnapshot,
    SessionSummary,
    UsagePanelResult,
    UsageResult,
)
from calu.session import events, found_changes, honesty_gate
from calu.session.shared import SessionError, log
from calu.tokens import token_hash

if TYPE_CHECKING:
    from calu.session.core import Session


def step_times(session: Session) -> Sequence[StepTime]:
    """Return when the recent steps of this session ran, oldest first.

    See agent/records/PLAN.md D32.

    The checkers get this as a tool (`calu.checkers.tools.step_times`) and use it to
    attribute a file's change time to a step. Only the last `STEP_TIMES_KEPT` steps are
    kept, because the list exists for attributing recent changes, not as a history: the
    database holds the history.

    Args:
        session: The session.

    Returns:
        The steps, oldest first; empty before the first tool call.
    """
    return session.recorder.step_times()


async def review_write_set(session: Session, step: Step) -> str:
    """Review what a finished command wrote, and undo it if the review refuses (ToolGate, D31).

    Only a decision undoes the change: a DENY of the changeset checkers or a denial by a
    human who was asked. `calu.write_sets.WriteSets.review` has the full contract, with
    the table of escalation outcomes.

    Side effects: measures and records the write set, may change files in the workspace,
    and may open an escalation. Afterwards the marks the checkers left for this command
    are recorded and a commit made in a clean honesty state is certified
    (`_apply_honesty`). Then a background task checks the files the command changed like
    edits (`_check_command_edits`); this call does not wait for it.

    With locking on (D276), the command still holds its locks here, also while a person
    decides about its write set: they are given back with its tool result. So no other
    call writes in the command's checkouts until the change stands or was undone, and the
    undo cannot overwrite another call's edit. Other sessions that share the locks then
    wait, too (agent/records/notes/locking.md, section 9).

    Args:
        session: The session.
        step: The tool call that has just run.

    Returns:
        A note for Claude, or "" if there is nothing to say.
    """
    note = await session.write_sets.review(step)
    # The command has run and its change stands or was undone: the honesty state follows
    # before the agent goes on.
    await honesty_gate._apply_honesty(session, step.tool_use_id or "", ok=True)
    # The files the command changed are checked like edits, next to Claude's next step.
    events._spawn(session, partial(found_changes._check_command_edits, session), step)
    return note


async def beat(session: Session, interval_s: float) -> None:
    """Tell the database every `interval_s` seconds that this process is still running.

    A killed process cannot set its own state, so without this a row stays at its last state for
    ever and a herd cannot tell a working session from a dead one (agent/records/PLAN.md D56).
    Runs until cancelled; a failed heartbeat is logged and the loop goes on, because losing the
    stamp is not a reason to stop a session that is otherwise fine.

    The first heartbeat is due one interval after the start. `calu run` starts this loop
    before the session row exists: `start` creates the row, and it needs the connection
    the loop would be using. `sessions.last_seen` is set when the row is inserted, so there
    is nothing to refresh before then, and a heartbeat at once would fail.

    Args:
        session: The session.
        interval_s: Seconds between heartbeats; a value of 0 or less returns at once, so
            no heartbeat is written. `calu run` passes the fixed `calu.herd.HEARTBEAT_S`;
            no setting changes it.

    Side effects:
        Writes `sessions.last_seen`; emits a `log` event when a heartbeat fails.
    """
    if interval_s <= 0:
        return
    while True:
        await anyio.sleep(interval_s)
        try:
            await session.store.heartbeat()
        except Exception:
            log.exception("the heartbeat failed")
            await events._emit_safely(
                session,
                Log(
                    level="warning",
                    message="the heartbeat failed; the fleet view may call this session stale",
                ),
            )


async def clock_jumped(session: Session, jump: ClockJump) -> None:
    """React to a move of the wall clock that `calu.clock.ClockWatch` detected (D32).

    A forward jump is only reported, because a first time-server sync legitimately jumps
    forward. A **backward** jump breaks the attribution of file changes to steps, so the
    session escalates its next tool call with the jump as the reason: nothing runs
    unsupervised until a human has seen it. The human's answer to that escalation clears the
    alarm either way: allowing means "the clock change was legitimate, carry on".

    Limitation: an idle session has no next tool call, so the jump reaches the clients as a
    log event at once and escalates only when Claude acts again.

    Side effects: emits a `log` event; for a backward jump, arms the alarm that
    `StepGate.judge` reads.

    Args:
        session: The session.
        jump: The detected jump.
    """
    if not jump.backward:
        await events._emit_safely(
            session, Log(level="warning", message=f"clock: {jump.describe()} (not an escalation)")
        )
        return
    session._run_state.clock_alarm = (
        f"The clock of the calu host was moved: {jump.describe()}. Until a human has seen "
        "this, calu cannot tell which step changed which file, because that attribution "
        "compares a file's change time with the times of the steps. Check what moved the "
        "clock before you let this session continue."
    )
    await events._emit_safely(session, Log(level="error", message=f"clock: {jump.describe()}"))
    await events._refresh_state(session)


async def accepts_token(session: Session, token: str) -> bool:
    """Tell whether a client may attach to this session with `token`.

    See agent/records/PLAN.md D30.

    Every token of this session counts until it is revoked: the one `calu run` printed and
    every one an operator minted (`calu token mint`). The protocol server asks the store
    the same question by hash (`SessionServer.observe`), for every token, and falls back to
    the printed token it holds in memory only when the database cannot be asked.

    Args:
        session: The session.
        token: The token the client sent in `initialize`.

    Returns:
        True if the session has a non-revoked token with this hash.

    Raises:
        psycopg.Error: If the database cannot be asked; the caller must not report that as a
            wrong token.
    """
    return await session.store.client_token_ok(token_hash(token))


def initialize_result(session: Session) -> InitializeResult:
    """Return the answer to the `initialize` request of a client.

    Args:
        session: The session.

    Returns:
        Protocol and calu version, the workspace, the project and the id of the `sessions`
        row; the caller fills `last_seq` from the bus.
    """
    return InitializeResult(
        core_version=__version__,
        workspace=str(session.workspace),
        project=session.project,
        calu_session_id=session.store.session_id,
    )


def snapshot(session: Session) -> SessionSnapshot:
    """Return everything a client needs to show the session as it is now (`state.get`).

    The open escalations are included with the request events that asked for them, so a
    client that connects while the session waits can answer them. The caller fills
    `last_seq` from the bus.

    A pause whose time has run out is shown as not paused, but no event announces its
    end until the next held call ends it (`Pause.wait`).

    Args:
        session: The session.

    Returns:
        The snapshot.
    """
    return SessionSnapshot(
        state=session.state,
        claude_session_id=session.session_id,
        calu_session_id=session.store.session_id,
        workspace=str(session.workspace),
        project=session.project,
        model=session.config.claude.model,
        effort=session.config.claude.effort,
        report_verbosity=session.config.claude.report_verbosity,
        agents=list(session.runner.agents.values()) if session.runner else [],
        escalations=session.desk.requests(),
        queue=[message for message, _ in session._run_state.queue],
        auto_escalate=session.config.auto_escalate,
        permission_mode=session._permission_mode,
        honesty_mode=session.config.honesty.mode,
        conversation_settings=session.conversation_settings_info(),
        honesty_marks=list(session._honesty_sent.marks),
        honesty=session._honesty_sent.model_copy(update={"mode": session.config.honesty.mode}),
        rate_limits=list(session._rate_limits),
        pause=session.pause.info(),
        statusbar=session.statusbar.info(),
    )


async def set_pause(
    session: Session, paused: bool, minutes: float | None = None, client: str = "unknown"
) -> PauseInfo:
    """Pause the session or end its pause (`pause.set`, `calu.pause`).

    Lives in the running session only, like `set_auto_escalate`; nothing is weakened by a
    pause, so nothing goes into the audit log.

    Side effects: emits `pause.changed` and a `log` line; ending the pause lets every held
    call go on.

    Args:
        session: The session.
        paused: True to pause (or start the time of a pause again), False to end it.
        minutes: The pause's length; None, or more than `pause_timeout_s` allows, takes
            `pause_timeout_s`.
        client: Name of the client that asked.

    Returns:
        The pause as it is now.
    """
    if not paused:
        return await session.pause.end(client)
    limit = session.config.pause_timeout_s
    seconds = limit if minutes is None else min(minutes * 60.0, limit)
    return await session.pause.start(seconds, client)


async def recent_sessions(session: Session, limit: int = 20) -> list[SessionSummary]:
    """List the stored sessions of this workspace, newest first (`session.list`).

    Args:
        session: The session.
        limit: Maximum number of sessions returned.

    Returns:
        The sessions from the database; an empty list if the database cannot be read (the
        error is logged).
    """
    try:
        return await session.store.recent_sessions(str(session.workspace), limit)
    except Exception:
        log.exception("listing the stored sessions failed")
        return []


async def history(
    session: Session, claude_session_id: str | None = None, limit: int = 500
) -> SessionHistoryResult:
    """Return the recorded conversation of a session (`session.history`).

    A client that joins a session which started before it rebuilds its view from this: the
    event buffer of the bus only covers the running process. The rows come from the
    database, so the history of an earlier session survives a restart of calu. Claude's
    texts and thinking summaries, which the database does not keep, are added from Claude
    Code's transcript of the conversation (`_with_texts`).

    A turn is narrated and stored in a background task, so that neither delays Claude, and
    the `turn.result` event goes out before that task has finished. A client that reads the
    history as soon as a turn ends would otherwise see one turn too few. `calu attach` and
    the ACP adapter do exactly that. This call therefore waits for the background work of
    the running session first, for at most `BACKGROUND_TIMEOUT_S` seconds. After that it
    answers with what the store holds, which may lack the last turn.

    The turns can include ones that have not ended, with their inputs and prompt uuid only
    (`SessionHistoryResult`):

    - the running turn, so that a client can use the prompt uuid to tell the replayed
      events of that turn from the record;
    - a turn that a fork inherited while it waited on a decision.

    Args:
        session: The session.
        claude_session_id: Which session; None is the one that runs now.
        limit: Maximum number of steps returned (the newest ones).

    Returns:
        The turns, the steps, the chat summary, and Claude's texts and thinking summaries
        of the turns (empty if the transcript cannot be read); empty fields if the
        database cannot be read (the error is logged).
    """
    await events._wait_quiet(session)
    try:
        result = await session.store.load_history(claude_session_id, limit)
    except Exception:
        log.exception("reading the history of %s failed", claude_session_id or "this session")
        return SessionHistoryResult(claude_session_id=claude_session_id)
    return await _with_texts(session, result)


async def _with_texts(session: Session, result: SessionHistoryResult) -> SessionHistoryResult:
    """Add Claude's texts and thinking summaries of the recorded turns to a history.

    They come from Claude Code's transcripts (`transcript_texts`), by the turns' prompt
    uuids and last entries. They are meant for the user's view only.

    The conversation's own transcript is read first. A fork's transcript holds a copy of
    its origin only from the origin's last compaction on. The turns not found there are
    looked up in the transcript of each origin (`SessionStore.conversation_origins`),
    nearest first, until every turn was found.

    Side effects: reads the transcripts in a worker thread; asks the store for the
    origins.

    Args:
        session: The session.
        result: The history from the store.

    Returns:
        The history with `texts`; unchanged without a transcript reader, without a Claude
        session id, or if reading the conversation's own transcript fails. A failure is
        logged; one of an origin's transcript only leaves its turns without texts.
    """
    if session.transcript_texts is None or not result.claude_session_id or not result.turns:
        return result
    by_uuid = {turn.prompt_uuid: turn.index for turn in result.turns if turn.prompt_uuid}
    ends = {
        turn.prompt_uuid: turn.last_entry_uuid
        for turn in result.turns
        if turn.prompt_uuid and turn.last_entry_uuid
    }
    read = functools.partial(session.transcript_texts, last_entries=ends)
    try:
        texts = await anyio.to_thread.run_sync(read, result.claude_session_id, list(by_uuid))
    except Exception:
        log.exception(
            "reading the texts of %s from its transcript failed", result.claude_session_id
        )
        return result
    missing = set(by_uuid) - {text.prompt_uuid for text in texts}
    origins: list[str] = []
    if missing:
        try:
            origins = await session.store.conversation_origins(result.claude_session_id)
        except Exception:
            log.exception("reading the origins of %s failed", result.claude_session_id)
    for origin in origins:
        if not missing:
            break
        try:
            # Every prompt uuid, so that the turns end where they do in this transcript.
            found = await anyio.to_thread.run_sync(read, origin, list(by_uuid))
        except Exception:
            log.exception("reading the texts of %s from its transcript failed", origin)
            continue
        taken = [text for text in found if text.prompt_uuid in missing]
        texts += taken
        missing -= {text.prompt_uuid for text in taken}
    # In the order of the turns, as one transcript gives them.
    texts.sort(key=lambda text: by_uuid.get(text.prompt_uuid, 0))
    return result.model_copy(
        update={
            "texts": [
                HistoryText(
                    turn=by_uuid[text.prompt_uuid],
                    kind="thinking" if text.kind == "thinking" else "text",
                    text=text.text,
                    before_tool_use_id=text.before_tool_use_id,
                    before_tool_index=text.before_tool_index,
                )
                for text in texts
                if text.prompt_uuid in by_uuid
            ]
        }
    )


async def escalation_context(
    session: Session, escalation_id: str
) -> EscalationContextResult | None:
    """Return what the checker saw and said when it escalated a step.

    A client shows this next to the question: the condensed conversation and the chat
    summary of that moment, the file an edit would change, and the checker runs with their
    model and version. It comes from the `escalations` row, so it still answers "what did
    the checker know?" after the session has moved on.

    Args:
        session: The session.
        escalation_id: Id from the `escalation.request` event.

    Returns:
        The stored context, or None if no escalation has that id (or it is not a number, or
        the database cannot be read; the error is logged).
    """
    try:
        return await session.store.escalation_context(int(escalation_id))
    except ValueError:
        log.warning("not an escalation id: %r", escalation_id)
        return None
    except Exception:
        log.exception("reading the context of escalation %s failed", escalation_id)
        return None


def checker_definitions(session: Session) -> CheckerListResult:
    """Return the checker definitions this session uses (`checkers.get`).

    A client shows them so that a human can see which instructions, which model and which
    version judged a step. Changing them needs other credentials than a session has
    (agent/records/PLAN.md §6.2), so this is read-only.

    Args:
        session: The session.

    Returns:
        The definitions by name, with their instructions.
    """
    return CheckerListResult(
        checkers=[
            CheckerInfo(
                name=definition.name,
                route=definition.route,
                model=definition.model,
                version=definition.version,
                instructions=definition.instructions,
            )
            for definition in sorted(session.settings.checkers.values(), key=lambda d: d.name)
        ]
    )


def checker_context(session: Session) -> CheckerContextResult:
    """Return the conversation context as the checkers currently see it.

    Args:
        session: The session.

    Returns:
        The folded chat summary and the rendered recent turns.
    """
    return CheckerContextResult(
        chat_summary=session.context.summary, recent=session.context.recent()
    )


async def ask_side(session: Session, question: str, history: Sequence[tuple[str, str]] = ()) -> str:
    """Ask Claude a question beside the running work (`side.ask`).

    The runner answers from the conversation as it stands, without tools. Nothing of the
    session changes: no message is sent to the main agent, no turn starts, the state stays
    what it is, the queue is untouched, and neither the question nor the answer is recorded
    or shown to the checkers. No step can be approved or taken this way.

    Args:
        session: The session.
        question: The question.
        history: Earlier side questions of the asking client with their answers.

    Returns:
        Claude's answer.

    Raises:
        SessionError: If no session runs, or Claude Code gave no answer.
    """
    runner = events._require_running(session)
    try:
        return await runner.side_question(question, history)
    except SideQuestionFailed as exc:
        raise SessionError(str(exc)) from exc


async def usage(session: Session) -> UsageResult:
    """Return what the session knows about cost, context fill and usage limits (`usage.get`).

    Args:
        session: The session.

    Returns:
        The context fill as Claude Code counts it now (None when no session runs), the
        newest state of each usage limit Claude Code reported in this calu process, and cost
        and turn count of the last turn result.
    """
    context = None
    if session.runner is not None and session.state not in ("stopped", "failed", "starting"):
        context = await session.runner.context_usage()
    return UsageResult(
        context=context,
        rate_limits=list(session._rate_limits),
        cost_usd=session._last_cost,
        num_turns=session._last_turns,
    )


async def usage_panel(session: Session) -> UsagePanelResult:
    """Return what a client's usage panel shows (`usage.panel`, agent/records/PLAN.md D248).

    Claude Code's `/usage` text and the account's limits are read with control requests
    (`ClaudeRunner.usage_report`), not sent as a chat message: no turn starts, nothing is
    recorded in the history, no event is published, and the checkers see nothing of it.
    The limits kept from Claude Code's reports are not changed by it.

    Args:
        session: The session.

    Returns:
        The limits Claude Code reported in this calu process, each with when it was
        reported; Claude Code's `/usage` text and the account's limits as it reads them
        now (empty, with the reason in `claude_usage_problem`, when no session runs); when
        the account's limits cannot be read now (`get_usage` failed or answered in an
        unknown shape, or no session runs), the reason in `account_limits_problem`,
        pointing to the reported limits (D250); the context fill, cost and turn count of
        `usage`.
    """
    usage = await session.usage()
    stopped = "no Claude session is running"
    report = UsageReport(problem=stopped, account_problem=stopped)
    if session.runner is not None and session.state not in ("stopped", "failed", "starting"):
        report = await session.runner.usage_report()
    problem = report.account_problem
    if problem:
        problem += (
            "; the limits above are the last ones Claude Code reported in this session"
            if usage.rate_limits
            else "; Claude Code has not reported a limit in this session yet either"
        )
    return UsagePanelResult(
        limits=usage.rate_limits,
        account_limits=[] if report.account_problem else list(report.account_limits),
        account_limits_problem=problem,
        subscription=report.subscription,
        claude_usage=report.text,
        claude_usage_problem=report.problem,
        context=usage.context,
        cost_usd=usage.cost_usd,
        num_turns=usage.num_turns,
    )


async def set_model(session: Session, model: str | None, client: str = "unknown") -> None:
    """Change the model of the running Claude session (`model.set`).

    Side effects: the runner applies the model from Claude's next model request; the
    configured `claude.model` of this process changes with it, so the snapshot and later
    starts use it; the session's row records it (`SessionStore.set_model`), so that a
    later resume in another process uses it too; a `log` event names the change and who
    made it.

    Args:
        session: The session.
        model: A Claude Code alias or model id; None for Claude Code's default model.
        client: Name of the client that asked, for the log.

    Raises:
        SessionError: If no session runs or Claude Code refused the change.
    """
    runner = events._require_running(session)
    try:
        await runner.set_model(model)
    except ModelChangeFailed as exc:
        raise SessionError(str(exc)) from exc
    session.config.claude = session.config.claude.model_copy(update={"model": model})
    await session.recorder.attempt("recording the model change", session.store.set_model(model))
    await events._emit_safely(
        session, Log(message=f"model changed to {model or 'the default'} by {client}")
    )


def conversation_settings_info(session: Session) -> ConversationSettingsInfo:
    """Return the settings the conversation holds itself and those in force now.

    Args:
        session: The session.

    Returns:
        The info for the snapshot and for `conversation_settings.changed`.
    """
    return ConversationSettingsInfo(
        own=dict(session._own_settings),
        honesty_mode=session.config.honesty.mode,
        honesty_judging=session.config.honesty.judging,
        report_verbosity=session.config.claude.report_verbosity,
        effort=session.config.claude.effort,
    )


async def set_conversation_setting(
    session: Session, key: str, value: str | None, client: str = "unknown"
) -> ConversationSettingsInfo:
    """Change a setting for this conversation alone (`conversation_settings.set`).

    Order: validate -> audit entry -> row -> settings in force -> event. The audit entry
    comes first, as for `set_auto_escalate`: a lower honesty mode weakens the session, and
    a change nobody can see afterwards is worse than a refused request.

    Side effects:

    - an audit entry (`note_setting_change`, the key prefixed with "conversation:");
    - all of the conversation's own settings in the run's row, if the run has one yet (a
      failed write is reported like the recorder's other writes);
    - the settings laid over the stored ones (`apply_settings`): a changed reporting
      level is told to Claude at once, a changed honesty mode or way of judging applies
      from the next tool call;
    - the honesty state sent again (`announce_honesty`);
    - `conversation_settings.changed` and a `log` line emitted.

    An effort applies from the next start of the conversation, not to the running Claude
    Code process. A value equal to the conversation's own one changes nothing and is not
    recorded.

    Args:
        session: The session.
        key: One of `calu.conversation_settings.KEYS`.
        value: The new value; None drops the conversation's own value, so that the
            stored one applies again.
        client: Name of the client that asked, for the audit entry and the event.

    Returns:
        The settings after the change.

    Raises:
        SessionError: If `key` or `value` is not valid.
        psycopg.Error: If the audit entry cannot be written; nothing is changed then.
    """
    try:
        checked = None if value is None else conversation_settings.validate(key, value)
    except ValueError as exc:
        raise SessionError(str(exc)) from exc
    before = session._own_settings.get(key)
    if before == checked:
        return session.conversation_settings_info()
    await session.store.note_setting_change(
        f"conversation:{key}", {"value": before}, {"value": checked}, client
    )
    own = dict(session._own_settings)
    if checked is None:
        own.pop(key, None)
    else:
        own[key] = checked
    session._own_settings = own
    if session.store.session_id is not None:
        await session.recorder.attempt(
            "recording the conversation's own settings",
            session.store.set_conversation_settings(own),
        )
    session.apply_settings(session.settings)
    await session.announce_honesty()
    info = session.conversation_settings_info()
    await events._emit_safely(session, ConversationSettingsChanged(settings=info, client=client))
    shown = checked if checked is not None else "the stored value"
    later = " from the next start of this conversation" if key == "claude.effort" else ""
    await events._emit_safely(
        session, Log(message=f"{key} of this conversation set to {shown}{later} by {client}")
    )
    return info


async def set_permission_mode(session: Session, mode: str, client: str = "unknown") -> None:
    """Switch Claude Code's permission mode while the session runs (`permission_mode.set`).

    The live counterpart of Claude Code's Shift+Tab (agent/records/PLAN.md D247). Order:

        refuse? -> audit entry -> runner.set_permission_mode -> permission_mode.changed

    The audit entry comes first, as for `set_auto_escalate`: a change nobody can see
    afterwards is worse than a refused request. If Claude Code then refuses the mode, a
    second entry records that it stayed as it was. The change applies from the next tool
    call. That covers a call between turns, one inside a running turn, and one whose check
    is still running: the runner answers it by the mode at that moment (D250). The mode is
    also kept as `claude.permission_mode` of this process, so that a later start (a resume,
    a fork, a new conversation) begins in it; the project's settings are not changed.

    Args:
        session: The session.
        mode: The mode the client asked for.
        client: Name of the client that asked, for the audit entry and the event.

    Raises:
        SessionError: If the mode is not one of `SWITCHABLE_PERMISSION_MODES` (with the
            reason of `REFUSED_PERMISSION_MODES`), if `claude.require_auto_mode` is set
            and the mode is not "auto", if no session runs, or if Claude Code refused the
            mode.
        psycopg.Error: If the audit entry cannot be written; nothing was changed then.

    Side effects:
        Writes one audit entry (two if Claude Code refused), switches Claude Code's mode,
        changes `config.claude.permission_mode` and emits `permission_mode.changed` with
        the client's name, unless Claude Code's own report of the mode came first (that
        report then carries the name). A mode the session already runs in changes nothing.
    """
    if mode not in SWITCHABLE_PERMISSION_MODES:
        reason = REFUSED_PERMISSION_MODES.get(mode, "Claude Code has no such mode")
        offered = ", ".join(SWITCHABLE_PERMISSION_MODES)
        raise SessionError(f"permission mode {mode!r} refused: {reason}. calu offers {offered}.")
    if session.config.claude.require_auto_mode and mode != "auto":
        raise SessionError(
            f"permission mode {mode!r} refused: claude.require_auto_mode is set, so a step "
            "needs auto mode's classifier as well as the checkers and the session stays in "
            '"auto"'
        )
    runner = events._require_running(session)
    before = session._permission_mode
    if before == mode:
        return
    await session.store.note_setting_change(
        "permission_mode", {"mode": before}, {"mode": mode}, client
    )
    reports = session._mode_reports
    session._mode_request = (mode, client)
    try:
        await runner.set_permission_mode(mode)
    except PermissionModeChangeFailed as exc:
        await session.recorder.attempt(
            "recording that Claude Code refused a permission mode",
            session.store.note_setting_change(
                "permission_mode",
                {"mode": mode},
                {"mode": before},
                "session: Claude Code refused the change",
            ),
        )
        raise SessionError(str(exc)) from exc
    finally:
        session._mode_request = None
    session.config.claude = session.config.claude.model_copy(update={"permission_mode": mode})
    if session._mode_reports == reports:
        # Claude Code's status message has not arrived yet; it confirms the mode (and
        # changes nothing) or reports the one it really took.
        await _note_permission_mode(session, mode, client)


async def _note_permission_mode(session: Session, mode: str, client: str | None) -> None:
    """Take a permission mode as the current one and tell every client if it is new.

    Args:
        session: The session.
        mode: The mode Claude Code reported, or the one it accepted.
        client: The client that asked for it; None for Claude Code's own report.
    """
    if mode == session._permission_mode:
        return
    session._permission_mode = mode
    await events._emit_safely(session, PermissionModeChanged(mode=mode, client=client))


async def send_chat(session: Session, params: ChatSendParams) -> None:
    """Send a chat message to the main agent, or relayed to a background subagent.

    "queued" messages are read after the current turn, "inject" messages as soon as the
    running tool calls finish. A message to a subagent is wrapped in a request to the main
    agent to relay it with SendMessage and is always injected.

    A "queued" message for the main agent that is sent while a turn runs is **held** by
    calu (D283): it is listed in `chat.queue` with `held` set and written to Claude Code
    when the turn ends (`_release_held`), so that until then the user can withdraw it
    (`retract_queued`) or send it at once (`send_queued_now`). Claude reads such a
    message at the end of the turn either way. Every other message is written at once.

    Args:
        session: The session.
        params: Text, delivery and target of the message.

    Raises:
        SessionError: If no session runs, the target subagent is unknown, it is not a
            running background subagent, or the message has images and is addressed to a
            subagent.
    """
    runner = events._require_running(session)
    if params.delivery == "queued" and params.to == "main" and session._run_state.busy:
        queued = QueuedMessage(
            id=f"q{next(session._queue_ids)}",
            text=params.text,
            delivery="queued",
            to="main",
            held=True,
        )
        session._run_state.queue.append((queued, params.text))
        session._run_state.held[queued.id] = list(params.images)
        await _emit_queue(session)
        return
    priority: Literal["next", "later"] = "next" if params.delivery == "inject" else "later"
    text = params.text
    if params.images and params.to != "main":
        raise SessionError(
            "an image can be sent to the main agent only: a message to a subagent is "
            "relayed as text"
        )
    if params.to != "main":
        agent = events._find_agent(session, params.to)
        text = RELAY_TEMPLATE.format(
            name=agent.description or agent.agent_id,
            to=agent.sdk_agent_id or agent.agent_id,
            text=params.text,
        )
        priority = "next"
        # The main agent relays the user's words with SendMessage; that call is not
        # reviewed as Claude's own task for the subagent (`_reviews_task`).
        session._run_state.relays.append(params.text)
    await runner.send(text, priority, params.images)
    queued = QueuedMessage(
        id=f"q{next(session._queue_ids)}", text=params.text, delivery=params.delivery, to=params.to
    )
    session._run_state.queue.append((queued, text))
    session._run_state.written[queued.id] = session._run_state.turns_ended
    await _emit_queue(session)
    await events._mark_busy(session)


async def _emit_queue(session: Session) -> None:
    """Send `chat.queue` with the messages that Claude has not taken in yet.

    Args:
        session: The session.
    """
    await session.emit(ChatQueue(messages=[message for message, _ in session._run_state.queue]))


def _held_index(session: Session, message_id: str) -> int:
    """Find a held queued message by its id.

    Args:
        session: The session.
        message_id: The `QueuedMessage.id`.

    Returns:
        Its index in the queue.

    Raises:
        SessionError: If no queued message has that id, or calu no longer holds it (it
            was handed to Claude Code, which cannot give a message back).
    """
    for i, (queued, _) in enumerate(session._run_state.queue):
        if queued.id == message_id:
            if message_id not in session._run_state.held:
                raise SessionError(
                    "Claude Code has this message already; it can no longer be withdrawn "
                    "or sent at once"
                )
            return i
    raise SessionError(f"no queued message {message_id!r}")


async def retract_queued(session: Session, message_id: str) -> str:
    """Withdraw a message that calu still holds (`chat.retract`, D283).

    Side effects: removes it from the queue and sends `chat.queue`. Claude never sees it.

    Args:
        session: The session.
        message_id: The `QueuedMessage.id`.

    Returns:
        The user's text of the message.

    Raises:
        SessionError: As `_held_index`.
    """
    queued, _ = session._run_state.queue.pop(_held_index(session, message_id))
    session._run_state.held.pop(message_id, None)
    session._run_state.send_now.discard(message_id)
    await _emit_queue(session)
    return queued.text


def _background_subagent_runs(session: Session) -> bool:
    """Say whether a background subagent of this session is running now.

    Args:
        session: The session.

    Returns:
        True if the runner knows a subagent that was started in the background and has
        not ended. False without a runner.
    """
    if session.runner is None:
        return False
    return any(
        agent.background and agent.status == "running" for agent in session.runner.agents.values()
    )


async def _inject_held(session: Session, message_id: str) -> None:
    """Write one held message into the running turn, without stopping the turn.

    The message goes to Claude Code as a "next" message: the main agent reads it as soon
    as its running tool calls finish. It stays in the queue, no longer held, until Claude
    takes it in. A failed write is reported as a `log` error and the message is dropped
    from the queue.

    Side effects: writes to the runner; removes the message from `RunState.held` and
    `RunState.send_now`; sends `chat.queue`.

    Args:
        session: The session.
        message_id: The `QueuedMessage.id` of a held message.

    Raises:
        SessionError: As `_held_index`, or if no session runs.
    """
    runner = events._require_running(session)
    index = _held_index(session, message_id)
    queued, text = session._run_state.queue[index]
    images = session._run_state.held.pop(message_id, [])
    session._run_state.send_now.discard(message_id)
    try:
        await runner.send(text, "next", images)
    except Exception as exc:
        log.exception("sending a held message into the running turn failed")
        del session._run_state.queue[index]
        await events._emit_safely(
            session,
            Log(
                level="error",
                message=f"A queued message could not be sent ({one_line(str(exc))}): "
                f"{one_line(queued.text, 200)}",
            ),
        )
    else:
        session._run_state.queue[index] = (queued.model_copy(update={"held": False}), text)
        session._run_state.written[message_id] = session._run_state.turns_ended
    await _emit_queue(session)


async def send_queued_now(session: Session, message_id: str) -> None:
    """Send a held message at once (`chat.send_now`).

    While a background subagent runs, the turn is not stopped (requirement 91: an
    interrupt would stop the background subagents in their task). The message is written
    into the running turn (`_inject_held`), and the main agent reads it as soon as its
    running tool calls finish.

    Otherwise this is what the user's stop followed by sending the message does (D283).
    The message moves to the front of the held ones and is marked in `RunState.send_now`.
    Then the turn is interrupted (`interrupt`), and its end writes the marked messages
    alone to Claude Code (`_release_held`). The other held messages stay held, so they
    can still be sent or retracted, until the turn that the sent one starts has ended.
    If no turn runs any more, the message is written at once.

    Side effects: sends `chat.queue`; interrupts the turn unless a background subagent
    runs. An interrupt also forgets the steps counted for open escalations, wakes the held
    calls and cancels the pending subagent-result reviews without a note to Claude
    (`interrupt`).

    Args:
        session: The session.
        message_id: The `QueuedMessage.id`.

    Raises:
        SessionError: As `_held_index`, or if no session runs.
    """
    events._require_running(session)
    if session._run_state.busy and _background_subagent_runs(session):
        await _inject_held(session, message_id)
        return
    entry = session._run_state.queue.pop(_held_index(session, message_id))
    first = next((i for i, (q, _) in enumerate(session._run_state.queue) if q.held), None)
    session._run_state.queue.insert(
        len(session._run_state.queue) if first is None else first, entry
    )
    session._run_state.send_now.add(message_id)
    await _emit_queue(session)
    if not session._run_state.busy:
        await _release_held(session)
        return
    await session.interrupt()


async def _release_held(session: Session) -> None:
    """Write the next held message to Claude Code once a turn has ended (D283).

    The messages the user chose to send at once (`RunState.send_now`) are written, in
    queue order. If there are none, the oldest held message alone is written. The rest
    stay held and can still be sent at once or retracted. So no message waits in Claude
    Code's own queue ahead of one that is sent at once later.

    A written message goes as a "later" message and starts the next turn. It stays in
    the queue, no longer held, until Claude takes it in. Does nothing without held
    messages or without a running session. A failed write is reported as a `log` error
    and the message is dropped from the queue; the next held message is then written in
    its place.

    Side effects: writes to the runner; empties `RunState.send_now`; sends `chat.queue`;
    marks the session busy.

    Args:
        session: The session.
    """
    if (
        not session._run_state.held
        or session.runner is None
        or session._run_state.run_done.is_set()
    ):
        return
    runner = session.runner
    only = session._run_state.send_now & session._run_state.held.keys()
    session._run_state.send_now.clear()
    written = False
    for queued, text in list(session._run_state.queue):
        if (only and queued.id not in only) or (not only and written):
            continue
        images = session._run_state.held.pop(queued.id, None)
        if images is None:
            continue
        index = next(j for j, (q, _) in enumerate(session._run_state.queue) if q.id == queued.id)
        try:
            await runner.send(text, "later", images)
        except Exception as exc:
            log.exception("sending a held message failed")
            del session._run_state.queue[index]
            await events._emit_safely(
                session,
                Log(
                    level="error",
                    message=f"A queued message could not be sent ({one_line(str(exc))}): "
                    f"{one_line(queued.text, 200)}",
                ),
            )
            continue
        session._run_state.queue[index] = (queued.model_copy(update={"held": False}), text)
        session._run_state.written[queued.id] = session._run_state.turns_ended
        written = True
    await _emit_queue(session)
    await events._mark_busy(session)


async def _take_from_queue(session: Session, text: str) -> list[QueuedMessage]:
    """Remove the queued messages that a user message Claude took in consists of.

    Only messages written to Claude Code are candidates; a held one is not. The text is
    either one sent text or several consecutive ones that Claude Code joined into one
    message (`joined_run`). The matched messages are removed from the queue and from
    `RunState.written`, then `chat.queue` is sent. Does nothing if none match.

    Args:
        session: The session.
        text: The text of a user message that Claude took in.

    Returns:
        The removed messages as the user sent them, in queue order (each `text` is the
        user's own text, also for a message that was wrapped for a subagent); empty if
        none matched.
    """
    written = [(i, queued, sent) for i, (queued, sent) in enumerate(session._run_state.queue)]
    written = [entry for entry in written if not entry[1].held]
    run = joined_run(text, [sent for _, _, sent in written])
    if run is None:
        return []
    taken = [written[j] for j in run]
    for i, queued, _ in reversed(taken):
        del session._run_state.queue[i]
        session._run_state.written.pop(queued.id, None)
    await _emit_queue(session)
    return [queued for _, queued, _ in taken]


async def _drop_unseen(session: Session) -> None:
    """Count a turn that ended, and drop the written messages whose replay never came.

    A message written to Claude Code is taken in by the turn that runs when it is
    written, or that it starts, or else by the next turn. If its replay was not
    recognised by the end of that next turn (`_take_from_queue`), calu lost track of it:
    Claude Code took it in a shape calu does not know. It is dropped from the queue, so
    that it does not stay pending in the clients, and a `log` warning names it.

    Side effects: increments `RunState.turns_ended`; removes the dropped messages from
    `RunState.queue` and `RunState.written`; sends a `log` event for each and, if any was
    dropped, `chat.queue`.

    Args:
        session: The session.
    """
    session._run_state.turns_ended += 1
    ended = session._run_state.turns_ended
    lost = {mid for mid, at in session._run_state.written.items() if at < ended - 1}
    if not lost:
        return
    for queued, _ in [entry for entry in session._run_state.queue if entry[0].id in lost]:
        await events._emit_safely(
            session,
            Log(
                level="warning",
                message="calu did not see Claude take in a sent message and removed it "
                f"from the pending list: {one_line(queued.text, 200)}",
            ),
        )
    session._run_state.queue[:] = [e for e in session._run_state.queue if e[0].id not in lost]
    for mid in lost:
        del session._run_state.written[mid]
    await _emit_queue(session)


async def add_comment(session: Session, params: CommentAddParams) -> Comment:
    """Build a `Comment` from a selection, inject it into Claude's session and store it.

    A comment reaches Claude as a user message with priority "next", so it is read as soon
    as the running tool calls finish. The comment is also recorded in the database, where it
    can serve as training or evaluation data for the checkers.

    Args:
        session: The session.
        params: Selection, document text(s) and comment text from the client.

    Returns:
        The comment as sent to Claude.

    Raises:
        SessionError: If no session runs (the comment is then neither sent nor stored).
        ValueError: If the selection lies outside the document, or a diff comment lacks
            `before_text`.
    """
    runner = events._require_running(session)
    if params.kind == "diff":
        if params.before_text is None:
            raise ValueError("a diff comment needs before_text")
        before, after = map_selection(
            params.before_text,
            params.after_text,
            params.side,
            params.start_line,
            params.end_line,
        )
        comment = Comment(
            kind="diff",
            path=params.path,
            before=before,
            after=after,
            text=params.text,
            ref=params.ref,
        )
    else:
        after = excerpt(split_lines(params.after_text), params.start_line, params.end_line)
        comment = Comment(kind="file", path=params.path, after=after, text=params.text)
    await runner.send(format_comment(comment), "next")
    await events._mark_busy(session)
    await session.recorder.attempt(
        "storing a comment", session.store.add_comment(comment, session.context.turn_number)
    )
    return comment


async def decide_escalation(
    session: Session,
    escalation_id: str,
    decision: str,
    note: str | None,
    client: str = "",
    answer: str | None = None,
    token_sha256: str | None = None,
) -> None:
    """Resolve an open escalation from a client. Only the first decision counts.

    The decision is recorded in the `escalations` row as the resolution it is, with
    `resolved_by` saying that a client of this session decided and which one
    (agent/records/PLAN.md D28). A client needs no database login for that: it authenticates to
    the session with its token, and the session speaks to the database for it. An operator who
    resolves the row in the database instead reaches the session through `note_resolution` or
    its poll.

    The database decides first, and the step is released only by a decision it accepted:

        store.decide_escalation(...)    step                      this call
        True                            released with the answer  returns
        False (row no longer open, or   stays held; the poll      raises SessionError
          this session may not decide)  adopts what the row says
        raises, or no answer within     stays held; the poll      raises SessionError
          `STORE_DECISION_TIMEOUT_S`    adopts what the row says

    The write and the release happen in a scope shielded from cancellation, because the
    request of a client that disconnects right after sending it is cancelled. The row and
    the step must not end up saying different things. The write is bounded, so that a
    database which does not answer cannot keep every later decision out (`esc.deciding`).

    Args:
        session: The session.
        escalation_id: Id from the `escalation.request` event.
        decision: "allow" or "deny"; ignored when `answer` is given.
        note: Optional text from the user; Claude receives it with a denial.
        client: Name of the client that decided, for the record.
        answer: The answer to a question of the agent (`escalation.request` with `questions`,
            agent/records/PLAN.md D35). The call does not run; Claude receives this text as its
            result, and the row is recorded as "answered".
        token_sha256: SHA-256 of the token the deciding client authenticated with, which
            the database checks before it records the decision; None uses a token of this
            session that the store remembers.

    Raises:
        SessionError: If no escalation with this id is open (unknown, already decided, or
            another decision for it is being recorded), if the database refused the
            decision, or if the decision could not be written. In the last two cases the
            step has not been released. Also if the escalation was cancelled (stop,
            timeout, interrupt) while the decision was written: the step did not run.
    """
    try:
        await session.desk.decide(escalation_id, decision, note, client, answer, token_sha256)
    except EscalationError as exc:
        raise SessionError(str(exc)) from exc


def note_resolution(session: Session, escalation_id: int) -> None:
    """Wake the session so it reads a resolved escalation at once.

    Called with the id from an `escalation_resolved` notification (`calu.db.notify`). An
    unknown id is ignored; without this call the session notices the resolution with its
    next poll (`ESCALATION_POLL_S`).

    Args:
        session: The session.
        escalation_id: Id of the resolved `escalations` row.
    """
    session.desk.note_resolution(escalation_id)
