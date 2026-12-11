"""The checker agents of a session, built from its settings, and a reload of the settings.

The functions take the session as their first argument. They build the checkers of each
route, the result checker and the narrator from the configuration (`_build_route_checkers`,
`_checker`, `_result_checker`, `_narrator`, `_prompt`, `_instructions`), add the temporary
rules to the checkers' prompt (`_temporary_part`, `_follow_temporary_rules`), and create
the checkers of one step route (`_route_checkers`). `_review_checkers` runs the checkers
that review a command's write set. `apply_settings` replaces configuration, rules and
checker instructions in a running session, `set_auto_escalate` and `announce_auto_escalate`
change and announce the auto-escalation categories, and `reload_summary` reads the chat
summary again.
"""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from functools import partial
from typing import TYPE_CHECKING

import anyio
from pydantic_ai import UsageLimits

from calu import conversation_settings
from calu.checkers import (
    CheckContext,
    CheckDecision,
    Checker,
    CheckOutcome,
    Decision,
    ResultChecker,
    Route,
    Step,
    ToolPolicy,
)
from calu.config import EMPTY_CHAT_SUMMARY, AutoEscalate, CheckerConfig
from calu.context.narrator import Narrator
from calu.defaults import default_instructions
from calu.defaults.instructions import compose_instructions
from calu.gate import route_checkers
from calu.models import resolve_model
from calu.protocol.messages import AutoEscalateChanged, Log, StatusbarUpdate
from calu.run_state import PendingHonesty
from calu.session import claude_notes, dependents, events, honesty_gate, honesty_states, trace_files
from calu.session.shared import log
from calu.store import ProjectSettings
from calu.temp_rules import applies_to, prompt_part

if TYPE_CHECKING:
    from calu.session.core import Session


RULED_ROUTES = frozenset({"command", "edit", "changeset"})
"""The routes whose checkers read the temporary rules (`calu.temp_rules`; the owner chose the
command and edit checkers, and the changeset checker that reviews a commit)."""


def _instructions(session: Session, name: str) -> str:
    """Return the instructions of a checker type, with the built-in default as fallback.

    Args:
        session: The session.
        name: Checker type name ("command", "edit", "subagent-result", "narrator").

    Returns:
        The instructions from the database, or the ones shipped with calu if the database
        has no enabled checker type of that name. "" if the shipped file cannot be read
        (the error is logged).
    """
    stored = session.settings.instructions(name)
    if stored:
        return stored
    try:
        return default_instructions(name)
    except OSError:
        log.exception("reading the built-in %s instructions failed", name)
        return ""


def _prompt(session: Session, route: str, name: str) -> str:
    """Return a checker's full prompt: calu's system part, the user's part, the rules (D181).

    Args:
        session: The session.
        route: The checker's route ("command", "edit", "changeset", "subagent").
        name: The checker type, whose stored instructions are the user's part.

    Returns:
        The prompt `compose_instructions` builds. For the honesty checker it holds the
        configured honesty rules. For the other checkers of the command, edit and
        changeset routes it holds the part about other checkouts in every mode, and the
        part about unverified code while `honesty.mode` is on. The temporary rules that
        apply follow it (`_rules_part`).
    """
    prompt = compose_instructions(
        route,
        _instructions(session, name),
        session.config.honesty.rules,
        honesty_state=session.config.honesty.mode != "off",
        name=name,
    )
    if route in RULED_ROUTES and name != "honesty" and session._rules_part:
        prompt += "\n" + session._rules_part
    return prompt


def _result_checker(session: Session) -> ResultChecker:
    """Build the subagent result checker from the configuration as it is now.

    The start and every reload build the checker here, so that its model, instructions,
    limits and effort always come from the same configuration (agent/records/PLAN.md D135).

    Args:
        session: The session.

    Returns:
        The checker.
    """
    cfg = session.config.subagent_checker
    return ResultChecker(
        instructions=_prompt(session, "subagent", "subagent-result"),
        model=resolve_model(session._models.get("subagent") or cfg.model),
        usage_limits=UsageLimits(
            request_limit=cfg.request_limit, output_tokens_limit=cfg.output_tokens_limit
        ),
        max_tokens=cfg.max_tokens,
        effort=cfg.effort,
    )


def _checker(session: Session, name: str, cfg: CheckerConfig) -> Checker:
    """Create one step checker from its database definition and configuration.

    Args:
        session: The session.
        name: The name of any checker type of a route ("command", "edit", "honesty", a
            further checker of the database such as "security").
        cfg: Model and limits from the configuration.

    Returns:
        The checker.
    """
    definition = session.settings.checkers.get(name)
    route = definition.route if definition is not None else name
    return Checker(
        name=name,
        instructions=_prompt(session, route, name),
        model=resolve_model(session._models.get(name) or cfg.model),
        workspace=session.workspace,
        rules=session.rules,
        times=session.step_times,
        effort=cfg.effort,
        usage_limits=UsageLimits(
            request_limit=cfg.request_limit, output_tokens_limit=cfg.output_tokens_limit
        ),
        max_tokens=cfg.max_tokens,
    )


