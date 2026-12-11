"""The honesty review of a session: when it runs, what it judges, its result.

The functions take the session as their first argument. A write schedules a background
review of its checkout (`_note_change`, `_review_changes`); the gate and the clients ask
for one (`_gate_review`, `honesty_review`, `request_review`). `_run_review` runs the
reviews of several checkouts at the same time, one per checkout (`_review_checkout`,
`_review_once`). `_review_plan` and `_unit_plans` say what is judged, `_reviewer` builds
the reviewer agent, `_apply_review` applies its verdicts, and `_follow_units` records the
code that uses a unit whose contract changed.
"""

import functools
import re
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

import anyio
from pydantic_ai import UsageLimits

from calu import debuglog
from calu.change_queue import ChangeQueue
from calu.checkers import Step
from calu.checkers.honesty_review import HonestyReviewer, ReviewOutcome, batches
from calu.checkers.unit_check import UnitOutcome, UnitReviewer
from calu.checkouts import Checkout, checkout_name
from calu.config import default_model
from calu.defaults.instructions import review_instructions, unit_check_instructions
from calu.dependents import ContractChange
from calu.honesty import (
    NOTE_PATH_CHARS,
    FileReview,
    FileSeen,
    HonestyMark,
    HonestyState,
    MarkChanges,
    Reviewed,
    ReviewFile,
    ReviewPlan,
    resolve_commit,
    shown,
    told_reason,
)
from calu.models import resolve_model
from calu.protocol.messages import HonestyReviewResult, Log
from calu.session import (
    claude_notes,
    configuration,
    dependents,
    events,
    found_changes,
    honesty_gate,
    honesty_states,
)
from calu.session.shared import CheckoutReviews, ReviewRun, SessionError, _add_changes, log
from calu.unit_ledger import UnitChange, UnitPlan
from calu.unit_texts import own_texts

if TYPE_CHECKING:
    from calu.session.core import Session


REVIEW_CERTIFIER = "calu honesty review"
"""Who an honesty review records as the certifier of what it verified."""


REVIEW_RETRY_S = 60.0
"""How long after a failed honesty review (model error, timeout, malformed answer) calu starts
no review by itself: the steps that need one in that time get the failure as their answer and
are escalated. A person's request runs a review at any time."""


REVIEW_PASSES = 3
"""How many reviews one request runs at most, one after the other: a further one follows a
review that dropped results because files changed while it ran, and a review that another
caller started before this request."""


CHANGE_REVIEW_FOUND = (
    "calu judged the files that changed for honesty. Recorded as dishonest: {marks}. In "
    "each, the code does something other than its name or documentation says, or could not "
    "be judged. Decide which behaviour is intended, then change the code, or change the "
    "name and documentation; neither is preferred. A later change that makes them agree "
    "closes the mark."
)
"""The note to Claude after a background review of changed files opened marks
(`review_runs._review_changes`). It goes to the agent that last edited or ran a command in the
worktree of the marked files. When that agent is not known, it goes to the main agent."""


CHANGE_REVIEW_WHY = (
    " You get this note because you were the last agent that edited or ran a command in "
    "the worktree of these files."
)
"""What `CHANGE_REVIEW_FOUND` ends with for a subagent."""


REVIEW_ROUNDS = 3
"""How many rounds one honesty review has at most with `honesty.judging` "units": the changed
files, then twice the code that uses a unit whose contract the round before found changed."""


QUEUE_WAIT_S = 60.0
"""How long the result of a write waits for the background review when `honesty.
queue_capacity` changed files are not judged yet (`review_runs._note_change`)."""


def _some(items: Sequence[str]) -> str:
    """Join the first five of a list of names for a sentence a person reads.

    Args:
        items: The names, each cut to `NOTE_PATH_CHARS` characters.

    Returns:
        E.g. "a.py; b.py; c.py; d.py; e.py; and 3 more" for eight names.
    """
    rest = f"; and {len(items) - 5} more" if len(items) > 5 else ""
    return "; ".join(shown(one, NOTE_PATH_CHARS) for one in items[:5]) + rest


def _gone_review(checkout: Checkout) -> HonestyReviewResult:
    """Answer for the honesty review of a checkout that git no longer lists.

    Args:
        checkout: The removed checkout.

    Returns:
        A review that did not run (`ran` False), with a problem that names the checkout and
        nothing for a person to do (`needs_person` False).
    """
    name = checkout_name(checkout.label)
    return HonestyReviewResult(
        ran=False, problem=f"The honesty review ended: git no longer lists the {name}."
    )


def _combined_result(
    results: Sequence[tuple[Checkout, HonestyReviewResult]],
) -> HonestyReviewResult:
    """Combine the answers of the honesty reviews of several checkouts into one.

    Args:
        results: (checkout, its review's answer), in the order to report them; not empty.

    Returns:
        One answer:

        - `ran` is True if at least one review's result was applied.
        - `problem` holds the problems of the reviews that had one, each after the name of
          its checkout, e.g. "In the worktree b: ...". It is "" if none had a problem.
        - `needs_person` is True if a review with a problem said so.
    """
    problems = [
        f"In the {checkout_name(checkout.label)}: {result.problem}"
        for checkout, result in results
        if result.problem
    ]
    return HonestyReviewResult(
        ran=any(result.ran for _checkout, result in results),
        problem=" ".join(problems),
        needs_person=any(result.needs_person for _checkout, result in results if result.problem),
    )


def _reviews_of(session: Session, root: Path) -> CheckoutReviews:
    """Return what the session keeps about the honesty reviews of one checkout.

    Side effects: creates the record at the first call for a checkout.

    Args:
        session: The session.
        root: The checkout's root.

    Returns:
        The record, which the caller changes in place.
    """
    return session._reviews.setdefault(root, CheckoutReviews())


def _changes_of(session: Session, root: Path) -> ChangeQueue[Path]:
    """Return the queue of background reviews of one checkout's changed files.

    Side effects: creates the queue at the first call for a checkout. Its review is
    `_review_changes`.

    Args:
        session: The session.
        root: The checkout's root.

    Returns:
        The queue.
    """
    queue = session._changes.get(root)
    if queue is None:
        queue = ChangeQueue[Path](
            partial(_review_changes, session), session.config.honesty.settle_s
        )
        session._changes[root] = queue
    return queue


def _review_pending(session: Session, roots: Iterable[Path]) -> bool:
    """Say whether a review may still change the marks of some checkouts.

    Args:
        session: The session.
        roots: The roots of the checkouts, a step's for example.

    Returns:
        True if an honesty review runs for one of them, or a review that an agent asked
        for has not ended. With `honesty.judging` "units", a background review of changed
        files that is due or running counts too. A review of any other checkout does not
        count.
    """
    units = _judges_units(session)
    for root in roots:
        reviews = session._reviews.get(root)
        if reviews is not None and (reviews.running or reviews.asked):
            return True
        queue = session._changes.get(root)
        if units and queue is not None and queue.busy:
            return True
    return False


