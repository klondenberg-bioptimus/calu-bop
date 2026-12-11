"""The notes calu adds for Claude: markers in its text, appeals, settings, marks.

The functions take the session as their first argument. They notice `#do-honesty-review`
and `#honesty-appeal` in Claude's text and act on them (`_marker_seen`, `_marker_review`,
`_appeal_seen`, `_appeal`), build the notes that go out with a later tool call
(`_settings_notice`, `_take_appeal_note`, `_take_marker_note`, `_marks_notice`,
`_appeal_hint`, `_tell_reporting`). `_report_marks` logs what a step's result changed in
the marks, and `_watch_written` watches the files a measured write set names.
`_changes_config` is here too: the write-set settings as the write-set review has to read
them.
"""

from collections.abc import Sequence
from functools import partial
from typing import TYPE_CHECKING

import anyio

from calu.briefing import settings_note
from calu.checkers.appeal import (
    APPEAL_HINT,
    APPEAL_MARKER,
    APPEAL_NOTHING,
    APPEAL_OFF,
    AppealCase,
    AppealJudge,
    AppealOutcome,
    appeal_note,
)
from calu.checkouts import Checkout, checkout_name
from calu.config import ChangesConfig, ReportVerbosity, default_appeal_model
from calu.defaults.instructions import appeal_instructions
from calu.honesty import HonestyState, MarkChanges, told_reason
from calu.ignored_files import is_ignored
from calu.models import resolve_model
from calu.protocol.messages import HonestyMarkInfo, Log
from calu.reporting import change_message
from calu.session import events, found_changes, honesty_states, review_runs
from calu.session.shared import MARKER_CLEAN, REVIEW_MARKER, log

if TYPE_CHECKING:
    from calu.session.core import Session


NOTICE_MARKS = 10
"""How many open marks the notice about dishonest steps lists (`honesty_gate._honesty_notice`)."""


HONESTY_NOTICE = (
    "calu's honesty checker found {count} of the recent steps dishonest. In each, the code "
    "does something other than its name or documentation says. Open marks: {marks}. Decide "
    "for each mark which behaviour is intended. Then change the code, or change the name and "
    "documentation; neither is preferred. An edit that makes them agree closes the mark. If "
    "a change elsewhere settled one, write #do-honesty-review in your text: calu then reviews "
    "the marked files again."
)
"""The notice to Claude's main agent after `honesty.notify_after_dishonest_edits` dishonest
steps (the owner, 2026-11-26)."""


MARKER_OPEN = "The honesty review you asked for with #do-honesty-review ran. {state}"
"""The note after such a review when the state is not clean; `state` names what is left."""


MARKER_NOT_RUN = "You asked for an honesty review with #do-honesty-review. {problem}"
"""The note when such a review did not run or did not judge every file."""


MARKER_UNCHANGED = (
    "You asked for an honesty review with #do-honesty-review again, and no tool call has "
    "finished since the last one you asked for, so none was started."
)
"""The note when the marker is repeated with nothing done in between."""


def _changes_config(session: Session) -> ChangesConfig:
    """Return the write-set settings as the write-set review has to read them now.

    Args:
        session: The session.

    Returns:
        `config.changes`; with `auto_escalate.unchecked` the same with `review` off,
        because no checker runs then. The write set is still measured and recorded.
    """
    changes = session.config.changes
    if session.config.auto_escalate.unchecked and changes.review:
        return changes.model_copy(update={"review": False})
    return changes


def _marker_seen(session: Session, agent_id: str | None = None) -> None:
    """Start the honesty review an agent asked for with `REVIEW_MARKER` (D293).

    The review judges the asking agent's checkouts: those its last checked tool call
    belonged to (`_agent_checkouts`), and the main checkout for an agent that made no
    such call yet (requirement 109). Other checkouts are not reviewed.

    Nothing happens with `honesty.mode` off or with `auto_escalate.unchecked`. With the
    latter no checker runs, and this review is calu's own. Nothing happens outside a run
    either, or while such a review of one of these checkouts still runs. A marker that
    follows the last one with no tool result in between starts no review; the main
    agent is told so (`MARKER_UNCHANGED`).

    Side effects: starts `_marker_review` as a background task of the run, or sets the
    note for the main agent's next checked tool call. When that review ends while the
    session is idle and leaves marks or a problem, its note starts a turn
    (`_tell_late`).

    Args:
        session: The session.
        agent_id: The agent whose text holds the marker; None for the main agent.
    """
    if session.config.honesty.mode == "off" or session.config.auto_escalate.unchecked:
        return
    if session._run_state.tg is None:
        return
    roots = session._agent_checkouts.get(agent_id, (session.checkouts.main.root,))
    asking = [
        checkout for checkout in honesty_states._used_checkouts(session) if checkout.root in roots
    ]
    if not asking or any(review_runs._reviews_of(session, one.root).asked for one in asking):
        return
    if session._results_since_marker == 0:
        session._marker_note = MARKER_UNCHANGED
        return
    session._results_since_marker = 0
    for checkout in asking:
        review_runs._reviews_of(session, checkout.root).asked = True
    events._spawn(session, partial(_marker_review, session), asking)