@asynccontextmanager
async def _checking_scope(session: Session) -> AsyncGenerator[None]:
    """Count one checker or narrator call as in flight while the block runs.

    The one place that raises and lowers the "checking" count, so that every raise has
    exactly one lowering, also when the block is cancelled or raises.

    Side effects: updates the session state on entry and on exit (`_refresh_state`).

    Args:
        session: The session.

    Yields:
        Nothing; the count is raised while the block runs.
    """
    session._run_state.checking += 1
    try:
        await events._refresh_state(session)
        yield
    finally:
        session._run_state.checking -= 1
        with anyio.CancelScope(shield=True):
            await events._refresh_state(session)


def _build_route_checkers(session: Session) -> dict[Route, list[Checker]]:
    """Create the checkers of the command, edit and changeset routes.

    Side effects: sets `_rules_part` to the temporary rules' part of their prompts at this
    moment (`_temporary_part`), which `_prompt` appends.

    Args:
        session: The session.

    Returns:
        Route -> its checkers (`_route_checkers`). In both settings of
        `honesty.judging` the edit route has its honesty checker, so an edit of the edit
        tools is judged before it is written and can be refused (requirement 80). With
        "units" only files changed otherwise (shell commands, the user's saves) are
        judged from the queue (`_note_change`).
    """
    session._rules_part = _temporary_part(session)
    edit = _route_checkers(session, Route.EDIT, session.config.edit_checker)
    return {
        Route.COMMAND: _route_checkers(session, Route.COMMAND, session.config.command_checker),
        Route.EDIT: edit,
        Route.CHANGESET: _route_checkers(
            session, Route.CHANGESET, session.config.changeset_checker
        ),
    }


def _temporary_part(session: Session) -> str:
    """Render the temporary rules that apply to this session now, for the checkers' prompts.

    Args:
        session: The session.

    Returns:
        `calu.temp_rules.prompt_part` of the loaded rules of its scope (`applies_to`, with
        the conversation this session runs); "" when none applies.
    """
    mine = [
        rule for rule in session.settings.temporary_rules if applies_to(rule, session.session_id)
    ]
    return prompt_part(mine, datetime.now(UTC))


def _follow_temporary_rules(session: Session) -> None:
    """Rebuild the route checkers when the temporary rules' part of their prompts changed.

    The settings are loaded again when a rule is added or removed; a rule that expires, or
    the conversation that becomes known after the start, changes the part without a load.
    So this compares before every check. Side effects: as `_build_route_checkers`, when the
    part differs from the one the checkers have.

    Args:
        session: The session.
    """
    if _temporary_part(session) != session._rules_part:
        session.checkers = _build_route_checkers(session)


def _route_checkers(session: Session, route: Route, cfg: CheckerConfig) -> list[Checker]:
    """Create every enabled checker of one step route (`calu.gate.route_checkers`).

    Args:
        session: The session.
        route: The step route.
        cfg: Model and limits for the route's own checker, from the configuration (D51).

    Returns:
        One checker per enabled definition, the route's own first; never empty.
    """
    return route_checkers(route, cfg, session.settings.checkers, partial(_checker, session))


def _narrator(session: Session) -> Narrator | None:
    """Create the narrator if narration is on.

    Args:
        session: The session.

    Returns:
        The narrator with the stored narrator instructions, or None if
        `context.narrate` is off.
    """
    if not session.config.context.narrate:
        return None
    return Narrator(
        instructions=_instructions(session, "narrator"),
        model=resolve_model(
            session._models.get("narrator") or session.config.context.narrator_model
        ),
    )


