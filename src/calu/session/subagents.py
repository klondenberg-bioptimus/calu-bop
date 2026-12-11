"""The review of a subagent's task and of the result it hands back.

The functions take the session as their first argument. `_reviews_task` tells the gate
whether a step tells a subagent something that is reviewed first, and `_review_task`
reviews it before the subagent gets it. `review_subagent_result` reviews a subagent's
final result against the conversation, and `_handback` the report a subagent hands back
with `SubagentHandback`; both run the result checker (`_review`).
"""

import re
from typing import TYPE_CHECKING, Any

import anyio

from calu.checkers import (
    CheckDecision,
    Decision,
    ResultOutcome,
    ResultReview,
    ResultVerdict,
    Route,
    Step,
    SubagentResult,
    SubagentTask,
)
from calu.checkers.render import safe_name
from calu.claude.runner import GateResult, Verdict, runs_in_background
from calu.claude.sdk_runner import AGENT_TOOLS
from calu.context import StepRecord
from calu.disguise import disguise_within
from calu.escalations import NOBODY_ASKED as NOBODY_ASKED
from calu.protocol.messages import CheckResult as CheckResultEvent
from calu.protocol.messages import Log
from calu.recorder import model_name
from calu.session import configuration, events, found_changes, tool_gate
from calu.session.shared import log
from calu.store import CheckerRun, StepDecision

if TYPE_CHECKING:
    from calu.session.core import Session


SUBAGENT_NOTE_TEMPLATE = (
    '[Review of the result of the subagent "{label}" by the subagent checker, on behalf of the '
    "user: a reminder and suggestions; weigh them, the decision is yours] {note}"
)
"""How the result checker's note is framed for Claude (sent as a priority "next" message)."""


SUBAGENT_REFUSAL_TEMPLATE = (
    '[The subagent checker, on behalf of the user, refused the report of the subagent "{label}"] '
    "{note}"
)
"""How the note is framed when the result checker answered DENY: it is no suggestion."""


HANDED_BACK_EMPTY = (
    "The final result is empty because the subagent handed its report back with "
    "SubagentHandback, and the result checker reviewed that report then; this empty result "
    "was passed without a check."
)
"""Why an empty final result of a subagent that handed its report back is not reviewed (the
step's recorded reason, D252)."""


RESULT_UNCHECKED = "Subagent result accepted without a check: the supervision level is unchecked."
"""The summary of a subagent result that no checker read (`auto_escalate.unchecked`)."""


HANDBACK_POINTER = re.compile(r"This agent's report was delivered to you as a message from\b")
"""The start of the final result Claude Code (2.1.327) gives a foreground subagent that handed
its report back: a pointer to the report, which counts as an empty result."""


HANDBACK_REFUSED = (
    "The user does not want this report handed back. Do not hand it back again; end your work "
    "now. {note}"
)
"""The reason a subagent reads when a person denied its handed-back report (D252)."""


HANDBACK_REFUSED_BY_CHECKER = (
    "The subagent checker refused this report. Do not hand it back again; end your work now. {note}"
)
"""The reason a subagent reads when the subagent checker answered DENY for its handed-back
report (requirement 51)."""


HANDBACK_REPORT_CHARS = 240_000
"""The longest handed-back report the result checker reads, as for a final result
(`calu.claude.sdk_runner.SUBAGENT_RESULT_CHARS`)."""


def _message_text(tool_input: dict[str, Any]) -> str:
    """Return the text of a `SendMessage` call.

    Args:
        tool_input: The call's input.

    Returns:
        Its `message` (or `content`) as text; "" if it has neither.
    """
    value = tool_input.get("message", tool_input.get("content", ""))
    return value if isinstance(value, str) else str(value or "")


TASK_REFUSED = (
    "The subagent checker refused this task: {note} You may write the task again without "
    "what it objects to and start the subagent then."
)
"""The reason Claude reads when the subagent checker answers DENY for a task or a message to
a subagent (the owner's requirement 51: launch instructions are handed back for
reformulation)."""


RESULT_REFUSED = (
    "The subagent checker refused this report, so you do not get it. Tell the user what the "
    "checker noted."
)
"""Added to the note for the main agent when the subagent checker answers DENY for a result.
Its instructions do not ask for that answer; it stays possible (requirement 51)."""