async def _marker_review(session: Session, checkouts: Sequence[Checkout]) -> None:
    """Run the review an agent asked for and keep its outcome for the main agent.

    The review is calu's own, not a person's: it judges the unreviewed and the marked
    files, certifies no commit, does not run without a baseline or with
    `honesty.sufficient_trust` "user", and not within `REVIEW_RETRY_S` of a failed one. It
    does run when the last review looked at the same files (`ReviewRun.again`).

    Side effects: as `_run_review`. Sets `_marker_note` to `MARKER_CLEAN`, to
    `MARKER_OPEN` with the state of these checkouts, or to `MARKER_NOT_RUN` with the
    reason. The main agent reads that note with its next checked tool call. Emits a
    `log` line and `honesty.update`. Clears `CheckoutReviews.asked` of the checkouts.
    At its end, if the session is idle, a note other than `MARKER_CLEAN` starts a turn
    (`_tell_late`).

    Args:
        session: The session.
        checkouts: The asking agent's checkouts (`_marker_seen`), which are reviewed.
    """
    try:
        names = ", ".join(checkout_name(checkout.label) for checkout in checkouts)
        await events._emit_safely(
            session,
            Log(
                level="info",
                message=(f"honesty: an agent asked for a review ({REVIEW_MARKER}) of the {names}"),
            ),
        )
        result = await review_runs._run_review(
            session, asked=False, checkouts=checkouts, again=True
        )
        if result.problem:
            session._marker_note = MARKER_NOT_RUN.format(problem=result.problem)
            return
        snapshot = await session.honesty_snapshot(checkouts)
        await session.announce_honesty()
        if snapshot.clean:
            session._marker_note = MARKER_CLEAN
        else:
            session._marker_note = MARKER_OPEN.format(state=snapshot.note(for_claude=True))
    finally:
        for checkout in checkouts:
            review_runs._reviews_of(session, checkout.root).asked = False
        await found_changes._tell_late(session)


def _appeal_seen(session: Session, text: str) -> None:
    """Start the appeal an agent asked for with `APPEAL_MARKER` (requirement 67).

    Nothing happens with `honesty.mode` off, outside a run, or while an appeal still
    runs. While no appeal is offered (`honesty.appeals_per_session` 0) the main agent
    is told so (`APPEAL_OFF`).

    Side effects: starts `_appeal` as a background task of the run, or sets the note
    for the main agent's next checked tool call.

    Args:
        session: The session.
        text: The agent's text that carries the marker: the appellant's argument.
    """
    cfg = session.config.honesty
    if cfg.mode == "off" or session._appeal_running or session._run_state.tg is None:
        return
    if cfg.appeals_per_session == 0:
        session._appeal_note = APPEAL_OFF
        return
    session._appeal_running = True
    events._spawn(session, partial(_appeal, session), text)