def _judges_units(session: Session) -> bool:
    """Say whether changed files are judged from the queue, not edit by edit.

    Args:
        session: The session.

    Returns:
        True with `honesty.judging` "units" while `honesty.mode` is not "off" and
        checkers run (not `auto_escalate.unchecked`).
    """
    cfg = session.config.honesty
    return (
        cfg.judging == "units" and cfg.mode != "off" and not session.config.auto_escalate.unchecked
    )


async def _note_change(session: Session, roots: Collection[Path]) -> None:
    """Have the changed files of some checkouts reviewed in the background.

    Called after a write: the result of an edit tool or a command, a save of the user.
    Each checkout has its own queue (`_changes_of`), so only the written checkouts are
    reviewed, and each by itself. It does nothing unless `_judges_units` holds
    (`honesty.judging` "units"). It also does nothing outside a run or for no checkout.

    With `honesty.queue_capacity` or more changed files not judged yet, this waits for
    the running background reviews of these checkouts first, at most `QUEUE_WAIT_S`
    in all. That is the only wait a write gets from honesty.

    Side effects: for each checkout, starts `ChangeQueue.work` as a background task of
    the run if none runs for it. The review of a checkout then starts
    `honesty.settle_s` after the last such call for it. Writes a line per checkout to
    the debug log at level INFO.

    Args:
        session: The session.
        roots: The roots of the checkouts the write changed.
    """
    if not roots or not _judges_units(session) or session._run_state.tg is None:
        return
    cfg = session.config.honesty
    queues = [_changes_of(session, root) for root in dict.fromkeys(roots)]
    if session._honesty_sent.unreviewed_count >= cfg.queue_capacity:
        with anyio.move_on_after(QUEUE_WAIT_S):
            for queue in queues:
                if queue.busy:
                    await queue.empty()
    for root, queue in zip(dict.fromkeys(roots), queues, strict=True):
        queue.settle_s = cfg.settle_s
        was_busy = queue.busy
        if queue.note([root]):
            events._spawn(session, queue.work)
        session._debug.info(
            f"honesty: a write changed {events._debug_place(session, root)}: review due in "
            f"{cfg.settle_s:g} s"
            + ("; a review was due or running already, its due time moved" if was_busy else "")
        )


async def changes_judged(session: Session) -> None:
    """Wait until no background review of changed files is due or running.

    For a caller that wants the honesty state after the writes so far were judged: a
    test, or a client that shows the state.

    Returns at once with `honesty.judging` "edits", where no such review exists. Also
    returns when the run has ended: a review that was due then is not started.

    Args:
        session: The session.
    """
    while not session._run_state.run_done.is_set():
        busy = [queue for queue in list(session._changes.values()) if queue.busy]
        if not busy:
            return
        await busy[0].empty()
        await anyio.sleep(0.01)


async def _review_changes(session: Session, roots: frozenset[Path]) -> None:
    """Review the changed files now and tell Claude about new marks (`ChangeQueue`).

    The review is calu's own (`_run_review`, not asked for by a person). It judges the
    unreviewed and the marked files of the checkout that was written to
    (`_note_change`), not those of every checkout. Each checkout has its own queue
    (`_changes_of`), so `roots` holds one root. A mark that is open afterwards and
    that Claude was not told about becomes part of a note. The note goes to the agent
    that last edited or ran a command in the worktree of the marked file
    (`WriteLog.last_agent`). It goes to the main agent when no such agent is known or
    when that agent is a subagent that has ended (`_add_remark`). The marks'
    reasons in it are given as `told_reason` gives them.

    Side effects: as `_run_review`; adds to `_remarks` and `_marks_told`. After it added
    notes, and after a failure, the waiting notes start a turn if the session is idle
    (`_tell_late`). When no checkout of `roots` is in the scope, when the review reports
    a problem, or when no new mark is open, it adds no note; `_tell_late` still runs and
    starts a turn only if notes wait. The review and the notes are done by
    `_review_and_note`, which writes to the debug log. Never raises: a failure is
    logged.

    Args:
        session: The session.
        roots: The roots of the checkouts to review. A root that is no longer in the
            honesty scope (`_used_checkouts`) is left out.
    """
    try:
        await _review_and_note(session, roots)
    except Exception:
        log.exception("the background review of changed files failed")
    await found_changes._tell_late(session)


async def _review_and_note(session: Session, roots: frozenset[Path]) -> None:
    """Review the changed files of some checkouts and add a note per agent for new marks.

    `_review_changes` calls it before `_tell_late`, and its docstring has the rules. It
    returns without a note when no checkout of `roots` is in the scope, when the review
    reports a problem, or when no new mark is open.

    Side effects: as `_run_review`; adds to `_remarks` and `_marks_told`. Writes to the
    debug log at level INFO when the review begins, and when no written checkout is in
    the scope.

    Args:
        session: The session.
        roots: The roots of the checkouts to review.

    Raises:
        Exception: Whatever the review or the honesty state raised.
    """
    chosen = [
        checkout for checkout in honesty_states._used_checkouts(session) if checkout.root in roots
    ]
    if not chosen:
        session._debug.info("honesty: background review: no written checkout in the scope")
        return
    places = ", ".join(events._debug_place(session, checkout.root) for checkout in chosen)
    session._debug.info(f"honesty: background review begins in {places}")
    result = await _run_review(session, asked=False, checkouts=chosen)
    if result.problem:
        return
    snapshot = await session.honesty_snapshot()
    new = [
        mark
        for mark in snapshot.marks
        if (mark.path, mark.symbol, mark.reason) not in session._marks_told
    ]
    if not new:
        return
    session._marks_told.update((mark.path, mark.symbol, mark.reason) for mark in new)

    def recipients() -> dict[str | None, list[HonestyMark]]:
        """Sort the new marks by the agent that is told (for a worker thread).

        Returns:
            Agent id -> its marks: the last agent of the worktree of each marked
            file (`WriteLog.last_agent`), None (the main agent) where none is known.
        """
        sorted_marks: dict[str | None, list[HonestyMark]] = {}
        for mark in new:
            checkout = session.checkouts.of(session.workspace / mark.path)
            worker = session._run_state.writes.last_agent(
                checkout.root if checkout is not None else None
            )
            agent = worker.agent if worker is not None else None
            sorted_marks.setdefault(agent, []).append(mark)
        return sorted_marks

    try:
        told = await anyio.to_thread.run_sync(recipients)
    except Exception:
        log.exception("finding the agents for a review's marks failed")
        told = {None: list(new)}
    for agent, marks in told.items():
        found_changes._add_remark(
            session,
            agent,
            CHANGE_REVIEW_FOUND.format(
                marks="; ".join(
                    f"{mark.label()} ({told_reason(mark.reason, mark.opened_by)})" for mark in marks
                )
            )
            + (CHANGE_REVIEW_WHY if agent is not None else "")
            + claude_notes._appeal_hint(session),
        )