async def _review_checkers(
    session: Session,
    route: Route,
    step: Step,
    context: CheckContext,
    extra: str = "",
    *,
    extra_cut: bool = False,
) -> tuple[CheckDecision, list[tuple[Checker, CheckOutcome]]]:
    """Run the checkers that review a command's write set, with the honesty state.

    Like `StepGate.run_checkers`, with two additions while `honesty.mode` is not "off". The
    checkers get the note of the honesty state. The marks of a honesty checker among them
    are recorded at once, because the command has already run (`_apply_record`). Marks in
    the answer of any other checker are ignored (agent/records/PLAN.md D224).

    A change the checkers deny is undone, so the marks of a DENY, which name that change,
    are not recorded. A mark's path is read from the checkout at which the checkers' read
    tools were rooted (`_step_root`), as for the checkers of a call.

    Args:
        session: The session.
        route: The route whose checkers run (the changeset route).
        step: The command that wrote the change.
        context: The cached context for the checkers.
        extra: The prompt block with the write set.
        extra_cut: True if `extra` does not show all of the change.

    Returns:
        What `StepGate.run_checkers` returned.

    Raises:
        Exception: In the modes "enforce" and "enforce-commit", whatever `_gate_honesty`
            raised; the review of the write set then escalates.
    """
    state = await honesty_gate._gate_honesty(session, step)
    if state is not None:
        step = step.model_copy(update={"notes": [*step.notes, state.note()]})
    decision, runs = await session.gate.run_checkers(
        route, step, context, extra, extra_cut=extra_cut
    )
    if state is not None and decision.decision is not Decision.DENY:
        pending = PendingHonesty(
            marks=[
                (checker.name, list(run.decision.marks_dirty), list(run.decision.marks_clean))
                for checker, run in runs
                if checker.judges_honesty and (run.decision.marks_dirty or run.decision.marks_clean)
            ]
        )
        if pending.marks:
            # Read the marks' paths from the checkout the gate rooted the tools at.
            pending.marks_root = await anyio.to_thread.run_sync(
                partial(honesty_states._step_root, session), step
            )
            await honesty_gate._apply_record(session, pending)
    return decision, runs


async def reload_summary(session: Session) -> None:
    """Read the chat summary again, in case an operator corrected it.

    See agent/records/PLAN.md D40.

    The summary is part of what steers the checkers. It is the conversation they read for
    everything older than the unfolded turns, so a wrong one is worth correcting by hand
    (`calu summary --edit`, or the web interface). The settings reload of `calu.run` calls
    it after `apply_settings`, for a `config_changed` notification; a changed summary
    reaches the next check.

    An empty answer from the store means "this session has no summary row", and the session
    then holds the placeholder it started with rather than an older text: a row deleted out
    of band must not leave the checkers reading a summary that is gone (D114). Emptying a
    summary **through calu** is refused on purpose (`calu.admin.set_chat_summary`), because
    the text covers turns that have left the recent window and an empty one would hide them
    rather than summarize them.

    Side effects: replaces `context.summary` and emits a `log` event when it changed.
    Never raises: a failed read is logged and the summary stays as it is. A summary the
    session itself replaced while the read was under way is kept.

    Args:
        session: The session.
    """
    before = session.context.summary
    try:
        stored = await session.store.load_summary()
    except Exception as exc:
        log.warning("could not read the chat summary again: %s", exc)
        return
    if session.context.summary != before:
        # The session folded turns into a new summary while the read was under way; what
        # was read is older than what the session holds and is about to store.
        return
    wanted = stored or EMPTY_CHAT_SUMMARY
    if wanted == session.context.summary:
        return
    session.context.summary = wanted
    message = (
        "the chat summary was changed; the checkers see the new one"
        if stored
        else "the chat summary was cleared; the checkers no longer read folded turns"
    )
    await events._emit_safely(session, Log(level="info", message=message))


async def set_auto_escalate(session: Session, auto: AutoEscalate, client: str = "unknown") -> None:
    """Replace the auto-escalation categories, record who did it, tell every client.

    Takes effect from the next check on: a step already waiting for a decision keeps the
    escalation it has. The change lives in the running session only. It is not written to
    the project's settings, so a restart goes back to what `calu config` holds. A reload of
    the settings keeps it, unless the stored categories themselves changed
    (`apply_settings`). Switching a category off weakens the session, so the change goes
    into the audit log with the name of the client that asked for it (agent/records/PLAN.md
    D43). A change that changes nothing is not recorded.

    Args:
        session: The session.
        auto: The categories that must wait for a human whatever the checker decided.
        client: Name of the client that asked, for the audit entry.

    Raises:
        psycopg.Error: If the audit entry cannot be written; the setting is then unchanged,
            because a change nobody can see afterwards is worse than a refused request.

    Side effects:
        Writes an audit entry and emits `auto_escalate.changed` (errors of the client sink
        are logged, not raised).
    """
    before = session.config.auto_escalate
    if before == auto:
        return
    await session.store.note_setting_change(
        "auto_escalate", before.model_dump(), auto.model_dump(), client
    )
    session.config.auto_escalate = auto
    await events._emit_safely(session, AutoEscalateChanged(settings=auto))


async def announce_auto_escalate(session: Session, before: AutoEscalate) -> None:
    """Record and announce auto-escalation categories that a settings reload changed.

    `apply_settings` is synchronous and can neither write nor emit, so the caller that
    reloaded the settings calls this afterwards with what the categories were before.

    Args:
        session: The session.
        before: The categories the session used before the reload.

    Raises:
        psycopg.Error: If the audit entry cannot be written. Unlike `set_auto_escalate` the
            setting is already in force, because the project's configuration is the source
            of truth for a reload.

    Side effects:
        Writes an audit entry and emits `auto_escalate.changed` (errors of the client sink
        are logged, not raised).
    """
    auto = session.config.auto_escalate
    if before == auto:
        return
    await session.store.note_setting_change(
        "auto_escalate", before.model_dump(), auto.model_dump(), "session: reloaded settings"
    )
    await events._emit_safely(session, AutoEscalateChanged(settings=auto))