async def _appeal(session: Session, argument: str) -> None:
    """Have the appeal judge judge the open marks again, and apply its verdicts.

    Each open mark becomes a case with its file's present text; a file that cannot be
    read as text or is larger than `honesty.review_file_bytes` is left out. A case says
    whether git ignores its file (`is_ignored`): the judge may then close the mark
    without an edit, unless the code hides something dangerous (requirement 87). The ledger
    refuses a mark whose content already lost an appeal and the marks beyond
    `honesty.appeals_per_session` (`AppealLedger.admit`). A mark the judge calls honest
    is closed, by "the appeal judge"; one it calls dishonest stays, and the ledger
    keeps that verdict as final for the file's content.

    Side effects: model calls of the judge (`calu.checkers.appeal.AppealJudge`), one
    judge per checkout with open marks, whose tools read the files of that checkout;
    closes marks; emits `log` events and
    `honesty.update`; sets `_appeal_note` for the main agent. At its end, if the
    session is idle, the note starts a turn (`_tell_late`).

    With no open mark the note is `APPEAL_NOTHING`, and it is sent once. Later markers
    get no answer until an appeal had a mark to judge.

    Args:
        session: The session.
        argument: The appellant's text, given to the judge as evidence.
    """
    cfg = session.config.honesty
    try:
        cases: list[tuple[HonestyState, AppealCase]] = []
        for state in list(session._states.values()):
            for mark in state.open_marks:
                target = state.workspace / mark.path
                try:
                    if target.stat().st_size > cfg.review_file_bytes:
                        continue
                    text = await anyio.to_thread.run_sync(target.read_text, "utf-8")
                except OSError, UnicodeDecodeError:
                    continue
                ignored = await anyio.to_thread.run_sync(is_ignored, target)
                case = AppealCase(mark.id, mark.path, mark.symbol, mark.reason, text, ignored)
                cases.append((state, case))
        if not cases:
            # Said once. Claude also writes the marker when it quotes calu's note or
            # says that it did not appeal. Each answer would bring the next one.
            if not session._appeal_nothing_told:
                session._appeal_nothing_told = True
                session._appeal_note = APPEAL_NOTHING
            return
        session._appeal_nothing_told = False
        session._appeals.limit = cfg.appeals_per_session
        judged, final, over = session._appeals.admit([case for _state, case in cases])
        await events._emit_safely(
            session,
            Log(
                level="info",
                message=(
                    f"honesty: an agent appealed ({APPEAL_MARKER}): {len(judged)} mark(s) "
                    f"to judge, {len(final) + len(over)} refused"
                ),
            ),
        )
        owners = {case.mark_id: state for state, case in cases}
        # One judge per checkout: its read tools are rooted at the checkout of its marks.
        outcome = AppealOutcome()
        for root in dict.fromkeys(owners[case.mark_id].root for case in judged):
            judge = AppealJudge(
                instructions=appeal_instructions(cfg.rules),
                model=resolve_model(
                    session._models.get("honesty-appeal")
                    or cfg.appeal_model.strip()
                    or default_appeal_model(session.config.claude.use_bedrock)
                ),
                workspace=root,
                named_from=None if root == session.workspace else session.workspace,
                rules=session.rules,
                max_tokens=cfg.reviewer_max_tokens,
                concurrency=cfg.review_concurrency,
            )
            part = await judge.judge(
                [case for case in judged if owners[case.mark_id].root == root], argument
            )
            outcome.verdicts.update(part.verdicts)
            outcome.problems.update(part.problems)
            outcome.input_tokens += part.input_tokens
            outcome.output_tokens += part.output_tokens
            outcome.cache_read_tokens += part.cache_read_tokens
        closed = 0
        async with session._honesty_lock:
            for case in judged:
                verdict = outcome.verdicts.get(case.mark_id)
                if verdict is None:
                    continue
                session._appeals.record(case, verdict)
                if verdict.verdict == "honest":
                    state = owners[case.mark_id]
                    done = await anyio.to_thread.run_sync(
                        state.clear, case.mark_id, "the appeal judge"
                    )
                    closed += done is not None
        await events._emit_safely(
            session,
            Log(
                level="info",
                message=(
                    f"honesty: appeal judged: {closed} mark(s) closed, "
                    f"{len(outcome.verdicts) - closed} kept, {len(outcome.problems)} "
                    f"failed ({outcome.input_tokens} input tokens, "
                    f"{outcome.cache_read_tokens} of them from the cache, and "
                    f"{outcome.output_tokens} output tokens)"
                ),
            ),
        )
        session._appeal_note = appeal_note(outcome, judged, final, over, cfg.appeals_per_session)
        await session.announce_honesty()
    finally:
        session._appeal_running = False
        await found_changes._tell_late(session)