async def honesty_review(
    session: Session,
    *,
    asked: bool = False,
    wait_s: float | None = None,
    checkouts: Sequence[Checkout] | None = None,
) -> str:
    """Run the honesty review: judge the unreviewed and the marked files.

    The review is specified in `agent/records/notes/honesty-spec.md`, section 4.

    `_run_review` has the steps and returns more; this returns its problem only. The
    gate's callback is `_gate_review`, and `request_review` calls `_run_review` itself.

    Args:
        session: The session.
        asked: True when a person asked for the review.
        wait_s: The longest time to wait for the review's end, in seconds; None waits
            until it ends.
        checkouts: The checkouts whose files are judged (the step's, D251); None for
            the honesty scope (`_used_checkouts`).

    Returns:
        "" if a review ran and judged every file it had to (the caller then reads the
        state again); otherwise one sentence saying why none ran, why it failed, which
        files it could not judge, or that it is still running. Never raises.
    """
    return (await _run_review(session, asked, wait_s, checkouts)).problem


async def _gate_review(session: Session, step: Step, wait_s: float | None) -> tuple[str, bool]:
    """Run the honesty review for a step that needs a clean state (the gate's callback).

    Side effects: for a shell command in the mode "enforce" with
    `honesty.exclude_ignored` off (`_watches_ignored`), it first watches every file the
    command names that git ignores (`_watch_ignored`). The review then judges those files, and
    they stay watched afterwards. A failure of that watch is logged and the review runs
    anyway. Then as `_run_review`, for the checkouts of the step.

    Args:
        session: The session.
        step: The tool call.
        wait_s: The longest time to wait for the review's end, in seconds; None waits
            until it ends.

    Returns:
        (the problem as `honesty_review` returns it; True if only a person can settle
        it, `HonestyReviewResult.needs_person`). Never raises.
    """
    if honesty_gate._watches_ignored(session, step):
        try:
            await anyio.to_thread.run_sync(partial(honesty_gate._watch_ignored, session), step)
        except Exception:
            log.exception("watching the ignored files a command names failed")
    result = await _run_review(session, False, wait_s, session.step_checkouts(step))
    return result.problem, result.needs_person


async def _run_review(
    session: Session,
    asked: bool,
    wait_s: float | None = None,
    checkouts: Sequence[Checkout] | None = None,
    again: bool = False,
) -> HonestyReviewResult:
    """Run one honesty review, or say why none runs (specification section 4).

        the plan         `HonestyState.review_plan`: the unreviewed and the marked files,
                         each read once; more than `honesty.review_max_files` -> no review
        without a model  a file whose change is whitespace only is verified
        the reviewer     `calu.checkers.honesty_review.HonestyReviewer`: batches of
                         `honesty.review_batch_files`, `honesty.review_concurrency` at a
                         time, `honesty.review_timeout_s` in all; a failure verifies nothing
        the result       `HonestyState.apply_current_review`: an honest file is verified
                         at the content the reviewer was shown and stored with the source
                         "review"; findings replace the file's marks; "review required"
                         is cleared when no mark is open
        no baseline      only when a person asked: every file is judged whole; if HEAD
                         then records only verified contents, HEAD is certified with
                         the source of those verifications (`_certify_reviewed`).
                         A review nobody asked for does not run without a baseline and
                         certifies nothing

    Each checkout is reviewed by itself (requirement 109). Its review uses its own
    baseline and a reviewer whose read tools are rooted at it. It has its own record of
    the last review and of a failure (`CheckoutReviews`). At most one review runs per checkout:
    a caller that finds one running there waits for it. The reviews of several
    checkouts run at the same time, and this call waits for all of them
    (`_review_checkout` each).

    A review nobody asked for whose plan holds no file at all ends at once, without a
    model call and without a `log` line, as one that ran. That is the usual case after
    a write of the edit tools, which the honesty checker verified before the write.

    A review that the gate asks for does not run when the last review looked at
    everything it would read (`calu.honesty.Reviewed.covers`: every file with the same
    content and marks, the same baseline); the last answer is then given again. It does
    not run within `REVIEW_RETRY_S` of a failed review either; the caller gets that failure
    as its answer.
    A review a person asks for runs anyway. With `honesty.sufficient_trust` "user" a
    review verifies no file, so only a person's request starts one (its findings and the
    clearing of "review required" still apply).

    A worktree outside the session directory is reviewed like every other checkout.

    One request runs up to `REVIEW_PASSES` reviews per checkout, within `wait_s`:

        the review dropped results because files
        changed while it ran                        -> a further review reads those files
        the caller waited for a review that another
        caller started (except: a person waited
        for a review a person asked for)            -> a further review for this caller,
                                                       which the rules above may answer
                                                       without a model call

    While the session runs, the review is a task of the session, not of its caller: a
    caller that stops waiting (`wait_s`, or the gate's own time limit) leaves the review
    running, and its result is applied when it ends. A running review ends with the run.

    Side effects: model calls; changes `self.honesty`; writes verified contents and
    possibly a trusted commit to the database; emits `honesty.update` when the review
    starts and ends (`review_running`) and `log` events with its progress and outcome.

    Args:
        session: The session.
        asked: True when a person asked for the review.
        wait_s: The longest time to wait for the review's end, in seconds; None waits
            until it ends.
        checkouts: The checkouts whose files are judged; None for the honesty scope
            (`_used_checkouts`).
        again: True when an agent asked with `REVIEW_MARKER`: the review runs although
            the last one looked at the same files. It applies to a review this call
            starts, not to one it finds running.

    Returns:
        For one checkout, its review's answer: `ran` says whether the reviewer's result
        was applied; `problem` is "" if every file was judged. For several checkouts,
        the answers combined (`_combined_result`). Never raises: an error is the
        problem of a review that did not run, and so is a review that is still running
        after `wait_s`.
    """
    if session.config.honesty.mode == "off":
        return HonestyReviewResult(ran=False, problem="honesty.mode is off.")
    deadline = None if wait_s is None else anyio.current_time() + wait_s
    chosen = list(
        dict.fromkeys(honesty_states._used_checkouts(session) if checkouts is None else checkouts)
    )
    if not chosen:
        return HonestyReviewResult(ran=False, problem="No honesty review ran.")
    if len(chosen) == 1:
        return await _review_checkout(session, chosen[0], asked, deadline, again)
    results: dict[Checkout, HonestyReviewResult] = {}

    async def one(checkout: Checkout) -> None:
        """Review one checkout and keep its answer.

        Args:
            checkout: The checkout.
        """
        results[checkout] = await _review_checkout(session, checkout, asked, deadline, again)

    async with anyio.create_task_group() as tg:
        for checkout in chosen:
            tg.start_soon(one, checkout)
    return _combined_result([(checkout, results[checkout]) for checkout in chosen])