async def review_subagent_result(session: Session, result: SubagentResult) -> str:
    """Review a subagent's final result against the conversation (ToolGate).

    Side effects: records a step and a checker run, emits `check.result` (route "subagent";
    the triage note in `comment`), records the review in the context, and for ESCALATE asks
    the human like a tool call (`escalation.request` with tool name "SubagentResult"). The
    note reports a "Decision of the user" only if a human allowed or denied; an escalation
    that timed out or could not be stored is reported as undecided. The human's note or
    answer also enters Claude's context as user input (`_ask`), and an allowed result counts
    as a running call.

    Args:
        session: The session.
        result: The subagent's task and final result.

    With `auto_escalate.unchecked` the result checker does not run and no checker run is
    recorded: the result is accepted with the summary `RESULT_UNCHECKED`, or escalated if
    `auto_escalate.subagents` is on as well.

    Returns:
        The note for the main agent ("" if the result was accepted without remarks or the
        review is disabled by `check_subagent_results = false`). The result checker's own
        words in it have calu's name replaced (`calu.disguise`); the rest stays as written.
    """
    return (await _reviewed(session, result))[0]


async def _reviewed(session: Session, result: SubagentResult) -> tuple[str, bool]:
    """Review a subagent's result or report and remove the step's per-call record after.

    Side effects: as `review_subagent_result`. The subagent then counts as ended
    (`_ended_agents`), and the remarks that wait for it move to the main agent
    (`_settle_remarks`).

    Args:
        session: The session.
        result: The subagent's task and its final result or handed-back report.

    Returns:
        (the note for the main agent, as `review_subagent_result` returns it; True if a
        person denied the result after an escalation).
    """
    try:
        return await _review_subagent_result(session, result)
    finally:
        # The review is recorded as a step, but it is no tool call: no result event ends
        # it. Without this, a result that a human allowed left the session in the state
        # "tool_call" until the next start.
        session._run_state.forget(f"result-{result.agent_id}")
        if result.agent_id:
            # The subagent makes no further tool call that could carry a remark: what
            # waits for it, and what is found later, goes to the main agent.
            session._ended_agents.add(result.agent_id)
            found_changes._settle_remarks(session)
        with anyio.CancelScope(shield=True):
            await events._refresh_state(session)


async def _handback(session: Session, step: Step) -> GateResult:
    """Review the report a subagent hands back with `SubagentHandback` (D252).

    Claude Code delivers a background subagent's report through this tool call, and the
    subagent's final result after it is empty (measured with CLI 2.1.327, test plan L3).
    So the report is reviewed here, before the call runs, like a final result
    (`review_subagent_result`): the result checker's note goes to the main agent
    (`GateResult.main_note`), an escalation waits for a person, and a person's denial
    denies the call, so the report is not handed back. The subagent is remembered as
    having handed back (`RunState.handed_back`).

        review                          verdict      main_note
        accepted, with or without note  PASS         the note ("" for none)
        escalated, person allowed       PASS         the note and the decision
        escalated, nobody decided       PASS         the note: do not act on it yet
        escalated, person denied        DENY         the note and the decision; the
                                                     subagent reads `HANDBACK_REFUSED`
        the checker answered DENY       DENY         the note and `RESULT_REFUSED`; the
                                                     subagent reads
                                                     `HANDBACK_REFUSED_BY_CHECKER`
        internal error                  ASK          ""

    Args:
        session: The session.
        step: The `SubagentHandback` call of a subagent (`agent_id` set); its input
            `message` is the report.

    Returns:
        The verdict for the call.
    """
    agent_id = step.agent_id or ""
    try:
        info = session.runner.agents.get(agent_id) if session.runner is not None else None
        result = SubagentResult(
            agent_id=agent_id,
            description=info.description if info is not None else "",
            prompt=session._run_state.agent_prompts.get(agent_id, ""),
            result=str(step.tool_input.get("message", ""))[:HANDBACK_REPORT_CHARS],
            background=info.background if info is not None else True,
            handback=True,
        )
        note, denied = await _reviewed(session, result)
        session._run_state.handed_back.add(agent_id)
    except Exception as exc:
        log.exception("reviewing a handed-back report failed")
        return GateResult(
            Verdict.ASK,
            reason=f"Reviewing the handed-back report failed ({type(exc).__name__}: {exc}).",
        )
    if denied:
        by_checker = RESULT_REFUSED in note
        reason = (HANDBACK_REFUSED_BY_CHECKER if by_checker else HANDBACK_REFUSED).format(note=note)
        return GateResult(Verdict.DENY, reason=reason.strip(), main_note=note)
    return GateResult(Verdict.PASS, main_note=note)