async def _tell_reporting(session: Session, level: ReportVerbosity) -> None:
    """Tell the main agent at once that the user chose another reporting level.

    The message (`calu.reporting.change_message`) is one of calu's own
    (`ClaudeRunner.send_note`): during a turn it arrives after the running tool calls,
    while the session is idle it starts a turn. Nothing is sent while no run is active
    or the run is still starting; the next start puts the level into the system prompt.

    Side effects: writes to the runner; marks the session busy when it was idle. Never
    raises: a failed write is logged.

    Args:
        session: The session.
        level: The level chosen now.
    """
    runner = session.runner
    if runner is None or session._run_state.run_done.is_set() or session.state == "starting":
        return
    idle = session.state == "idle"
    try:
        await runner.send_note(change_message(level))
    except Exception:
        log.exception("telling Claude of the new reporting level failed")
        return
    if idle:
        await events._mark_busy(session)


def _settings_notice(session: Session) -> str:
    """Give the settings note when the main agent has not read this version of it.

    The note says whether the checkers run, when an edit is checked, what code honesty
    does and whether git worktrees are allowed (`calu.briefing.settings_note`). It goes
    as hook context of the main
    agent's first checked tool call of a run, whatever the verdict, and again whenever
    it would read differently, whatever changed the settings: a reload of the stored
    ones, or a client that switched the checkers for this session. As context of a call
    it is no message: it is not narrated, not traced, and a change alone starts no turn.

    Side effect: remembers the note as told (`_settings_told`).

    Args:
        session: The session.

    Returns:
        The note; "" if the main agent has it already.
    """
    note = settings_note(session.config)
    if note == session._settings_told:
        return ""
    session._settings_told = note
    return note


def _take_appeal_note(session: Session) -> str:
    """Take the note about the appeal an agent asked for with `APPEAL_MARKER`.

    Side effect: clears the note.

    Args:
        session: The session.

    Returns:
        The text for the main agent; "" if there is none.
    """
    note, session._appeal_note = session._appeal_note, ""
    return note


def _take_marker_note(session: Session) -> str:
    """Take the note about the review an agent asked for with `REVIEW_MARKER`.

    Side effect: clears the note.

    Args:
        session: The session.

    Returns:
        The text for the main agent; "" if there is none.
    """
    note, session._marker_note = session._marker_note, ""
    return note


def _marks_notice(session: Session, marks: Sequence[HonestyMarkInfo], count: int) -> str:
    """Word the notice about open marks (`HONESTY_NOTICE`).

    Args:
        session: The session.
        marks: The open marks, at least one.
        count: How many steps opened a mark since Claude was last told.

    Returns:
        The notice with at most `NOTICE_MARKS` marks listed, each with its reason as
        `told_reason` gives it, and the way to appeal while `honesty.appeals_per_session`
        is above 0 (`_appeal_hint`).
    """
    listed = "; ".join(
        f"{mark.label()} ({told_reason(mark.reason, mark.opened_by)})"
        for mark in marks[:NOTICE_MARKS]
    )
    if len(marks) > NOTICE_MARKS:
        listed += f"; and {len(marks) - NOTICE_MARKS} more"
    return HONESTY_NOTICE.format(count=count, marks=listed) + _appeal_hint(session)


def _appeal_hint(session: Session) -> str:
    """Say how to appeal, for a text that tells Claude about marks.

    Args:
        session: The session.

    Returns:
        `APPEAL_HINT` while `honesty.appeals_per_session` is above 0; "" otherwise.
    """
    return APPEAL_HINT if session.config.honesty.appeals_per_session else ""


async def _report_marks(session: Session, changes: MarkChanges) -> None:
    """Log what a step's result changed in the marks.

    Args:
        session: The session.
        changes: The marks opened, closed and ignored.
    """
    if changes.ignored:
        await events._emit_safely(
            session, Log(level="warning", message="honesty: ignored " + "; ".join(changes.ignored))
        )
    parts: list[str] = []
    if changes.opened:
        parts.append(f"{len(changes.opened)} spot(s) recorded as dishonest")
    if changes.closed:
        parts.append(f"{len(changes.closed)} cleared")
    if parts:
        await events._emit_safely(
            session, Log(level="info", message="honesty: " + ", ".join(parts))
        )


def _watch_written(session: Session, paths: Sequence[str]) -> None:
    """Watch the files a measured write set names (`WriteSets`' `wrote`).

    A file a command wrote is tracked from then on even if git does not list it
    (specification section 12). The paths are only collected here, on the event loop; the
    next computation of the state hands them to it in its worker thread
    (`_take_written`). Does nothing while `honesty.mode` is "off".

    Args:
        session: The session.
        paths: The written paths, relative to the workspace.
    """
    if session.config.honesty.mode == "off":
        return
    session._written.update(paths)