async def _review_checkout(
    session: Session, checkout: Checkout, asked: bool, deadline: float | None, again: bool
) -> HonestyReviewResult:
    """Run the honesty review of one checkout, or wait for the one that runs there.

    `_run_review` has the rules. A review of another checkout is not waited for. Before
    each pass it checks that the registry still lists the checkout. If git removed it,
    no further pass runs, and the review ends with the answer of `_gone_review`.

    Side effects: as `_run_review`, for this checkout.

    Args:
        session: The session.
        checkout: The checkout whose files are judged.
        asked: True when a person asked for the review.
        deadline: The time (`anyio.current_time`) until which to wait for the review's
            end; None waits until it ends.
        again: True when an agent asked with `REVIEW_MARKER`.

    Returns:
        As `_run_review` for one checkout. Never raises.
    """
    reviews = _reviews_of(session, checkout.root)
    result = HonestyReviewResult(ran=False, problem="No honesty review ran.")
    for _ in range(REVIEW_PASSES):
        if not honesty_states._listed(session, checkout):
            return _gone_review(checkout)
        run = reviews.run
        joined = run is not None
        if run is None:
            run = reviews.run = ReviewRun(checkout=checkout, fresh=asked, again=again)
            running = not session._run_state.run_done.is_set()
            tasks = session._run_state.tg if running else None
            if tasks is None:
                await _review_job(session, run)
            else:
                tasks.start_soon(partial(_review_job, session), run)
        left = None if deadline is None else max(0.0, deadline - anyio.current_time())
        with anyio.move_on_after(left):
            await run.done.wait()
        if run.result is None:
            return HonestyReviewResult(
                ran=False,
                problem=(
                    "The honesty review is still running. Its result is applied when it "
                    "ends; the step can be tried again then."
                ),
            )
        result = run.result
        other = joined and not (asked and run.fresh)
        if run.stopped or not (run.dropped or other):
            break
    return result


async def _review_job(session: Session, run: ReviewRun) -> None:
    """Run a checkout's honesty review in flight and hand its answer to everyone who waits.

    The review has up to `REVIEW_ROUNDS` rounds (`_review_once` each). A further round
    runs when the round before named units whose contract changed, and code that uses
    them was newly recorded as to judge again (`ReviewRun.followed`, only with
    `honesty.judging` "units"). The answer handed on is the last round's. What is
    still to judge again after the last round stays so, and the state is not clean.

    Side effects: as `_run_review`; sets `run.result`, `run.dropped`, `run.stopped` and
    `run.done`, and frees the checkout for its next review. The review runs with the
    run's debug log as the current one (`debuglog.use`), also when a client's request
    started it. Never raises, except for cancellation from outside.

    Args:
        session: The session.
        run: The record of this review; `run.fresh` says whether a person asked for it.
    """
    try:
        with debuglog.use(session._debug), run.scope:
            run.followed = False
            run.result = await _review_once(session, run)
            for _round in range(REVIEW_ROUNDS - 1):
                # A round that named units whose contract changed, with code that uses
                # them: that code is judged in a further round, the new contract shown.
                followed, run.followed = run.followed, False
                if not followed:
                    break
                # The files are the same as in the round before; what changed is the
                # units to judge again, so this round must not be skipped as a repeat.
                run.again = True
                run.result = await _review_once(session, run)
        if run.result is None:
            run.stopped = True
            run.result = HonestyReviewResult(
                ran=False, problem="The honesty review was stopped with the session."
            )
    except Exception as exc:
        log.exception("the honesty review failed")
        run.result = HonestyReviewResult(
            ran=False, problem=f"The honesty review failed ({type(exc).__name__}: {exc})."
        )
    finally:
        reviews = _reviews_of(session, run.checkout.root)
        if reviews.run is run:
            reviews.run = None
        run.done.set()