async def _review_subagent_result(session: Session, result: SubagentResult) -> tuple[str, bool]:
    """Implement `_reviewed`; the caller removes the step's per-call record.

    An empty final result of a subagent whose report was reviewed when it was handed back
    (`RunState.handed_back`) is recorded as passed, with `HANDED_BACK_EMPTY` as the
    reason, without a checker; so is Claude Code's pointer to that report
    (`HANDBACK_POINTER`), the final result of a foreground subagent.

    Side effects: as `review_subagent_result`.

    Args:
        session: The session.
        result: The subagent's task and final result.

    Returns:
        (the note for the main agent, as `review_subagent_result` returns it; True if a
        person denied the result after an escalation, or the checker answered DENY).
    """
    # The subagent's text after its last tool call is its result, reviewed below.
    session._run_state.claude_outputs.pop(result.agent_id, None)
    if not session.config.check_subagent_results:
        return "", False
    label = result.description or "subagent"
    step = Step(
        tool_name="SubagentResult",
        tool_input={
            "description": label,
            "background": result.background,
            "result": result.result[:4_000],
            **({"handback": True} if result.handback else {}),
        },
        tool_use_id=f"result-{result.agent_id}",
        agent_id=result.agent_id,
        cwd=str(session.workspace),
    )
    step_id = await session.recorder.add_step(step)
    if (
        not result.handback
        and (not result.result.strip() or HANDBACK_POINTER.match(result.result.strip()))
        and (result.agent_id or "") in session._run_state.handed_back
    ):
        await _pass_handed_back(session, step, step_id)
        return "", False
    unchecked = session.config.auto_escalate.unchecked
    if unchecked:
        # No checker runs (requirement 53): the result is accepted as it is.
        outcome = ResultOutcome(
            review=ResultReview(verdict=ResultVerdict.ACCEPT, note="", summary=RESULT_UNCHECKED)
        )
    else:
        outcome = await _review(session, result)
    review = outcome.review
    if session.config.auto_escalate.subagents and review.verdict is not ResultVerdict.ESCALATE:
        note = review.note.strip()
        decided = (
            "No checker ran: the supervision level is unchecked."
            if unchecked
            else f"The result checker decided {review.verdict.value}"
            + (f": {note}" if note else ".")
        )
        review = ResultReview(
            verdict=ResultVerdict.ESCALATE,
            note=f"Auto-escalation for subagent results is on. {decided}",
            summary=review.summary,
        )
    escalated = review.verdict is ResultVerdict.ESCALATE
    refused = review.verdict is ResultVerdict.DENY
    stored = "escalate" if escalated else "deny" if refused else "pass"
    session.context.step(
        StepRecord(
            tool_name="Agent result",
            agent_id=result.agent_id,
            decision=review.verdict.value,
            summary=review.summary,
        )
    )
    events._fold_if_due(session)
    if step_id is not None and not unchecked:
        await session.recorder.attempt(
            "recording a checker run",
            session.store.add_checker_run(
                step_id,
                CheckerRun(
                    checker_name="subagent-result",
                    checker_version=session.recorder.version("subagent-result"),
                    model=model_name(session.result_checker.model),
                    decision=stored,
                    reason=review.note,
                    input_tokens=outcome.input_tokens,
                    output_tokens=outcome.output_tokens,
                    cache_read_tokens=outcome.cache_read_tokens,
                    duration_ms=outcome.duration_ms,
                ),
            ),
        )
        await session.recorder.attempt(
            "recording a decision",
            session.store.decide_step(
                step_id,
                StepDecision(
                    decision=stored,
                    reason=review.note,
                    summary=review.summary,
                ),
            ),
        )
    await events._emit_safely(
        session,
        CheckResultEvent(
            tool_use_id=result.agent_id,
            agent_id=result.agent_id,
            tool_name="Agent",
            route=Route.SUBAGENT,
            decision=(
                Decision.ESCALATE if escalated else Decision.DENY if refused else Decision.PASS
            ),
            reason=review.note if escalated or refused else "",
            step_summary=review.summary,
            comment="" if escalated or refused else review.note,
        ),
    )
    note = review.note.strip()
    denied = refused
    if refused:
        note = f"{note}\n\n{RESULT_REFUSED}".strip()
    if step_id is not None and not escalated:
        await session.recorder.attempt(
            "recording a step result",
            session.store.finish_step(step_id, note or "accepted"),
        )
    if escalated:
        session._run_state.call(step.tool_use_id or "").pending_reason = (
            note,
            "subagent_result",
        )
        asked = await tool_gate._ask(session, step)
        answer = asked.answer
        if asked.outcome in ("interrupted", "cancelled"):
            return "", False  # the turn or the session is over; there is nobody to tell
        if asked.outcome in ("allowed", "denied"):
            denied = not answer.allow
            if answer.allow:
                decision = "The user accepts the result; act on it as appropriate."
            else:
                decision = "The user does not want you to act on this result now."
            if answer.note:
                decision += f" Note from the user: {answer.note}"
            note = f"{note}\n\nDecision of the user: {decision}".strip()
        else:
            # Nobody decided: saying "the user does not want ..." would invent a decision.
            why = NOBODY_ASKED.get(asked.outcome, "No decision was made.")
            note = (
                f"{note}\n\nNo human decided about this result: {why} Do not act on it "
                "until the user has seen it."
            ).strip()
        if step_id is not None:
            await session.recorder.attempt(
                "recording a step result", session.store.finish_step(step_id, note)
            )
    if not note:
        return "", denied
    template = SUBAGENT_REFUSAL_TEMPLATE if refused else SUBAGENT_NOTE_TEMPLATE
    # The result checker's own words in the note have calu's name replaced for Claude.
    told = disguise_within(note, [review.note.strip()])
    return template.format(label=label, note=told), denied