def apply_settings(session: Session, settings: ProjectSettings) -> None:
    """Replace configuration, rules and checker instructions (after `config_changed`).

    Takes effect from the next tool call on: the checkers rebuild their agents when their
    instructions change, and the rules object is replaced as a whole. Changed `locking`
    settings apply to the calls whose check begins afterwards (`CallLocks.reconfigure`). The
    settings of the running Claude session itself (model, effort, permission mode) are not
    changed, because Claude Code reads them when the session starts; they apply to the next
    `start`. The exception is `claude.report_verbosity`: a changed level is taken over,
    and during a run Claude hears of it at once (`_tell_reporting`). A changed `traces`
    section ends the running trace file and, if tracing is on, starts a new one
    (`_follow_traces`). A changed `statusbar.lines` is sent to the
    clients at once as `statusbar.update`, while a run is active. During a run the
    language servers are warmed in the background if the new settings ask for it and
    they were not warmed yet (`_warm_servers`).

    The auto-escalation categories follow the stored ones only when the stored ones
    changed. A client may have chosen other categories for this session
    (`set_auto_escalate`), and a reload for another setting must not undo that choice.

    The settings the conversation holds itself (`calu.conversation_settings`) are laid
    over the loaded ones, so a reload does not undo them either: the honesty mode, the
    way of judging and the reporting level of the conversation win over the stored ones.

    When `honesty.mode`, `honesty.judging` or the unchecked level differ afterwards, one
    line with the old and the new values goes to the debug log at level INFO.

    Args:
        session: The session.
        settings: The newly loaded settings.
    """
    laid = conversation_settings.apply(settings.config, session._own_settings)
    claude = session.config.claude
    reporting = laid.claude.report_verbosity
    if reporting != claude.report_verbosity:
        claude = claude.model_copy(update={"report_verbosity": reporting})
        events._spawn(session, partial(claude_notes._tell_reporting, session), reporting)
    traced = trace_files._trace_settings(session)
    auto = session.config.auto_escalate
    lines = session.config.statusbar.lines
    if settings.config.auto_escalate != session.settings.config.auto_escalate:
        auto = settings.config.auto_escalate
    session.settings = settings
    before = (
        session.config.honesty.mode,
        session.config.honesty.judging,
        session.config.auto_escalate.unchecked,
    )
    session.config = laid.model_copy(update={"claude": claude, "auto_escalate": auto})
    now = (
        session.config.honesty.mode,
        session.config.honesty.judging,
        session.config.auto_escalate.unchecked,
    )
    if now != before:
        session._debug.info(
            f"honesty: settings changed: honesty.mode {before[0]} -> {now[0]}, "
            f"honesty.judging {before[1]} -> {now[1]}, unchecked {before[2]} -> {now[2]}"
        )
    if session.config.statusbar.lines != lines and session._run_state.tg is not None:
        # The clients size the status bar by this number: they hear of it now, not only
        # with the next status text. Outside a run nothing is sent: a client that
        # attaches later reads the number from the snapshot.
        events._spawn(
            session,
            partial(events._emit_safely, session),
            StatusbarUpdate(**session.statusbar.info().model_dump()),
        )
    # Honesty may have been switched on, or its way of judging changed: the language
    # servers are warmed now, if the new settings ask for it and a run is active.
    events._spawn(session, partial(dependents._warm_servers, session))
    session.rules = settings.rules
    session.policy = ToolPolicy(
        overrides=session.config.tool_routes, default=session.config.default_route
    )
    session.context.config = session.config.context
    # Locking follows a changed setting from the next call whose check begins (D276).
    session.locks.reconfigure(session.config.locking)
    # Rebuilt rather than updated in place: a route carries a list now (D81), so a checker
    # row added, removed or disabled while the session runs takes effect at the next step,
    # as its instructions and its model already did. The code tools of the new checkers
    # follow the new read deny lists, because `_checker` passes the current rules.
    session.checkers = _build_route_checkers(session)
    # Rebuilt like the route checkers above, so that its limits and its effort follow a
    # changed configuration as its model and its instructions always did (D135).
    session.result_checker = _result_checker(session)
    if session.config.context.narrate:
        if session.narrator is None:
            session.narrator = _narrator(session)
        else:
            session.narrator.instructions = _instructions(session, "narrator")
            if "narrator" not in session._models:
                session.narrator.model = resolve_model(session.config.context.narrator_model)
    else:
        session.narrator = None
    trace_files._follow_traces(session, traced)