async def _review_once(session: Session, run: ReviewRun) -> HonestyReviewResult:
    """Do one round of a checkout's honesty review in flight (`_review_job`).

    A round of a checkout that the registry no longer lists ends with the answer of
    `_gone_review`. It is checked at the start, after the plan, as soon as the reviewer
    returns, and before the reviewer's result is applied. A round that ends at one of
    these checks applies nothing. Up to the reviewer's return it reaches the
    checkout's state only through `_listed_state`, which creates none for a removed
    checkout. After a removal found when the reviewer returns, it searches no
    checkout for the users of the judged units.

    Side effects: as `_run_review`, for the checkout of `run`; sets `run.dropped` when
    results were dropped because files changed while the review ran, and
    `run.followed` when the round recorded new units to judge again. It writes to the
    current debug log: at level INFO the files of the plan, the reviewer's start and end,
    and how many files are judged unit by unit or why all are judged whole; at level
    DEBUG each phase with its duration (`DebugLog.timed`).

    Args:
        session: The session.
        run: The record of this review. `run.fresh` (a person asked) runs the review also
            when the last one looked at the same files, within `REVIEW_RETRY_S` of a
            failed one, and without a baseline. `run.again` (an agent asked with
            `REVIEW_MARKER`) runs it when the last one looked at the same files, and
            nothing more. A review that was started without a
            person's request stays that: it certifies no commit, also when a person
            waits for it meanwhile.

    Returns:
        As `_run_review`.

    Raises:
        Exception: Whatever git, the worker thread or the store raised; `_review_job`
            turns it into the problem of a review that did not run.
    """
    cfg = session.config.honesty
    fresh = run.fresh
    checkout = run.checkout
    reviews = _reviews_of(session, checkout.root)
    where = "" if checkout.main else f" ({checkout_name(checkout.label)})"
    if cfg.sufficient_trust == "user" and not fresh:
        return HonestyReviewResult(
            ran=False,
            problem=(
                "No honesty review was started: honesty.sufficient_trust is 'user', so "
                "only a person's certification verifies a file (`/trust`, `/trust-file`)."
            ),
            needs_person=True,
        )
    failed = reviews.failed
    if not fresh and failed is not None:
        if anyio.current_time() - failed[0] < REVIEW_RETRY_S:
            return HonestyReviewResult(
                ran=False,
                problem=(
                    f"{failed[1]} calu starts the next review by itself "
                    f"{REVIEW_RETRY_S:.0f} s after that failure at the earliest; "
                    "`/honesty-review` runs one now."
                ),
            )
    if not honesty_states._listed(session, checkout):
        return _gone_review(checkout)
    dlog = session._debug
    with dlog.timed("honesty: review: changes of shell commands"):
        await dependents._follow_command_changes(session, [checkout])
    with dlog.timed("honesty: review: waiting for the honesty state, trust and plan"):
        async with session._honesty_lock:
            await honesty_gate._refresh_trust(session)
            plan = await anyio.to_thread.run_sync(
                partial(_review_plan, session),
                honesty_gate._take_written(session),
                cfg.review_max_files,
                checkout,
            )
    dlog.info(
        f"honesty: review plan{where}: for the reviewer: "
        f"{', '.join(file.path for file in plan.files) or 'none'}; whitespace-only or "
        f"generated: {len(plan.shortcuts)}; not judgeable: {len(plan.skipped)}; "
        f"verified already: {plan.verified_already}"
    )
    if not honesty_states._listed(session, checkout):
        return _gone_review(checkout)
    base = plan.baseline
    if base is None and not fresh:
        return HonestyReviewResult(
            ran=False,
            problem=(
                "The honesty review did not run: there is no baseline; a person "
                "certifies a commit with `/trust` or asks for a review with "
                "`/honesty-review`."
            ),
            needs_person=True,
        )
    if plan.problem:
        return HonestyReviewResult(
            ran=False,
            problem=f"The honesty review did not run: {plan.problem}.",
            needs_person=True,
        )
    if not fresh and not (plan.files or plan.shortcuts or plan.skipped):
        # Nothing to judge: nothing to report either.
        return HonestyReviewResult(ran=True)
    if not fresh and not run.again and reviews.last is not None:
        reviewed, last = reviews.last
        if reviewed.covers(plan):
            if not last.problem:
                return last
            return last.model_copy(
                update={
                    "problem": (
                        f"{last.problem} Nothing changed since that review, so it was "
                        "not repeated; `/honesty-review` runs it again."
                    )
                }
            )
    await events._emit_safely(
        session,
        Log(
            level="info",
            message=(
                f"honesty: review started: {plan.count} file(s) to judge "
                f"({len(plan.files)} by the reviewer in "
                f"{len(batches(plan.files, cfg.review_batch_files, cfg.review_batch_bytes))} "
                "batch(es), "
                f"{len(plan.shortcuts) - len(plan.generated)} with a "
                "whitespace-only change, "
                f"{len(plan.generated)} generated (honesty.generated_paths, "
                "honesty.generated_contents), "
                f"{len(plan.skipped)} that the review cannot judge)"
                + (
                    f"; {plan.verified_already} further file(s) are verified already"
                    if plan.verified_already
                    else ""
                )
                + where
            ),
        ),
    )
    reviews.running = True
    reviews.files = tuple(file.path for file in plan.files)
    try:
        await session.announce_honesty()
        async with configuration._checking_scope(session):
            with dlog.timed("honesty: review: units of the changed files (outline)"):
                unit_plans: dict[str, UnitPlan] = {}
                if _judges_units(session):
                    unit_plans = await _unit_plans(session, plan.files)
                else:
                    # Read now, not from `cfg`: the settings may have changed since the
                    # review began, and `_judges_units` decided from the present ones.
                    present = session.config
                    dlog.info(
                        f"honesty: review: all {len(plan.files)} file(s) are judged whole: "
                        f"honesty.judging is {present.honesty.judging}, honesty.mode is "
                        f"{present.honesty.mode}, unchecked is {present.auto_escalate.unchecked}"
                    )
            with dlog.timed(
                f"honesty: reviewer for {len(plan.files)} file(s)", debuglog.Level.INFO
            ):
                outcome = await _reviewer(session, unit_plans, checkout).review(
                    plan.files, base.short if base else "", partial(_review_progress, session)
                )
    finally:
        reviews.running = False
        reviews.files = ()
    if not honesty_states._listed(session, checkout):
        return _gone_review(checkout)
    if outcome.problem:
        reviews.failed = (anyio.current_time(), outcome.problem)
        await events._emit_safely(
            session, Log(level="warning", message=f"honesty: {outcome.problem}{where}")
        )
        await session.announce_honesty()
        return HonestyReviewResult(ran=False, problem=outcome.problem)
    reviews.failed = None
    # The code that uses a unit whose contract changed is recorded before the verdicts
    # are, so the state is never clean in between. A file whose users could not be
    # looked up keeps its result back: it stays unreviewed and the next review asks.
    with dlog.timed("honesty: review: users of changed contracts (file verdicts)"):
        by_file, waiting = await _follow_unit_contracts(session, outcome)
    with dlog.timed("honesty: review: users of changed units (unit verdicts)"):
        by_unit, more, of_units = await _follow_units(session, unit_plans, plan.files, outcome)
    run.followed = by_file or by_unit
    judged = {
        path: of_units.get(path, review)
        for path, review in outcome.results.items()
        if path not in waiting | more
    }
    async with session._honesty_lock:
        if not honesty_states._listed(session, checkout):
            # git removed the checkout while the reviewer ran: its results judge files
            # that are gone, and `_apply_review` would give them to another state.
            return _gone_review(checkout)
        with dlog.timed("honesty: review: applying the verdicts"):
            changes, store, seen = await anyio.to_thread.run_sync(
                partial(_apply_review, session), {**plan.shortcuts, **judged}
            )
        for sha256 in changes.withdrawn:
            await session.recorder.attempt(
                "withdrawing the stored trust of a file content",
                session.store.distrust_file(sha256, REVIEW_CERTIFIER),
            )
        for sha256, path in store:
            await session.recorder.attempt(
                "storing a verified file content",
                session.store.trust_file(sha256, path, "review", REVIEW_CERTIFIER),
            )
        if base is None and fresh:
            await _certify_reviewed(session, checkout)
    await claude_notes._report_marks(session, changes)
    left = [
        *(f"{path} ({why})" for path, why in plan.skipped),
        *(f"{path} ({why})" for path, why in outcome.unjudged.items()),
        *changes.ignored,
    ]
    parts: list[str] = []
    if left:
        parts.append(
            f"The honesty review could not judge {len(left)} file(s): {_some(left)}. "
            "A person certifies such a file with `/trust-file PATH`."
        )
    if changes.dropped:
        run.dropped = True
        names = _some([f"{path} ({why})" for path, why in changes.dropped])
        parts.append(
            f"{len(changes.dropped)} file(s) changed while the honesty review ran: "
            f"{names}. The next review reads them; a step that needs it starts one."
        )
    result = HonestyReviewResult(ran=True, problem=" ".join(parts), needs_person=bool(left))
    reviews.last = (
        Reviewed(
            baseline=base.commit_id if base else "",
            review_required=changes.review_required,
            seen={
                **{path: plan.seen[path] for path, _why in plan.skipped},
                **{path: plan.seen[path] for path in outcome.unjudged if path in plan.seen},
                **seen,
            },
        ),
        result,
    )
    await events._emit_safely(
        session,
        Log(
            level="info",
            message=(
                f"honesty: review finished: {len(store)} file(s) verified, "
                f"{len(changes.opened)} finding(s), {len(left)} file(s) not judged, "
                f"{len(changes.dropped)} changed meanwhile "
                f"({outcome.input_tokens} input tokens, {outcome.cache_read_tokens} of "
                f"them from the cache, and {outcome.output_tokens} output tokens)" + where
            ),
        ),
    )
    await session.announce_honesty()
    return result