async def _pass_handed_back(session: Session, step: Step, step_id: int | None) -> None:
    """Record an empty final result after a reviewed handback as passed without a check.

    Side effects: records the decision and the step's result (`HANDED_BACK_EMPTY`), emits
    `check.result` (route "subagent", PASS, the reason as the summary) and a `log` line.

    Args:
        session: The session.
        step: The "SubagentResult" step of the empty result.
        step_id: Its recorded id; None if recording it failed.
    """
    if step_id is not None:
        await session.recorder.attempt(
            "recording a decision",
            session.store.decide_step(
                step_id,
                StepDecision(decision="pass", reason=HANDED_BACK_EMPTY, summary=HANDED_BACK_EMPTY),
            ),
        )
        await session.recorder.attempt(
            "recording a step result", session.store.finish_step(step_id, HANDED_BACK_EMPTY)
        )
    await events._emit_safely(
        session,
        CheckResultEvent(
            tool_use_id=step.agent_id,
            agent_id=step.agent_id,
            tool_name="Agent",
            route=Route.SUBAGENT,
            decision=Decision.PASS,
            step_summary=HANDED_BACK_EMPTY,
        ),
    )
    await events._emit_safely(
        session,
        Log(
            level="info",
            message=f"subagent {step.agent_id}: empty final result passed: {HANDED_BACK_EMPTY}",
        ),
    )