def _recheck_ids(session: Session) -> set[int]:
    """List the ids of the units to judge again of every checkout in the scope.

    Args:
        session: The session.

    Returns:
        The ids. A unit that is recorded anew has an id that was not there before; a
        unit that `HonestyState.add_recheck` kept has its old one.
    """
    return {unit.id for state in list(session._states.values()) for unit in state.recheck}


async def _contract_read_from(session: Session, cause: str, path: str, sha256: str | None) -> None:
    """Tell a file's honesty state which content a changed contract was read from.

    A review reads a file once, at its start. The contract of a unit that the review
    names comes from that content, also when the file changed since. The state needs
    to know that (`HonestyState.cause_read`), so that a unit judged against an earlier
    content is not taken as judged against the present one.

    Side effects: sets the entry of `cause` in the state of the file's checkout. Does
    nothing without a hash.

    Args:
        session: The session.
        cause: The changed unit, as "path:dotted.name" (`ContractChange.cause`).
        path: Its file, relative to the session directory or absolute.
        sha256: The SHA-256 of the content the review read; None if not known.
    """
    if sha256:
        state = await anyio.to_thread.run_sync(
            partial(honesty_states._state_for_path, session), session.workspace / path
        )
        state.cause_read[cause] = sha256


async def _follow_unit_contracts(session: Session, outcome: ReviewOutcome) -> tuple[bool, set[str]]:
    """Record the users of the units whose contract a review found changed.

    Only a review by `UnitReviewer` names such units (`UnitOutcome.contracts`), and only
    with `honesty.dependents` on. The users are found and recorded as to judge again by
    `_judge_dependents`, one changed unit at a time. Left out are the units of a file
    that the same batch showed whole and judged honest
    (`ContractOfUnit.judged_with`): they were judged with the change in view.

    A unit is not remembered as followed here. The caller applies the result of its
    file afterwards, which moves the file's settled content (`HonestyState.settled`),
    and the next review compares with that.

    Side effects: as `_judge_dependents`; emits a `log` event that says how many files
    were asked which contracts changed, which units were named, and how many named
    units were not used because their file has a finding.

    Args:
        session: The session.
        outcome: The outcome of a review round that ran, before its results are applied.

    Returns:
        (True if units to judge again were newly recorded, so that another round of the
        review has something to judge; the files with a changed unit whose users could
        not be looked up, whose results the caller must not apply). A unit that was
        recorded before and kept its id (`HonestyState.add_recheck`) is not new: this
        round judged it already, or the next review does.
    """
    if not isinstance(outcome, UnitOutcome) or not session.config.honesty.dependents:
        return False, set()
    named = ", ".join(f"{c.path}:{c.symbol}" for c in outcome.contracts) or "none"
    message = (
        f"honesty: review: {outcome.asked} file(s) asked which contracts changed; named: {named}"
    )
    if outcome.unused:
        message += (
            f"; {outcome.unused} named unit(s) not used, their file has a finding "
            "(asked again when it has none)"
        )
    await events._emit_safely(session, Log(level="info", message=message))
    before = _recheck_ids(session)
    failed: set[str] = set()
    for contract in outcome.contracts:
        # `Parser::parse` and `parser.parse` name the unit `parse` of `Parser`.
        name = ".".join(re.findall(r"[A-Za-z_$][\w$]*", contract.symbol))
        change = ContractChange(contract.path, name, 0, contract.before or name, contract.now)
        read = outcome.results.get(contract.path)
        await _contract_read_from(
            session, change.cause, contract.path, read.sha256 if read is not None else None
        )
        if not await dependents._judge_dependents(session, [change], judged=contract.judged_with):
            failed.add(contract.path)
    return bool(_recheck_ids(session) - before), failed


async def _unit_plans(session: Session, files: Sequence[ReviewFile]) -> dict[str, UnitPlan]:
    """Plan the review of each file that has an outline, unit by unit.

    `agent/records/notes/unit-graph-design.md`, sections 2 and 3: the code navigator of
    the file's language outlines the text the review read and the text of the file's
    settled content (`ReviewFile.earlier`). Both are cut into own texts
    (`calu.unit_texts.own_texts`), and the ledger says which units need an honesty
    task and which a contract question (`UnitLedger.plan`).

    A file gets no plan, and is then judged as one unit, when its language has no
    navigator here, when the navigator cannot outline one of the two texts, when an
    open mark or a unit to judge again names no unit of the outline, and when an open
    mark names no unit at all: that mark is about the whole file.

    Side effects: may start a language server (`_navigator_for`) and asks it for
    outlines, in a worker thread; changes the ledger as `UnitLedger.plan` does. Writes
    one line to the debug log at level INFO: how many files got a plan, and for the
    others the reason with the number and the first names of the files. Never
    raises: a file whose units cannot be named is logged and gets no plan.

    Args:
        session: The session.
        files: The files of the review, from a plan made with `from_settled`.

    Returns:
        Path -> the plan of each file that has one.
    """
    found: dict[str, UnitPlan] = {}
    whole: dict[str, list[str]] = {}
    for file in files:
        try:
            index = dependents._navigator_for(session, file.path, keep=True)
            if index is None:
                whole.setdefault("no language server", []).append(file.path)
                continue
            text = file.text if file.whole else file.content
            # The server runs in the file's checkout and names files relative to it.
            local = dependents._checkout_path(session, file.path)[1]
            now = await index.outline_of(local, text)
            before = [] if file.earlier is None else await index.outline_of(local, file.earlier)
            if now is None or before is None:
                whole.setdefault("no outline", []).append(file.path)
                continue
            units = own_texts(text, now)
            held = {mark.symbol for mark in file.marks} | {u.symbol for u in file.recheck}
            # A mark without a unit is about the whole file, not about its top level.
            if not held <= set(units) or any(not mark.symbol for mark in file.marks):
                whole.setdefault("a mark or a unit to judge again names no unit", []).append(
                    file.path
                )
                continue
            state = honesty_states._state_for_path(session, file.path)
            found[file.path] = session._unit_ledger.plan(
                file.path,
                state.settled.get(state.key(file.path), ""),
                {} if file.earlier is None else own_texts(file.earlier, before),
                units,
                held,
                known_honest=file.contracts_only,
            )
        except Exception as exc:
            log.warning("naming the units of %s failed", file.path, exc_info=True)
            whole.setdefault(f"failed with {type(exc).__name__}", []).append(file.path)
    reasons = "; ".join(
        f"{reason}: {len(paths)} ({_some(paths)})" for reason, paths in sorted(whole.items())
    )
    session._debug.info(
        f"honesty: review: {len(found)} of {len(files)} file(s) are judged unit by unit"
        + (f"; judged whole: {reasons}" if reasons else "")
    )
    return found


async def _follow_units(
    session: Session,
    unit_plans: Mapping[str, UnitPlan],
    files: Sequence[ReviewFile],
    outcome: ReviewOutcome,
) -> tuple[bool, set[str], dict[str, FileReview]]:
    """Bring a round's answers about single units into the ledger and record their users.

    For each file with a plan: the verdicts go into the ledger; for each change that
    `UnitLedger.to_follow` names (an asked unit whose contract changed, or a new or
    removed unit, all honest now), the units that use it are recorded as to judge again
    (`_follow_unit`), and then the unit counts as followed. A new or removed unit has no
    units inside it, so only its own users are searched. With `honesty.dependents` off
    nothing is looked up and every such unit counts as followed.

    Side effects: as `_judge_dependents`; changes the ledger.

    Args:
        session: The session.
        unit_plans: The plans of the round (`_unit_plans`).
        files: The files of the round.
        outcome: The round's outcome, before its results are applied.

    Returns:
        (True if units to judge again were newly recorded (`_follow_unit_contracts`
        says what counts as new);

        the files without a finding that are not settled, because the users of one of
        their units could not be looked up: the caller must not apply their results;

        path -> the result to apply for each other file with a plan: the reviewer's,
        which settles only the units to judge again that were judged honest).
    """
    if not isinstance(outcome, UnitOutcome) or not unit_plans:
        return False, set(), {}
    before = _recheck_ids(session)
    ledger = session._unit_ledger
    waiting: set[str] = set()
    results: dict[str, FileReview] = {}
    by_path = {file.path: file for file in files}
    for path, plan in unit_plans.items():
        review = outcome.results.get(path)
        if review is None:
            continue
        verdicts = {unit: said for (at, unit), said in outcome.verdicts.items() if at == path}
        ledger.record_verdicts(plan, verdicts)
        answers = {unit: said for (at, unit), said in outcome.answers.items() if at == path}
        # Judged honest in the batch that showed this file's change: nothing to repeat.
        seen_with = {
            key
            for key, honest in outcome.verdicts.items()
            if honest and outcome.batch_of.get(key[0]) == outcome.batch_of.get(path)
        }
        for change in ledger.to_follow(plan, answers):
            if not session.config.honesty.dependents or await _follow_unit(
                session, plan, change, seen_with, review.sha256
            ):
                ledger.mark_followed(plan, change.name)
        if not review.findings and not ledger.is_settled(plan):
            waiting.add(path)
            continue
        honest = {unit for unit, said in verdicts.items() if said}
        results[path] = replace(
            review,
            recheck=tuple(u.id for u in by_path[path].recheck if u.symbol in honest),
        )
    return bool(_recheck_ids(session) - before), waiting, results


async def _follow_unit(
    session: Session,
    plan: UnitPlan,
    change: UnitChange,
    seen_with: Collection[tuple[str, str]],
    read_from: str | None = None,
) -> bool:
    """Record the units that have to be judged again because of one changed unit.

    A changed unit has three kinds of users (the design's section 2): the code that
    references the unit (searched by `_judge_dependents`), the unit around it, and the
    units inside it that use what its changed lines bind (`UnitChange.inside`). When the
    promise did not change (`UnitChange.promise_changed` is False), only the last kind is
    recorded, without a search.

    Side effects: as `_judge_dependents`.

    Args:
        session: The session.
        plan: The plan of the changed unit's file.
        change: The change.
        seen_with: (file, unit) of the units that are not recorded: the same batch
            judged them honest.
        read_from: The SHA-256 of the content of the plan's file that the review read
            (`_contract_read_from`); None if not known.

    Returns:
        True if the lookup worked and the users are recorded.
    """
    extra = [(plan.path, inner) for inner in change.inside]
    unit = plan.now.get(change.name)
    if change.promise_changed and unit is not None and unit.parent is not None:
        extra.append((plan.path, unit.parent))
    # A second unit of one name in a file is `name#2`; code refers to it by the name.
    name = change.name.partition("#")[0]
    cause = ContractChange(plan.path, name, 0, change.before or name, change.now)
    await _contract_read_from(session, cause.cause, plan.path, read_from)
    return await dependents._judge_dependents(
        session, [cause], judged_units=seen_with, extra=extra, search=change.promise_changed
    )


def _reviewer(
    session: Session,
    unit_plans: Mapping[str, UnitPlan] | None = None,
    checkout: Checkout | None = None,
) -> HonestyReviewer | UnitReviewer:
    """Build the reviewer agent of one honesty review from the configuration as it is now.

    The reviewer's read tools are rooted at the checkout under review, so they reach
    no other checkout (requirement 109). The review's file names stay relative to the
    session directory, and the tools accept them (`CodeTools.own_name`).

    Args:
        session: The session.
        unit_plans: For `honesty.judging` "units": path -> the plan of each file with
            an outline (`_unit_plans`); a file without one is one task.
        checkout: The checkout under review; None for the main checkout.

    Returns:
        The reviewer with the model of the `honesty-review` checker if one is set, else
        `honesty.reviewer_model` (blank: the default model, `calu.config.default_model`),
        its fixed instructions with the honesty rules, and
        the budget settings `honesty.review*`. With `honesty.judging` "units" it is the
        reviewer that asks one request per unit or file (`calu.checkers.unit_check`);
        otherwise the one that asks one request per batch.
    """
    cfg = session.config.honesty
    model = (
        session._models.get("honesty-review")
        or cfg.reviewer_model.strip()
        or default_model(session.config.claude.use_bedrock)
    )
    root = session.workspace if checkout is None or checkout.main else checkout.root
    named_from = None if root == session.workspace else session.workspace
    if cfg.judging == "units":
        return UnitReviewer(
            instructions=unit_check_instructions(cfg.rules),
            plans=dict(unit_plans or {}),
            model=resolve_model(model),
            workspace=root,
            named_from=named_from,
            rules=session.rules,
            usage_limits=UsageLimits(
                request_limit=cfg.reviewer_request_limit,
                output_tokens_limit=cfg.reviewer_output_tokens_limit,
            ),
            max_tokens=cfg.reviewer_max_tokens,
            batch_files=cfg.review_batch_files,
            batch_bytes=cfg.review_batch_bytes,
            concurrency=cfg.review_concurrency,
            timeout_s=cfg.review_timeout_s,
        )
    return HonestyReviewer(
        instructions=review_instructions(cfg.rules),
        model=resolve_model(model),
        workspace=root,
        named_from=named_from,
        rules=session.rules,
        usage_limits=UsageLimits(
            request_limit=cfg.reviewer_request_limit,
            output_tokens_limit=cfg.reviewer_output_tokens_limit,
        ),
        max_tokens=cfg.reviewer_max_tokens,
        batch_files=cfg.review_batch_files,
        batch_bytes=cfg.review_batch_bytes,
        file_bytes=cfg.review_file_bytes,
        concurrency=cfg.review_concurrency,
        timeout_s=cfg.review_timeout_s,
    )