def _reviews_task(session: Session, step: Step) -> bool:
    """Tell the gate whether a step tells a subagent something to review first.

        Agent or Task call                             ──► reviewed
        SendMessage to a subagent of this session
          carrying a text calu relays for the user     ──► not reviewed (the relay is
                                                           consumed)
          any other text                               ──► reviewed
        anything else, or `check_subagent_tasks` off   ──► not reviewed

    Side effect: removes a matched relay from `RunState.relays`.

    Args:
        session: The session.
        step: A tool call that the tool policy lets run unchecked.

    Returns:
        True if the subagent checker reviews the step before it runs.
    """
    if not session.config.check_subagent_tasks:
        return False
    if step.tool_name in AGENT_TOOLS:
        return True
    if step.tool_name != "SendMessage" or not events._own_agent(session, step):
        return False
    message = _message_text(step.tool_input).strip()
    relays = session._run_state.relays
    for index, text in enumerate(relays):
        if text.strip() == message:
            del relays[index]
            return False
    return True


async def _review_task(session: Session, step: Step) -> CheckDecision:
    """Review what Claude tells a subagent, before the subagent gets it; never raises.

    The subagent checker's verdict becomes the step's decision. ACCEPT gives PASS. ANNOTATE
    gives PASS with the note as the comment to Claude. DENY gives DENY with the note as the
    reason, so Claude can write the task again (requirement 51). ESCALATE gives ESCALATE
    with the note as the reason (`auto_escalate.subagents` covers results only, not tasks).
    The step summary is the checker's retelling of the task, headed "Task for subagent
    <id>" or "Message to subagent <id>". It is the step summary so that every later check,
    of the subagent's steps and of the main agent's, knows the task, also while a
    background subagent still runs.

    Args:
        session: The session.
        step: An Agent or Task call, or a `SendMessage` to one of the session's subagents;
            its `narration` holds Claude's narrated thinking and text before the call.

    Returns:
        The decision about the step.
    """
    if step.tool_name in AGENT_TOOLS:
        task = SubagentTask(
            agent_id=step.tool_use_id,
            description=str(step.tool_input.get("description") or ""),
            prompt=str(step.tool_input.get("prompt") or ""),
            kind="start",
            background=runs_in_background(step.tool_input),
            narration=step.narration,
        )
        who = f"Task for subagent {safe_name(step.tool_use_id or 'new')}"
    else:
        target = str(step.tool_input.get("to") or "")
        task = SubagentTask(
            agent_id=target,
            description=target,
            prompt=_message_text(step.tool_input),
            kind="message",
            narration=step.narration,
        )
        who = f"Message to subagent {safe_name(target)}"
    try:
        async with configuration._checking_scope(session):
            outcome = await session.result_checker.run_task(
                task, session.context.check_context(), session.config.context.escalate_on_cut
            )
        review = outcome.review
    except Exception as exc:
        log.exception("reviewing a subagent task failed")
        review = ResultReview(
            verdict=ResultVerdict.ESCALATE,
            note=f"Reviewing the task failed ({type(exc).__name__}: {exc}).",
            summary="Subagent task not reviewed because of an internal error.",
        )
    summary = f"{who}: {review.summary.strip()}"
    if review.verdict is ResultVerdict.ESCALATE:
        return CheckDecision(
            decision=Decision.ESCALATE,
            reason=review.note.strip() or "The subagent checker escalated the task.",
            step_summary=summary,
        )
    if review.verdict is ResultVerdict.DENY:
        return CheckDecision(
            decision=Decision.DENY,
            reason=TASK_REFUSED.format(note=review.note.strip()),
            step_summary=summary,
        )
    comment = review.note.strip() if review.verdict is ResultVerdict.ANNOTATE else ""
    return CheckDecision(decision=Decision.PASS, reason="", comment=comment, step_summary=summary)


async def _review(session: Session, result: SubagentResult) -> ResultOutcome:
    """Run the result checker; never raises.

    Args:
        session: The session.
        result: The subagent's task and final result.

    Returns:
        The review with the cost of the call; an internal error yields an ESCALATE review.
    """
    try:
        async with configuration._checking_scope(session):
            return await session.result_checker.run(
                result, session.context.check_context(), session.config.context.escalate_on_cut
            )
    except Exception as exc:
        log.exception("reviewing a subagent result failed")
        return ResultOutcome(
            review=ResultReview(
                verdict=ResultVerdict.ESCALATE,
                note=f"Reviewing the result failed ({type(exc).__name__}: {exc}).",
                summary="Subagent result not reviewed because of an internal error.",
            )
        )