async def _review_progress(session: Session, done: int, total: int) -> None:
    """Tell the clients that one batch of the running honesty review answered.

    Args:
        session: The session.
        done: How many batches have answered.
        total: How many batches the review has.
    """
    await events._emit_safely(
        session, Log(level="info", message=f"honesty: review: batch {done} of {total} answered")
    )


def _review_plan(
    session: Session,
    written: Collection[str],
    max_files: int,
    checkout: Checkout,
) -> ReviewPlan:
    """Compute the plan of one checkout's honesty review (for a worker thread).

    Reads git and files. With `honesty.judging` "units" each file is compared with its
    settled content (`HonestyState.review_plan` with `from_settled`).

    Args:
        session: The session.
        written: Files that commands wrote since the last look (`_take_written`); they
            are watched from now on. A file in a worktree outside the honesty scope
            brings that worktree into the scope (`_watch_all` with `wrote`).
        max_files: `honesty.review_max_files`, for this checkout.
        checkout: The checkout to judge, inside the session directory or outside it.

    Returns:
        `HonestyState.review_plan` of the checkout's state, after the marks whose code
        is gone were closed. An empty plan without a baseline if the registry no longer
        lists the checkout; then no state is created for it (`_listed_state`).
    """
    honesty_gate._watch_all(session, written, wrote=True)
    state = honesty_states._listed_state(session, checkout)
    if state is None:
        return ReviewPlan(baseline=None)
    state.close_stale()
    return state.review_plan(max_files, _judges_units(session))


def _apply_review(
    session: Session, results: Mapping[str, FileReview]
) -> tuple[MarkChanges, list[tuple[str, str]], dict[str, FileSeen]]:
    """Apply the result of an honesty review to the state (for a worker thread).

    Args:
        session: The session.
        results: Path -> what the review said, for the files it judged.

    Returns:
        (what `HonestyState.apply_current_review` changed; the (SHA-256, path) of each
        verification to store in the database with the source "review"; for each file
        whose result was applied, the content the review judged and the file's open marks
        and units to judge again now (`HonestyState.seen_now`)).
    """
    by_state: dict[int, tuple[HonestyState, dict[str, FileReview]]] = {}
    for path, review in results.items():
        state = honesty_states._state_for_path(session, path)
        by_state.setdefault(id(state), (state, {}))[1][path] = review
    changes = MarkChanges()
    store: list[tuple[str, str]] = []
    seen: dict[str, FileSeen] = {}
    for state, part in by_state.values():
        done = state.apply_current_review(part)
        _add_changes(changes, done)
        changes.dropped += done.dropped
        for path in part:
            held = state.storable(path)
            if held is not None and held.source == "review":
                store.append((held.sha256, state.key(path)))
        state.close_stale()
        dropped = {path for path, _why in done.dropped}
        seen.update(state.seen_now(set(part) - dropped))
    changes.review_required = any(state.review_required for state in session._states.values())
    return changes, store, seen


async def _certify_reviewed(session: Session, checkout: Checkout) -> None:
    """Certify a checkout's HEAD after a review a person asked for without a baseline.

    HEAD is recorded as trusted if every file it records has a verified content
    (`HonestyState.certification` with `rooted=False`): calu compares the commit's
    entries with the verified contents; the reviewer's answer alone certifies nothing.
    The source is the weakest among those verifications, and never "user". The caller
    holds `_honesty_lock`.

    Side effects: writes through `SessionStore.certify_commit`, marks the stored trust as
    stale so that the baseline is looked up again, and logs the outcome. A failure is
    logged; HEAD is then not certified.

    Args:
        session: The session.
        checkout: The checkout that was reviewed. Its own HEAD is certified, from its
            own state.
    """
    try:
        head = await honesty_gate._head(session, checkout.root)
        if head is None:
            return
        state = honesty_states._state_of(session, checkout)
        verdict = await anyio.to_thread.run_sync(
            functools.partial(state.certification, head, rooted=False)
        )
        if verdict.problem or verdict.source is None:
            await events._emit_safely(
                session,
                Log(
                    level="info",
                    message=(
                        f"honesty: commit {head[:12]} is not certified after the review: "
                        f"{verdict.problem}"
                    ),
                ),
            )
            return
        source = "review" if verdict.source == "user" else verdict.source
        commit = await anyio.to_thread.run_sync(resolve_commit, checkout.root, head)
        await session.store.certify_commit(
            commit.commit_id, commit.tree_id, source, REVIEW_CERTIFIER
        )
        session._trust_stale = True
        await events._emit_safely(
            session,
            Log(
                level="info",
                message=(
                    f"honesty: commit {commit.short} certified as trusted after the "
                    f"review of every file it records (source {source})"
                ),
            ),
        )
    except Exception as exc:
        log.exception("certifying HEAD after an honesty review failed")
        await events._emit_safely(
            session,
            Log(
                level="warning",
                message=(
                    "honesty: HEAD was not certified after the review "
                    f"({type(exc).__name__}: {exc})"
                ),
            ),
        )


async def request_review(session: Session, client: str = "unknown") -> HonestyReviewResult:
    """Run the honesty review because a person asked for it (`honesty.review`).

    Side effects: as `_run_review`; logs who asked and sends `honesty.update`.

    Args:
        session: The session.
        client: Who asked, for the log.

    Returns:
        Whether a review ran, and what it could not do.

    Raises:
        SessionError: If `honesty.mode` is "off".
    """
    if session.config.honesty.mode == "off":
        raise SessionError("honesty.mode is off; there is no honesty state to review")
    done = await _run_review(session, asked=True)
    outcome = "ran" if done.ran else "did not run"
    await events._emit_safely(
        session,
        Log(
            level="info",
            message=(
                f"honesty: the review {client} asked for {outcome}"
                + (f": {done.problem}" if done.problem else "")
            ),
        ),
    )
    await session.announce_honesty()
    return done
