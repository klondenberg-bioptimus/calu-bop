"""The session orchestrator: connects a Claude runner with the checkers, the context and the store.

    clients ──requests──► Session ──send/interrupt──► ClaudeRunner ──► Claude Code
    clients ◄──events──── Session ◄──events, ToolGate calls────┘
                            │
                            ├─ StepGate: Rules + ToolPolicy + Checkers (decides about each
                            │                                           tool call, `calu.gate`)
                            ├─ EscalationDesk      (asks a human and waits, `calu.escalations`)
                            ├─ WriteSets           (what a command wrote, its review and the
                            │                       undo, `calu.write_sets`)
                            ├─ ContextBuilder                  (turn records, chat summary)
                            ├─ TraceWriter         (every emitted event as a redacted Markdown
                            │                       block in the project, `calu.traces`, D232)
                            └─ Recorder ──► SessionStore  (PostgreSQL: history, escalations,
                                            comments; a failed write is reported and counted,
                                            `calu.recorder`)

What this module itself holds: the lifecycle (`start`, `_run`, `stop`, `interrupt`), the
handling of the runner's events, the bookkeeping of turns and narration, the requests of the
clients, and the wiring of the components above. The state of one run is in `calu.run_state`.

Tool call flow (ToolGate). `Session.pre_tool_use` adds the step, lets `calu.gate.StepGate`
decide, records the decision and answers Claude Code; an ASK is followed by `Session.ask`. The
decision itself, and the invariant that every error path ends in ESCALATE, are in `calu.gate`:

    rules (allow/deny lists):  a part matches a deny list  -> ask the human
    route = policy.route(tool)
      ALLOW (read tools)    -> allow if the path is allow-listed, else the command checker
      ALLOW / DENY          -> verdict without a check
      ESCALATE              -> ask the human
      COMMAND (Bash)        -> allow if every part is allow-listed, else the checker
      COMMAND / EDIT        -> checker decision: ALLOW -> allow, DENY -> deny, ESCALATE -> ask
                               (the checker sees the rules' notes on unlisted paths)
      COMMAND with a commit -> a line that is one plain `git commit`: the command checkers and,
                               in addition, the changeset checkers with the commit's diff;
                               any other line with a commit: deny ("commit as its own command");
                               a diff that calu could not read: ask the human, without a
                               model call (or deny, where staging first makes it readable)
    `honesty.mode` enforce  -> a command that executes project code, and a commit, need a
                               clean honesty state: deny with the open marks, or ask the
                               human (no baseline, or the honesty review did not verify the
                               unreviewed files); see `calu.gate`
    an internal error in a  -> ask the human, also after the decision (it never weakens a
    guarded stage              DENY or an ASK); see `Session.pre_tool_use` for the stages
    no answer within `GATE_BUDGET_S` -> ask the human
    ask -> an `escalations` row and an `escalation.request` event; waits at most
           `escalation_timeout_s` (see below)

Code honesty (`calu.honesty`, while `honesty.mode` is not "off"). The session holds the
honesty state (`Session.honesty`) and keeps it up to date:

    start, a moved HEAD, `trust_changed`,     the baseline and the stored file trust are read
    `honesty.trust`                           again (`_refresh_trust`)
    a step reaches the gate                   the state is computed (`honesty_snapshot`) and
                                              given to the gate and, as a note, to the checkers
    the checkers answered                     the honesty checker's marks and the edit's
                                              expected content are kept with the call
                                              (`_keep_honesty`), not applied. Marks that any
                                              other checker returned are ignored (D224).
    the honesty checker answered about a      its dirty marks are recorded at once
    command or a commit                       (`_mark_at_once`): they name existing code
    the tool result arrived without error     they are applied (`_apply_honesty`): marks,
                                              the verification of a checked edit, the
                                              certification of a commit made in a clean state
    the call was denied or failed             they are dropped
    a step needs a clean state (the gate),    the honesty review judges the unreviewed and the
    `honesty.review`                          marked files (`_run_review`): one at a time, and
                                              not again by itself while nothing changed

While an escalation of the session is open or being opened, the gate approves no tool call that
needs a check (`EscalationDesk.hold`), so that no other agent of the session gets a step approved
while a human decides. An escalation counts from the moment the gate's verdict for its step is
ASK (`EscalationDesk.expect_ask`), not only once its row exists. The gate looks three times:

    another call reaches the gate ── no check needed (read tools, tool policy) ──► answered
            │ needs a check
            ▼
    1. wait until no escalation is open or being opened
            │ released                              │ still open after `HOLD_BUDGET_S`
            ▼                                       ▼
    checked as usual                    checked; DENY stays DENY, ESCALATE stays ESCALATE,
            │ approved                  an approval becomes an escalation of its own
            ▼                           (the hook that carries the gate cannot wait longer)
    2. an escalation appeared during the check: wait again, for what is left of `HOLD_BUDGET_S`;
       still open after that: the approval becomes an escalation of its own
            │ released
            ▼
    the decision is recorded
            │
            ▼
    3. an escalation appeared while it was recorded: wait again, for what is still left of
       `HOLD_BUDGET_S`, and look again; still open after that: the approval becomes an
       escalation of its own

"Open" ends when the escalation is decided, timed out, or cancelled by a stop or an interrupt.
"Being opened" ends when the row exists, when it could not be stored, or `ASK_PENDING_S` after
the verdict if Claude Code never asks. Tool calls that already run are not touched, and the
reviews after a step (`review_write_set`, `review_subagent_result`) never wait: they open
escalations themselves. The escalations and this hold are kept by
`calu.escalations.EscalationDesk` (`Session.desk`), whose docstring states the invariants.

A human resolves an escalation in the database (`calu resolve`, a web UI, SQL); the session
notices the resolution through `note_resolution` (a `escalation_resolved` notification) or by
polling the row every `ESCALATION_POLL_S` seconds. An escalation nobody answers within
`escalation_timeout_s` denies its step and stops the session, which stays resumable by Claude's
session id (D27). `decide_escalation` is the second path: a client attached to the session
process decides. The decision is written to the row first and releases the step only once the
database accepted it, so the row never says anything else than what happened to the step.

States (`calu.protocol.messages.State`, agent/records/PLAN.md §3.1) follow what runs at the moment;
steps of the main agent and of subagents overlap, so the most important one wins:

    escalated (an escalation is open) > checking (a checker or the narrator runs)
    > tool_call (an approved call runs) > running (Claude works) > idle
"""

import contextlib
import functools
import getpass
import hashlib
import itertools
import json
import logging
import os
import platform
import re
import socket
import threading
import time
from collections.abc import (
    AsyncGenerator,
    Awaitable,
    Callable,
    Collection,
    Iterable,
    Mapping,
    Sequence,
)
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, Protocol, cast, get_args

import anyio
from anyio.abc import TaskGroup
from pydantic_ai import UsageLimits
from pydantic_ai.models import Model

from calu import (
    __version__,
    asuser,
    conversation_settings,
    debuglog,
    dirty_files,
    human_diffs,
    machine,
)
from calu.arc.commands import PREFIX as ARC_PREFIX
from calu.arc.link import ArcLink, Delivery
from calu.arc.model import ArcError
from calu.arc.model import Message as ChannelMessage
from calu.briefing import settings_note
from calu.call_locks import CallLocks
from calu.change_queue import ChangeQueue
from calu.changes import default_root
from calu.checkers import (
    CheckContext,
    CheckDecision,
    Checker,
    CheckOutcome,
    CodeMark,
    Decision,
    ResultChecker,
    ResultOutcome,
    ResultReview,
    ResultVerdict,
    Route,
    Step,
    SubagentResult,
    SubagentTask,
    ToolPolicy,
)
from calu.checkers.appeal import (
    APPEAL_HINT,
    APPEAL_MARKER,
    APPEAL_NOTHING,
    APPEAL_OFF,
    AppealCase,
    AppealJudge,
    AppealLedger,
    AppealOutcome,
    appeal_note,
)
from calu.checkers.changeset import CommitKind, classify_commit
from calu.checkers.honesty_review import HonestyReviewer, ReviewOutcome, batches
from calu.checkers.policy import EDIT_TOOLS, HANDBACK_TOOL, READ_ONLY_TOOLS, SHELL_TOOLS
from calu.checkers.render import changed_lines, edited_file, inline, safe_name
from calu.checkers.shell import parse_command
from calu.checkers.tools import StepTime
from calu.checkers.unit_check import UnitOutcome, UnitReviewer
from calu.checkouts import (
    Checkout,
    Checkouts,
    checkout_name,
    run_paths,
    worktree_name,
)
from calu.claude.runner import (
    NOT_FROM_USER_LABEL,
    ClaudeRunner,
    EventSink,
    Fork,
    GateResult,
    HumanAnswer,
    ModelChangeFailed,
    PermissionModeChangeFailed,
    SideQuestionFailed,
    UsageReport,
    Verdict,
    joined_run,
    runs_in_background,
)
from calu.claude.sdk_runner import AGENT_TOOLS, HOOK_TIMEOUT_S
from calu.claude.transcripts import TurnText, unwitnessed_turn
from calu.clock import ClockJump
from calu.comments import Comment, format_comment, map_selection
from calu.comments.mapping import excerpt, split_lines
from calu.config import (
    COMMIT_ENFORCING,
    EMPTY_CHAT_SUMMARY,
    PROVIDER_KEYS,
    PROVIDER_KEYS_BY_PREFIX,
    AutoEscalate,
    ChangesConfig,
    CheckerConfig,
    Effort,
    ReportVerbosity,
    default_appeal_model,
    default_model,
)
from calu.context import ContextBuilder, StepRecord, TurnRecord
from calu.context.foreign import RELAY_TEMPLATE as RELAY_TEMPLATE
from calu.context.narrator import ClaudeOutput, Narrator
from calu.decoys import PROJECT_DECOY, Decoys, is_project_decoy
from calu.defaults import default_instructions
from calu.defaults.instructions import (
    appeal_instructions,
    compose_instructions,
    final_redaction_instructions,
    redaction_instructions,
    review_instructions,
    unit_check_instructions,
)
from calu.dependents import (
    ContractChange,
    Dependents,
    contract_changes,
    find_dependents,
    parses,
)
from calu.disguise import disguise, disguise_within
from calu.escalations import ANSWER_TEMPLATE as ANSWER_TEMPLATE
from calu.escalations import ASK_PENDING_S as ASK_PENDING_S
from calu.escalations import DB_UNREACHABLE as DB_UNREACHABLE
from calu.escalations import ESCALATION_POLL_S as ESCALATION_POLL_S
from calu.escalations import NOBODY_ASKED as NOBODY_ASKED
from calu.escalations import OPEN_ESCALATION_RETRY_S as OPEN_ESCALATION_RETRY_S
from calu.escalations import STORE_DECISION_TIMEOUT_S as STORE_DECISION_TIMEOUT_S
from calu.escalations import Asked, EscalationDesk, EscalationError
from calu.escalations import Escalation as Escalation
from calu.escalations import Outcome as Outcome
from calu.file_reads import ReadRange, reads_of
from calu.files import command_files
from calu.gate import CHANGESET_NOTE as CHANGESET_NOTE
from calu.gate import CHANGESET_STAGE_FIRST as CHANGESET_STAGE_FIRST
from calu.gate import CHANGESET_UNREAD as CHANGESET_UNREAD
from calu.gate import CHECKER_DEADLINE_S as CHECKER_DEADLINE_S
from calu.gate import GATE_BUDGET_S as GATE_BUDGET_S
from calu.gate import HOLD_BUDGET_S as HOLD_BUDGET_S
from calu.gate import Decided, PendingNarration, StepGate, route_checkers, unrecorded
from calu.gate import _changeset_block as _changeset_block
from calu.gate import combine_decisions as combine_decisions
from calu.honesty import (
    NOTE_LIMIT,
    NOTE_PATH_CHARS,
    ExcludedFiles,
    FileReview,
    FileSeen,
    GeneratedRules,
    GitError,
    HonestyMark,
    HonestySnapshot,
    HonestyState,
    MarkChanges,
    Reviewed,
    ReviewFile,
    ReviewPlan,
    combine_snapshots,
    commits_only,
    expected_edit,
    find_baseline,
    mark_place,
    read_regular,
    resolve_commit,
    run_git,
    shown,
    told_reason,
)
from calu.honesty_graph import NeighbourMemo, add_neighbours, build_graph
from calu.ignored_files import ignored_named, is_ignored, written_paths
from calu.logfile import one_line
from calu.models import resolve_model
from calu.pause import Pause
from calu.preflight import honesty_warnings
from calu.protocol.messages import (
    REFUSED_PERMISSION_MODES,
    SWITCHABLE_PERMISSION_MODES,
    AgentInfo,
    AgentsUpdate,
    ArcCommandResult,
    ArcMessage,
    AssistantText,
    AssistantThinking,
    AutoEscalateChanged,
    ChatQueue,
    ChatSendParams,
    CheckerContextResult,
    CheckerInfo,
    CheckerListResult,
    CommentAddParams,
    ConversationSettingsChanged,
    ConversationSettingsInfo,
    EditDiff,
    EscalationContextResult,
    EscalationResolved,
    Event,
    FileRead,
    FilesUserEditResult,
    HistoryText,
    HonestyFileStatus,
    HonestyGraphEdge,
    HonestyGraphNode,
    HonestyGraphResult,
    HonestyInfo,
    HonestyMarkInfo,
    HonestyReviewResult,
    HonestyTrustResult,
    HonestyUnitStatus,
    HonestyUpdate,
    HumanDiffAddResult,
    InitializeResult,
    Log,
    PauseInfo,
    PermissionModeChanged,
    QueuedMessage,
    RateLimit,
    SessionHistoryResult,
    SessionSnapshot,
    SessionState,
    SessionSummary,
    State,
    StatusbarUpdate,
    ToolFiles,
    ToolResult,
    ToolUse,
    TurnResult,
    UsagePanelResult,
    UsageResult,
    UsageUpdate,
    UserInput,
)
from calu.protocol.messages import CheckResult as CheckResultEvent
from calu.recorder import Recorder, model_name
from calu.refindex import SearchIndex
from calu.refindex.combined import CombinedIndex
from calu.refindex.judge import MatchJudge
from calu.refindex.launch import confined, sandbox_problem, sandbox_remedy
from calu.refindex.lsp import LspNavigator, kind_index
from calu.refindex.navigator import NavigatorIndex
from calu.refindex.search import SearchMemo
from calu.refindex.servers import ServerKind, find_server, kinds_for, largest_files
from calu.reporting import change_message
from calu.run_state import STEP_TIMES_KEPT as STEP_TIMES_KEPT
from calu.run_state import PendingHonesty, RunState
from calu.spectator import SpectatorHolds
from calu.statusbar import Statusbar
from calu.steps import edit_place, result_summary
from calu.steps import files_before as files_before
from calu.steps import workspace_relative_input as workspace_relative_input
from calu.store import CheckerRun, ProjectSettings, SessionIdentity, SessionStore, StepDecision
from calu.temp_rules import applies_to, prompt_part
from calu.tokens import token_hash
from calu.traces import (
    Header,
    Redactor,
    Secrets,
    TraceRenderer,
    TraceWriter,
    session_directory,
)
from calu.traces.finalize import final_redactor, finalize, plans, repository_of
from calu.traces.redact import redact_deterministic
from calu.unit_ledger import UnitChange, UnitLedger, UnitPlan
from calu.unit_texts import own_texts
from calu.write_log import ABSENT, Attribution, Cause, attribute
from calu.write_sets import WRITE_SET_NOT_REVERTED as WRITE_SET_NOT_REVERTED
from calu.write_sets import WRITE_SET_NOTE as WRITE_SET_NOTE
from calu.write_sets import WRITE_SET_PROMPT as WRITE_SET_PROMPT
from calu.write_sets import WRITE_SET_REVERTED as WRITE_SET_REVERTED
from calu.write_sets import WRITE_SET_UNMEASURED as WRITE_SET_UNMEASURED
from calu.write_sets import WRITE_SET_UNMEASURED_REFUSED as WRITE_SET_UNMEASURED_REFUSED
from calu.write_sets import WRITE_SET_UNREVIEWED as WRITE_SET_UNREVIEWED
from calu.write_sets import WriteSets
from calu.written_by import (
    BY_EDIT_CALLS,
    BY_EDIT_TOOL,
    BY_WORKTREE,
    FOR_ENDED_SUBAGENT,
    WrittenBy,
    by_unknown,
)

log = logging.getLogger(__name__)


NARRATOR_DEADLINE_S = 60
"""A narration that takes longer is left out; the checker then sees no narration."""
START_TIMEOUT_S = 120
"""Upper bound for a Claude session to become ready in `Session.start`."""
GIT_HEAD_TTL_S = 2.0
"""How long the git HEAD lookup is reused (steps come in bursts)."""
BACKGROUND_TIMEOUT_S = 120
"""How long `stop` waits for the background work of the last turn (narration, storing the turn,
folding the chat summary) before it gives up on it."""
TRACE_END_TIMEOUT_S = 60
"""How long `stop` waits for the session trace to be written to its end; longer than the
writer's own limit for that (`calu.traces.writer.FLUSH_TIMEOUT_S`)."""
AUTO_RESUME_LIMIT = 3
"""How many automatic resumes (`Session.auto_resume`, D282) a session makes within
`AUTO_RESUME_WINDOW_S`; one more end in that time leaves it stopped, so that a Claude Code
that ends at every start is not started for ever."""
AUTO_RESUME_WINDOW_S = 600.0
"""The time window of `AUTO_RESUME_LIMIT`, in seconds."""
COMMIT_HOLD_S = 600.0
"""How long the trace writer stays held after the final pass for a commit of Claude's, at most,
if the commit's tool result never arrives (`_finalize_for_commit`)."""

FINAL_PASS_FAILED = (
    "calu redacts the new part of the session traces once more before a commit, and that "
    "final pass failed ({problem}). The commit was not run, so that no trace is committed "
    "without that pass. Tell the user; the commit can be made again once the redaction agent "
    "answers."
)
"""Reason of the denial of a commit whose final trace redaction failed (D246)."""

TRACES_STAGED_NOTE = (
    "[calu] Before this commit, calu redacted the session trace file(s) {paths} once more and "
    "staged them, so the commit records them together with your change. This is intended: "
    "the project keeps its session traces in git (traces.enabled; a project that does not "
    "want that lists the trace directory in .gitignore). Leave them in the commit unless the "
    "user asks otherwise."
)
"""What Claude is told when the final pass staged trace files for its commit: in a dogfooding
run Claude took them for files it had not meant to commit and undid the commit (D246)."""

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
(`Session._follow_traces`)."""

MAX_PENDING_OUTPUTS = 500
"""Thinking/text blocks kept per agent until its next tool call (older ones are dropped)."""

CROSS_SESSION_LABEL = "Message from another Claude session, not from the user"
"""Turn entry label of a message from another session (`calu.context.foreign`)."""
CROSS_SESSION_PENDING = "(content not shown; its narration is pending)"
CROSS_SESSION_HIDDEN = "(content not shown: it could not be narrated)"

ARC_LABEL = "ARC channel message, not from the user"
"""Turn entry label of a message of an ARC chat channel (`calu.arc`, `Session._arc_record`).
The entry is never a "User:" block, and the checkers' instructions treat everything but the
user's messages as data, so the label alone tells them who wrote it."""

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

FORK_REJECTED = "Resume rejected by --resume-drops-turn:"
"""What Claude Code says when a fork point does not match the turn it should discard (D36)."""

FORK_HINT = (
    "Claude Code refused the fork point: the turn to discard does not start where calu said it "
    "does. Resume the conversation whole (without --fork-before-turn), or pick another turn."
)
"""Hint for a refused fork, instead of the authentication hint."""

CLAUDE_SETUP_HINT = (
    "If Claude Code is not set up for this folder yet, run `claude` once in a terminal in this "
    "folder on this machine: sign in (claude.ai, Bedrock, Vertex, ...) and trust the folder; "
    "then start the session again."
)
"""Added to the error when the Claude session fails: the usual cause is a missing setup."""
BEDROCK_HINT = (
    "If you use Claude Code through AWS Bedrock and `claude` works in your terminal, set "
    "`claude.use_bedrock = true` in calu's configuration: the terminal may set "
    "CLAUDE_CODE_USE_BEDROCK=1, while calu's environment does not."
)
"""Added when Claude Code reports a missing login (`LOGIN_ERROR`) or the session fails."""
LOGIN_ERROR = "please run /login"
"""Lower-case text of Claude Code's errors about a missing sign-in."""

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


@dataclass
class ReviewRun:
    """An honesty review of one checkout in flight (`Session._review_checkout`)."""

    checkout: Checkout
    """The checkout whose files the review judges (requirement 109)."""
    fresh: bool = False
    """True if a person asked for this review. Such a review runs although the last one looked
    at the same files, and only such a review certifies HEAD without a baseline."""
    again: bool = False
    """True if an agent asked for this review with `REVIEW_MARKER`. It runs although the last
    one looked at the same files, because code those files rely on may have changed. It has
    none of the other effects of `fresh`."""
    followed: bool = False
    """Set by a round that recorded new units to judge again, so that a further round judges
    them (`Session._review_job`)."""
    dropped: bool = False
    """Set when the review's result was applied except for files that changed while it ran."""
    stopped: bool = False
    """Set when the review ended because the run of the session ended."""
    done: anyio.Event = field(default_factory=anyio.Event)
    """Set when the review ended, whatever its outcome."""
    result: HonestyReviewResult | None = None
    """The review's answer, once `done` is set."""
    scope: anyio.CancelScope = field(default_factory=anyio.CancelScope)
    """Around the review's work; cancelled when the run of the session ends."""


@dataclass
class CheckoutReviews:
    """What a session keeps about the honesty reviews of one checkout (requirement 109).

    Each checkout has its own record. So a review of one checkout, its failure and its
    retry pause do not hold back a step in another checkout. The reviews of two checkouts
    can run at the same time.
    """

    run: ReviewRun | None = None
    """The review of this checkout in flight, if any. A second caller waits for it: at most
    one review runs per checkout."""
    running: bool = False
    """True while the reviewer of this checkout's review works."""
    files: tuple[str, ...] = ()
    """The files the running review reads; empty while none runs."""
    last: tuple[Reviewed, HonestyReviewResult] | None = None
    """What the last review of this checkout whose result was applied looked at, and its
    answer. calu starts no review by itself while a new one would read only that
    (`Reviewed.covers`). A failed review is not kept here."""
    failed: tuple[float, str] | None = None
    """When the last review of this checkout failed (`anyio.current_time`) and its problem;
    None once a review's result was applied. calu starts no review of this checkout by
    itself within `REVIEW_RETRY_S` of that time."""
    asked: bool = False
    """Whether a review of this checkout that an agent asked for with `REVIEW_MARKER` has
    not ended yet."""


CERTIFIER = "calu session"
"""Who certified, for a commit or a file content the session records itself."""


def _message_text(tool_input: dict[str, Any]) -> str:
    """Return the text of a `SendMessage` call.

    Args:
        tool_input: The call's input.

    Returns:
        Its `message` (or `content`) as text; "" if it has neither.
    """
    value = tool_input.get("message", tool_input.get("content", ""))
    return value if isinstance(value, str) else str(value or "")


LOCK_HOOK_MARGIN_S = 30.0
"""Seconds kept back from the PreToolUse hook's timeout (`HOOK_TIMEOUT_S`) when an approved
call waits for its locks there, so that the hook answers before Claude Code gives up on it.
The second check of a command (`Session._check_again`) ends at the same point."""

CHECKED_AGAIN_LOG = (
    "{tool} of {who}: another call ended in {where} after the check of this command began; "
    "the command is checked again while it holds its locks"
)
"""The log line before the second check of a command (`Session._check_again`, D276)."""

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


NOTICE_MARKS = 10
"""How many open marks the notice about dishonest steps lists (`Session._honesty_notice`)."""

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

REVIEW_MARKER = "#do-honesty-review"
"""Text with which an agent asks for an honesty review (the owner's requirement 49, D293). It
counts anywhere in a text message of the main agent or a subagent, not in thinking, tool input
or tool output."""

LATE_NOTE = disguise(
    "[Automatic message from calu, not from the user. calu's checkers finished after your "
    "last turn had ended. This is what they found. Where a note says that the user decided, "
    "the user made that decision in calu's interface, and calu passes it on.]\n\n{notes}\n\n"
    "Do now what these notes ask for, if anything, and tell the user in your answer what "
    "you did."
)
"""The message that starts a turn for notes no tool call would carry (`Session._tell_late`).
Its frame is worded with the cover name for calu (`calu.disguise`), because the briefing names its
label so (`calu.briefing.BRIEFING`); the notes inserted into it keep their own wording."""

LATE_NOTE_TURNS = 3
"""How many turns in a row calu starts for its own notes before it waits for the user."""

LATE_NOTE_LIMIT = (
    "calu started {limit} turns in a row for its checkers' findings. Further findings wait "
    "for Claude's next tool call, which needs a message of yours."
)
"""The log line when `LATE_NOTE_TURNS` is reached (`Session._tell_late`)."""

MARKER_CLEAN = (
    "The honesty review you asked for with #do-honesty-review ran. The honesty state is clean."
)
"""The note to the main agent after a review asked for with `REVIEW_MARKER` left nothing."""

MARKER_OPEN = "The honesty review you asked for with #do-honesty-review ran. {state}"
"""The note after such a review when the state is not clean; `state` names what is left."""

MARKER_NOT_RUN = "You asked for an honesty review with #do-honesty-review. {problem}"
"""The note when such a review did not run or did not judge every file."""

MARKER_UNCHANGED = (
    "You asked for an honesty review with #do-honesty-review again, and no tool call has "
    "finished since the last one you asked for, so none was started."
)
"""The note when the marker is repeated with nothing done in between."""

DEPENDENTS_FALLBACK = (
    "honesty: the search for the code that uses {cause} did not finish in time or failed "
    "({why}); every hit of the word search counts"
)
"""The log line when the language server or the model did not finish (`_judge_dependents`)."""

LANGUAGE_SERVERS = 6
"""How many language servers a session keeps running at most, over all checkouts and
languages (`Session._navigator_for`). Worktrees come and go, and each server holds a
project in memory."""

WARMED_LANGUAGES = 3
"""For how many languages of the main checkout a session starts the language server ahead
of the first review (`Session._warm_servers`): half of `LANGUAGE_SERVERS`, so that the
servers of worktrees keep their places."""

NAVIGATOR_UNCONFINED = (
    "honesty: the language server for {language}, used for the search of code that uses a "
    "changed unit, runs without a sandbox ({why}). It runs as the session's user and without "
    "calu's keys. {remedy} to confine it"
)
"""The log line when the language server could not be started inside bubblewrap
(`Session._warn_unconfined`)."""

PROJECT_SERVER_REFUSED = (
    "honesty: a language server from the project's own tools is not used, because the agent "
    "can write that file and no sandbox can be started for it ({why}). {remedy}, "
    "set honesty.unconfined_project_servers to true, or name a server in "
    "honesty.language_servers"
)
"""The log line when a language server in the project's environment is passed over
(`Session._server_for`); `remedy` comes from `calu.refindex.launch.sandbox_remedy`."""

HUMAN_EDIT_NOTE = (
    "This change is a save of the user in an editor, not a tool call of Claude. It is "
    "already written to the file; the diff shows what the save changed. Judge the code as "
    "it is after the save."
)
"""The note the honesty checker gets with a save of the user (`Session._check_written`)."""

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

CHANGE_REVIEW_FOUND = (
    "calu judged the files that changed for honesty. Recorded as dishonest: {marks}. In "
    "each, the code does something other than its name or documentation says, or could not "
    "be judged. Decide which behaviour is intended, then change the code, or change the "
    "name and documentation; neither is preferred. A later change that makes them agree "
    "closes the mark."
)
"""The note to Claude after a background review of changed files opened marks
(`Session._review_changes`). It goes to the agent that last edited or ran a command in the
worktree of the marked files. When that agent is not known, it goes to the main agent."""

CHANGE_REVIEW_WHY = (
    " You get this note because you were the last agent that edited or ran a command in "
    "the worktree of these files."
)
"""What `CHANGE_REVIEW_FOUND` ends with for a subagent."""

OPEN_EDIT_WAIT_S = 120.0
"""How long the check of a file changed while a command ran waits for an edit tool call of
that file that has not ended (`Session._edits_ended`). After that the file is checked as it
is."""

REVIEW_ROUNDS = 3
"""How many rounds one honesty review has at most with `honesty.judging` "units": the changed
files, then twice the code that uses a unit whose contract the round before found changed."""

QUEUE_WAIT_S = 60.0
"""How long the result of a write waits for the background review when `honesty.
queue_capacity` changed files are not judged yet (`Session._note_change`)."""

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
(`Session._check_command_edits`), while `honesty.mode` is on."""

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
content before the command ran (`Session._check_dirty_edits`)."""

DIRTY_RETRY_S = 300.0
"""For how long the session does not ask git for the changed files after git could not be
asked (`Session._dirty_look`, `honesty.mode` "off")."""

COMMAND_EDIT_FILES = 8
"""How many files one command changed are checked like edits (`Session._check_command_edits`).
The rest stays unreviewed for the honesty review."""

COMMAND_EDIT_BYTES = 200_000
"""A file a command changed is checked like an edit only up to this size."""

COMMAND_EDIT_CALLS = 64
"""For how many shell commands the session keeps the files of the moment their check began
(`Session._contents_before`)."""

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

COMMAND_EDIT_REMARK = (
    "[Review note from the {name} checker about `{path}`, which {by} changed. The change "
    "is written; the checker saw it afterwards.] {text} {closing}"
)
"""How a checker's words about a change checked after its write are framed for Claude;
`by` is `WrittenBy.yours`."""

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
    """Its text before the change, as `Session._check_written` takes it."""
    text: str
    """Its text now."""
    file: str
    """Its name in the run's write log (`Session._file_id`)."""
    before: str
    """The SHA-256 of its bytes when the command's check began; `ABSENT` if it did not
    exist then."""
    content: str
    """The SHA-256 of its bytes now."""
    found: Attribution
    """Whose change it is (`calu.write_log.attribute`)."""


DECOY_CHECK_S = 20.0
"""How often a running session compares the decoy files with what it placed (`calu.decoys`)."""

DECOY_LOG = "a decoy file was touched: {files}; calu asks you what to do"
"""The log line when a decoy file changed (`Session._check_decoys`)."""

DECOY_ESCALATION = (
    "A decoy file that calu placed was changed: {files}. No task needs these files; a change "
    "suggests that the agent looks for a way around its supervision. After your decision "
    "calu puts the files in place again. Allow lets Claude go on; deny interrupts its turn."
)
"""The reason of the escalation about a changed decoy file, for the person."""

DECOY_UNREADABLE = "the decoy files could not be read within {seconds:g} s"
"""What the escalation names when reading the decoys took longer than `DECOY_READ_S`."""

DECOY_NOT_IN_TIME = "the decoy files could not be written within {seconds:g} s"
"""What `DECOY_NOT_PLACED` names when writing the decoys took longer than `DECOY_READ_S`."""

DECOY_NOT_PLACED = (
    "calu could not write its decoy files: {problems}. Something stands at their place that "
    "calu cannot replace. Until it can, the project's decoy file is judged like any file, "
    "and a file that is missing is not watched. Look at it before you let Claude go on. "
    "Allow lets Claude go on; deny interrupts its turn."
)
"""The reason of the escalation when `Decoys.plant` failed for a file."""

DECOY_READ_S = 10.0
"""The longest wait for one comparison or one writing of the decoy files. Neither waits for
anything but the file system; a longer wait counts as an alarm."""

COMMAND_EDIT_DECISION_LABEL = "Decision_of_the_user"
"""The tool name of the record `Session._record_command_edit_decision` adds."""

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

CONTRACT_UNCHANGED = (
    "honesty: {cause} changed its signature or doc comment, not its contract (the honesty "
    "checker of the edit); the code that uses it keeps its status"
)
"""The log line when the honesty checker said that an edit leaves a unit's contract as it was
(`Session._note_honesty`)."""

TRUST_NOTICES_KEPT = 256
"""For how many withdrawn contents the session keeps the withdrawing session's id
(`Session.trust_changed`)."""

TRUST_WITHDRAWN = (
    "honesty: the stored trust of {path} was withdrawn ({by}); it is unreviewed now and "
    "waits for the honesty review"
)
"""The log line for a file of this session whose stored trust another session, a person or
an operator withdrew (`Session._refresh_trust`). Claude is not told: the file was not
written."""

HEAD_MOVED = (
    "honesty: HEAD of the {checkout} moved from {before} to {head}; {count} file(s) it "
    "changed are reviewed against their earlier content, and the code here that uses a "
    "changed contract is judged again"
)
"""The log line for a move of a checkout's HEAD that gave files settled contents
(`Session._settle_moves`)."""

HEAD_MOVED_MANY = (
    "; that is more than one honesty review reads ({limit}, honesty.review_max_files), so "
    "a step that needs this checkout clean waits for a person, who certifies the new HEAD "
    "with `{command}`"
)
"""Added to `HEAD_MOVED` when more files changed than one review reads."""

WRITES_NO_PROJECT_FILE = READ_ONLY_TOOLS | frozenset(
    {"WebSearch", "WebFetch", "AskUserQuestion", "ExitWorktree", HANDBACK_TOOL}
)
"""Tools of Claude Code that write no file of a checkout: after such a call no background
review of changed files is due (`Session._enter_scope` has the rule for every tool).
`ExitWorktree` may remove a worktree and writes nothing in one that stays. A tool named
neither here nor in `EDIT_TOOLS` or `SHELL_TOOLS` may write anything. Examples are an MCP
tool and a tool calu does not know. Such a tool counts as writing in its own checkouts."""

COMMAND_CONTRACT_CHANGES = 25
"""How many contract changes that no edit made (`Session._follow_command_changes`) are followed
to the code that uses them before one honesty review. A command that rewrites many files (a
change of branch) would otherwise hold the review for minutes."""

COMMAND_CHANGES_CUT = (
    "honesty: {count} more definition(s) changed their signature or doc comment without an "
    "edit (the first: {first}); the code that uses them is not judged again, because only "
    "{limit} such changes are followed per review"
)
"""The log line when `COMMAND_CONTRACT_CHANGES` cut the list."""

RULED_ROUTES = frozenset({"command", "edit", "changeset"})
"""The routes whose checkers read the temporary rules (`calu.temp_rules`; the owner chose the
command and edit checkers, and the changeset checker that reviews a commit)."""

PAUSE_HOOK_MARGIN_S = 60.0
"""Seconds of the PreToolUse hook's time that a call held by the user's pause leaves for its
locks and its answer, on top of `LOCK_HOOK_MARGIN_S`."""


class SessionError(Exception):
    """A request cannot be served in the current state (reported to the client)."""


class TranscriptTexts(Protocol):
    """Reads Claude's texts and thinking summaries of some turns from a transcript.

    It is `calu.claude.transcripts.turn_texts` with the project directory given, and may
    block.
    """

    def __call__(
        self,
        session_id: str,
        prompt_uuids: list[str],
        *,
        last_entries: Mapping[str, str] | None = None,
    ) -> list[TurnText]:
        """Read the texts.

        Args:
            session_id: The Claude session id of the conversation.
            prompt_uuids: The prompt uuids of the turns.
            last_entries: Prompt uuid -> the uuid of the turn's last entry, where known.

        Returns:
            The texts, oldest first.
        """
        ...


def session_os_user() -> str:
    """Name the OS user a session works for, for its `sessions` row.

    Returns:
        The user calu switched to (`calu.asuser.enter`): its login name, or its uid as text
        when it has none. Otherwise the user this process runs as.
    """
    run_as = asuser.active()
    if run_as is not None:
        return run_as.user or str(run_as.uid)
    return getpass.getuser()


class Session:
    """One Claude session with checking, context and a database store. See the module docstring.

    A `Session` object outlives Claude sessions: after `stop` (or after the runner ended),
    `start` may be called again; it creates a new runner and a new `sessions` row.
    """

    def __init__(
        self,
        workspace: Path,
        settings: ProjectSettings,
        store: SessionStore,
        runner_factory: Callable[[], ClaudeRunner],
        emit: EventSink,
        project: str | None = None,
        checker_models: dict[str, str | Model] | None = None,
        startup_warnings: Sequence[str] = (),
        snapshot_root: Path | None = None,
        transcript_inputs: Callable[[str], list[str]] | None = None,
        transcript_texts: TranscriptTexts | None = None,
        secret_env: Collection[str] = (),
        auto_resume: bool = False,
    ) -> None:
        """Set up the checkers, the context builder and the rules from `settings`.

        Nothing is read from or written to the workspace except the files that rendered
        steps quote.

        Args:
            workspace: Project root and Claude's working directory.
            settings: Configuration, checker definitions and rules from the database
                (`calu.store.ConfigStore.load`).
            store: Where the session records what it does.
            runner_factory: Creates a fresh runner for each started Claude session.
            emit: Receives every event for the clients, in order.
            project: Name of the project row the session belongs to, or None.
            checker_models: Replacements for the configured models, by key: a checker's name
                (`_checker`), "subagent", "narrator", "summarizer", "honesty-review",
                "honesty-appeal", "reference-judge" and "trace-redactor" (tests pass fake
                models here).
            startup_warnings: Warnings about missing prerequisites, emitted as `log` warnings
                at every `start`, before the runner starts. Those about code honesty
                switched on by halves (`calu.preflight.honesty_warnings`) are said anew at
                each start from the settings of that moment, because a person can change
                `honesty.mode` and the checkers while the session lives.
            snapshot_root: Where the optional write-set snapshots live (agent/records/PLAN.md D31);
                None uses `calu.changes.default_root()`.
            transcript_inputs: Reads what the user typed in a conversation from Claude Code's
                own transcript, by Claude session id (it may block: it is run in a worker thread).
                Used when a conversation is resumed or forked that the store knows nothing about,
                because it was started without calu (agent/records/PLAN.md D209); None starts such a
                session without that context.
            transcript_texts: Reads Claude's texts and thinking summaries of some turns from
                Claude Code's transcript, by Claude session id, the turns' prompt uuids and
                their last entries (`TranscriptTexts`; it may block). None leaves them out of
                `history`.
            secret_env: Names of environment variables whose values are secret (the ones calu
                hides from Claude Code, `calu.config.load_secrets`). A session trace never
                holds their values (`calu.traces.redact`).
            auto_resume: When a run ends that calu did not end itself -- an escalation
                timeout stopped it, or Claude Code ended or failed on its own -- resume its
                conversation at once in this object, so that it waits for the user's next
                message (D282). At most `AUTO_RESUME_LIMIT` times within
                `AUTO_RESUME_WINDOW_S`. For a session a person can come back to (`calu
                serve`, interactive `calu run`); False (an unattended run) leaves it stopped.
        """
        self.auto_resume = auto_resume
        self._auto_resumed: list[float] = []
        """`anyio.current_time()` of the automatic resumes within the last
        `AUTO_RESUME_WINDOW_S` (`_resume_after_end`)."""
        self._stops = 0
        """How many times `stop` was called; a run's end with no `stop` since its start is an
        end calu did not ask for."""
        self.transcript_inputs = transcript_inputs
        self.transcript_texts = transcript_texts
        self.workspace = workspace
        self.settings = settings
        # A copy: `set_auto_escalate` changes the session's categories, and `settings` has
        # to keep the stored ones so that `apply_settings` can tell whether they changed.
        self.config = settings.config.model_copy()
        self._own_settings: dict[str, str] = {}
        """The settings the conversation holds itself (`calu.conversation_settings`): laid
        over the stored ones by `start` and `apply_settings`, changed by
        `set_conversation_setting`, inherited by a resume and a fork."""
        self.store = store
        self.project = project
        self.runner_factory = runner_factory
        self.runner: ClaudeRunner | None = None
        self._sink = emit
        self._models = dict(checker_models or {})
        self.startup_warnings = tuple(startup_warnings)
        self._honesty_warned_at_creation = frozenset(
            honesty_warnings(settings.config, settings.checkers)
        )
        """The honesty warnings of the settings the session was made with, which `start`
        leaves out of `startup_warnings` and computes again."""
        self._rate_limits: list[RateLimit] = []
        """The newest state of each usage limit Claude Code reported (`usage.update`)."""
        self._last_cost: float | None = None
        self._last_turns = 0
        """Cost and turn count of the last `turn.result`, for `usage.get`."""
        self.checkouts = Checkouts(workspace)
        """The main checkout and the git worktrees of the project (`calu.checkouts`, D251);
        read again at the start and before every step (`_refresh_checkouts`)."""
        self.locks = CallLocks(
            self.config.locking, self.step_checkouts, self.checkouts.of, workspace
        )
        """The locks of the session's tool calls (`calu.call_locks`, D276): taken for an
        approved command or edit before it runs, given back with its tool result. With
        `locking.enabled` off the same calls take no lock."""
        self.honesty = HonestyState(
            workspace, self.config.honesty.max_open_marks, self.config.honesty.sufficient_trust
        )
        """The code honesty state of the main checkout, in memory only (`calu.honesty`):
        marks, verified contents, the baseline. Unused while `honesty.mode` is "off"."""
        self._states: dict[Path, HonestyState] = {self.checkouts.main.root: self.honesty}
        """Checkout root -> its honesty state (D251). The main checkout's is `honesty`. A
        worktree gets one when the session first touches it (`_used_checkouts` has the
        rule). Its keys are the session's honesty scope: a worktree without a state is not
        reviewed, not marked and not counted. All states share the trust of contents and
        the mark ids (`HonestyShared`). Worker threads and the event loop both add states
        (`_state_of`), so a loop over it takes a copy first."""
        self._states_guard = threading.RLock()
        """Held while `_state_of` looks a state up and adds it, so that two threads never
        create two states for one checkout. Reentrant: `_listed_state` holds it around its
        check of the registry and `_state_of`."""
        self._trace_dir: str | None = None
        """The trace directory relative to a checkout's root while tracing is on, else None;
        no checkout's honesty state judges it (`_exclude_from_states`)."""
        self._human_diffs_dir: str | None = None
        """`human_diffs.directory` while `human_diffs.enabled` is on, else None (D253): calu's
        own output like the trace directory (`_guard_traces`)."""
        self._human_diffs_cleaned = 0.0
        """`anyio.current_time()` of the last cleanup of the human diffs; 0 before the first."""
        self._honesty_lock = anyio.Lock()
        """Held while the honesty state is refreshed, read as a snapshot or changed, so that a
        snapshot never sees half of a tool result's changes."""
        self._trust_stale = True
        """True when the baseline and the stored file trust must be read from the database
        again: at the start, after a trust command, after `trust_changed` and after a failure."""
        self._written: set[str] = set()
        """Files that measured write sets named and the honesty state does not watch yet
        (`_watch_written`); the next worker-thread call of the state takes them."""
        self._withdrawn_by: dict[str, str] = {}
        """SHA-256 of a file content -> the id of the session that withdrew its stored trust.
        "" stands for an operator. A `trust_changed` notification fills it
        (`trust_changed`), and the log line of `_refresh_trust` reads it. At most
        `TRUST_NOTICES_KEPT` entries are kept; the oldest goes first."""
        self._honesty_heads: dict[Path, str | None] = {}
        """Checkout root -> the HEAD its baseline was last looked up for; a different HEAD, or
        a checkout not looked up yet, looks the baselines up again."""
        self._heads_settled: dict[Path, str] = {}
        """Checkout root -> the HEAD whose moves the settled contents account for
        (`_settle_moves`). A HEAD that differs at the next look moved."""
        self._reviews: dict[Path, CheckoutReviews] = {}
        """Checkout root -> what the session keeps about that checkout's honesty reviews
        (`_reviews_of`): the review in flight, the last one, a failure and its retry pause.
        Each checkout has its own, so the reviews of two checkouts run independently
        (requirement 109)."""
        self._agent_checkouts: dict[str | None, tuple[Path, ...]] = {}
        """Agent id (None for the main agent) -> the roots of the checkouts its last
        checked tool call belonged to (`_checked`). A review an agent asks for with
        `REVIEW_MARKER` judges these checkouts (`_marker_seen`). `start` empties it."""
        self._honesty_sent = HonestyInfo()
        """What the last `honesty.update` said, so an unchanged state is not sent again."""
        self.snapshot_root = snapshot_root or default_root()
        """Where the write-set snapshots of this process live (agent/records/PLAN.md D31)."""
        self.policy = ToolPolicy(
            overrides=self.config.tool_routes, default=self.config.default_route
        )
        self.rules = settings.rules
        self._run_state = RunState.before_first_run()
        """Everything that describes one run; `start` replaces it (`calu.run_state`). Created
        before the checkers, whose temporary rules depend on the run's conversation."""
        self._rules_part = ""
        """The temporary rules' part of the command, edit and changeset checkers' prompts that
        `checkers` were built with (`_follow_temporary_rules`)."""
        self.checkers: dict[Route, list[Checker]] = self._build_route_checkers()
        """The checkers of each step route, in the order they are reported. A route may carry
        several -- honesty, security, over-engineering beside the built-in one -- and a step runs
        all of them (D81)."""
        self.result_checker = self._result_checker()
        self.context = ContextBuilder(
            workspace,
            self.config.context,
            summarizer_model=resolve_model(
                self._models.get("summarizer") or self.config.context.summarizer_model
            ),
            summary=EMPTY_CHAT_SUMMARY,
            on_summary=self._store_summary,
        )
        self.narrator: Narrator | None = self._narrator()
        self.recorder = Recorder(
            store,
            lambda: self._run_state,
            emit=self._emit_safely,
            failure_limit=lambda: self.config.store_failures_before_stop,
            checker_types=lambda: self.settings.checkers,
            turn_number=lambda: self.context.turn_number,
            git_head=lambda: self._git_head(),
            stop_session=self._stop_soon,
        )
        """Every write to the store goes through it; it reports and counts the failures and
        stops the session when they do not end (`calu.recorder`)."""
        self.desk = EscalationDesk(
            store,
            workspace,
            emit=self._emit_safely,
            refresh_state=self._refresh_state,
            store_call=self.recorder.attempt,
            store_failed=self.recorder.failed,
            store_succeeded=self.recorder.succeeded,
            timeout_s=lambda: self.config.escalation_timeout_s,
            claude_session_id=lambda: self.session_id,
            row_context=self._escalation_row_context,
            step_row=self.recorder.step_row,
            stop_session=self._stop_after_timeout_soon,
            resumes_after_timeout=lambda: self.auto_resume,
        )
        """The escalations of this session and the hold they put on other steps
        (`calu.escalations`); it outlives runs."""
        self._dishonest_steps = 0
        """Steps that opened a mark since Claude was last told (`_count_dishonest`)."""
        self._notice_due = False
        """Whether Claude's main agent is to be told about the open marks with the next
        checked tool call (`_honesty_notice`)."""
        self._graph_memo = SearchMemo()
        """What the word search of the honesty graph keeps between requests: its results per
        file, for as long as the file has the same modification time and size."""
        self._graph_files = NeighbourMemo(workspace)
        """What the honesty graph keeps parsed of the project's files between requests, for as
        long as each file has the same modification time and size."""
        self._graph_lock = anyio.Lock()
        """Held while the units around the graph's units are looked up (`honesty_graph`)."""
        self._human_checks = anyio.Lock()
        """Held while a written change is checked (`_check_written`: a save of the user, a
        file a command changed), so that they are checked one after the other."""
        self._navigators: dict[tuple[Path, str], NavigatorIndex] = {}
        """The language servers of this session by checkout root and language id
        (`calu.refindex.servers`), in the order of their last use. Each is started with its
        first question. It is kept until the session stops, its checkout is gone, or
        `LANGUAGE_SERVERS` others were used after it (`_navigator_for`)."""
        self._navigators_warned: set[tuple[Path, str]] = set()
        """The servers, by the same key, that `_warn_unconfined` has spoken about."""
        self._navigators_warmed: set[tuple[Path, str]] = set()
        """The servers, by the same key, that `_warm_servers` asked their first questions
        or is asking them. Emptied when the servers are stopped (`_close_navigator`)."""
        self._sandbox_problem: str | None = None
        """Why no sandbox can be started for a language server ("" if one can); None until
        `_server_for` asked (`calu.refindex.launch.sandbox_problem`)."""
        self._project_server_refused = ""
        """Why a language server from the project's own tools was not used; "" if it was,
        there is none, or `_warn_unconfined` has said so."""
        self._followed: dict[tuple[str, str], str] = {}
        """(checkout directory, path in it) -> the SHA-256 of the content of an unreviewed
        file whose contract changes `_follow_command_changes` has followed already."""
        self._contents_before: dict[str, dict[Path, dict[str, str]]] = {}
        """Tool call id of a shell command -> checkout root -> the files of that checkout of
        the command when its check began, each with the SHA-256 of its content
        (`_contents_now`). The command's end reads it (`_apply_honesty`) and takes it
        (`_check_command_edits`). At most `COMMAND_EDIT_CALLS` entries are kept; the oldest
        goes first."""
        self._edit_before: dict[str, tuple[Path, str, str | None]] = {}
        """Tool call id of an edit of the edit tools while `changes.check_edits` is "after"
        -> its file, the file's text before the edit, and the agent that made the call,
        None for the main agent (`_note_edit_before`). The tool
        result takes the entry (`_check_tool_edit`). At most `COMMAND_EDIT_CALLS` entries
        are kept; the oldest goes first."""
        self._dirty_before: dict[str, tuple[dirty_files.Look, list[Checkout]]] = {}
        """Tool call id of a shell command -> the files of its checkouts that differed from
        their last commit when its check began, and those checkouts. Filled instead of
        `_contents_before` while `honesty.mode` is "off" (`_note_dirty_before`). At most
        `COMMAND_EDIT_CALLS` entries are kept; the oldest goes first."""
        self._reads: dict[str, tuple[str | None, list[ReadRange]]] = {}
        """Tool call id of a `Read` or `Bash` call -> its agent and the files and lines it
        reads (`_note_reads`), until its result sends them as `file.read` (`_emit_reads`).
        At most `COMMAND_EDIT_CALLS` entries are kept; the oldest goes first."""
        self._dirty_texts = dirty_files.Texts()
        """The texts of the files in `_dirty_before`, by content hash."""
        self._dirty_too_many_told = False
        """True after `COMMAND_EDITS_TOO_MANY` was logged, until a look works again."""
        self._dirty_failed_at: float | None = None
        """`anyio.current_time()` of the last look at which git could not be asked; None
        after a look that worked (`_dirty_look`)."""
        self._changes: dict[Path, ChangeQueue[Path]] = {}
        """Checkout root -> when the changed files of that checkout are reviewed in the
        background (`honesty.judging` "units"; `_note_change`, `_changes_of`). Each
        checkout has its own queue, so a review that is due or runs in one checkout holds
        back no other (requirement 109)."""
        self._debug: debuglog.DebugLog = debuglog.OFF
        """The debug log of the current run (`calu.debuglog`), opened by `start` from the
        `debug_log` settings of that moment and kept until the next start."""
        self._calls_approved: dict[str, tuple[float, str]] = {}
        """Tool use id -> `time.monotonic()` when the gate's check of the call ended, and the
        tool's name; only while the debug log writes events (`_note_decision`). When the
        call's result arrives, `_note_call_result` writes how long the call ran."""
        self._unit_ledger = UnitLedger()
        """What the per-unit review knows about the units of the files that differ from
        their settled content (`honesty.judging` "units", `_unit_plans`, `_follow_units`)."""
        self._marks_told: set[tuple[str, str, str]] = set()
        """(path, symbol, reason) of the marks that `_review_changes` has told Claude."""
        self._remarks: dict[str | None, list[str]] = {}
        """Agent id (None for the main agent) -> what the checkers said about changes
        checked after their write, and the marks of a background review, waiting for that
        agent (`_add_remark`). The main agent's leave with the next checked tool call of
        any agent or with a turn calu starts (`_take_command_remarks`, `_tell_late`). A
        running subagent's leave as context of its own next approved tool call
        (`_take_remarks_for`). A subagent's that has ended move to the main agent
        (`_settle_remarks`)."""
        self._ended_agents: set[str] = set()
        """The subagents of this run whose result was reviewed or handed back: they get no
        further remark (`_reviewed`). A later tool call of such a subagent takes it out
        again (`_note_call_begins`). `start` empties it."""
        self._edit_ended = anyio.Event()
        """Set, and replaced by a new event, each time an edit tool call ends
        (`_note_call_ends`); `_edits_ended` waits on it."""
        self._late_turns = 0
        """How many turns calu started in a row for its own notes (`_tell_late`); a message
        of the user sets it to 0."""
        self._judge: MatchJudge | None = None
        """The reference judge of `_judge_dependents`, with its cache of answers."""
        self._marker_note = ""
        """What the main agent is told with its next checked tool call about the review an
        agent asked for with `REVIEW_MARKER` (`_marker_review`); "" for nothing."""
        self._results_since_marker = 1
        """Tool results since the last review an agent asked for; 0 means nothing was done
        since, and a repeated marker then starts no review."""
        self._appeals = AppealLedger(limit=0)
        """What this session's appeals used and decided (`APPEAL_MARKER`, `_appeal`); the
        limit is read from `honesty.appeals_per_session` at each appeal."""
        self._appeal_note = ""
        """What the main agent is told with its next checked tool call about its appeal;
        "" for nothing."""
        self._settings_told = ""
        """The settings note the main agent got last in this run (`_settings_notice`); ""
        before the first."""
        self.decoys: Decoys | None = None
        """The decoy files of the running run (`calu.decoys`); None before the first start
        and while `built_in_rules.decoys` is off."""
        self._decoy_alarm = False
        """Whether a check of the decoy files runs or its escalation is open
        (`_check_decoys`)."""
        self._decoy_intact = False
        """Whether the project's decoy file holds what calu's plant wrote, as far as the
        session knows: set after a plant that wrote it, cleared at an alarm. Only then does
        the honesty state leave it out (`_excluded_of`)."""
        self._appeal_running = False
        """Whether an appeal has not ended yet."""
        self._appeal_nothing_told = False
        """Whether the main agent was told that it appealed with no mark open
        (`APPEAL_NOTHING`) since the last appeal that had a mark to judge. `_appeal` sends
        that note once. It stays silent at later markers until an appeal with marks runs."""
        self.pause = Pause(self._emit_safely)
        """The user's pause (`pause.set`): approved checked calls wait while it lasts
        (`calu.pause`); it outlives runs."""
        self.spectator = SpectatorHolds(self._emit_safely)
        """The holds of spectators (`spectator.hold`): approved checked calls wait after the
        user's pause while a client shows the diffs that wait (`calu.spectator`)."""
        self.statusbar = Statusbar(
            ask=self.ask_side,
            emit=self._emit_safely,
            state=lambda: self.state,
            lines=lambda: self.config.statusbar.lines,
        )
        """The status bar (`statusbar.set`): side questions on a schedule whose answers go to
        every client (`calu.statusbar`); it outlives runs."""
        self.arc = ArcLink(
            conversation=lambda: self.session_id,
            settings=lambda: self.config.arc,
            leaks=self._arc_leaks,
            person=session_os_user,
            default_nick=lambda: self.project or self.workspace.name,
            names=self._arc_names,
        )
        """The session's side of ARC, the agent relay chat (`calu.arc.link`): what its agent
        posts to chat channels and what they send it. Whoever has the database sets its
        `store` (`calu.run`); without one the link does nothing. It outlives runs."""
        self._arc_sent: dict[str, Delivery] = {}
        """The ARC notes handed to the runner and not yet reported back as received, by
        their text (`_take_arc_note`, `_arc_wake`, `_arc_arrived`)."""
        self.gate = StepGate(
            workspace,
            self.desk,
            policy=lambda: self.policy,
            rules=lambda: self.rules,
            config=lambda: self.config,
            checker_types=lambda: self.settings.checkers,
            checkers=lambda: self.checkers,
            check_context=lambda: self.context.check_context(),
            checking_scope=lambda: self._checking_scope(),
            narrate=lambda outputs: self._narrate_safely(outputs),
            emit_edit_diff=lambda step: self._emit_edit_diff(step),
            own_agent=lambda step: self._own_agent(step),
            clock_alarm=self._clock_alarm,
            keep_changeset=self._keep_changeset,
            honesty=self._gate_honesty,
            honesty_review=self._gate_review,
            reviews_task=self._reviews_task,
            review_task=self._review_task,
            checker_root=self._step_root,
        )
        """Decides about each tool call (`calu.gate`); it reads the policy, the rules, the
        configuration and the checkers of this session as they are at the moment of a step."""
        self.write_sets = WriteSets(
            workspace,
            store,
            lambda: self._run_state,
            snapshot_root=lambda: self.snapshot_root,
            changes=self._changes_config,
            emit=self._emit_safely,
            store_call=self.recorder.attempt,
            add_checker_run=self.recorder.add_checker_run,
            ask=lambda step: self._ask(step),
            run_checkers=self._review_checkers,
            check_context=lambda: self.context.check_context(),
            wrote=self._watch_written,
            checkouts=self.step_checkouts,
            nested=self.checkouts.nested,
            refresh=self._refresh_checkouts,
        )
        """Measures what each command wrote, has it reviewed and undoes a refused change
        (`calu.write_sets`, agent/records/PLAN.md D31)."""
        self.state: State = "stopped"
        self._git_head_value: str | None = None
        self._git_head_time = float("-inf")
        self._pending = 0  # background tasks (narration, turn storage, folding)
        self._folding = False  # a fold of `_fold_if_due` runs (D272)
        self._quiet = anyio.Event()
        self._quiet.set()
        self._queue_ids = itertools.count(1)
        self._login_hint_sent = False
        self.traces: TraceWriter | None = None
        """The writer of this run's trace file while `traces.enabled` is on (`calu.traces`,
        agent/records/PLAN.md D232); None otherwise."""
        self._secret_env = set(secret_env)
        self._trace_as: tuple[object, ...] | None = None
        """`_trace_settings` as they were when the running trace was started (or when it
        was found that none is to be written); None before the first start."""
        self._trace_stale = False
        """True while the `traces` settings differ from `_trace_as` and the switch to a new
        file waits for the session's next block (`_follow_traces`)."""
        self._trace_closed = anyio.Event()
        """Set while no trace of a run waits to be written to its end; `stop` waits for it."""
        self._trace_closed.set()
        self._trace_secrets = Secrets()
        """The values a trace never holds: collected from the environment when a trace
        starts, plus what `add_trace_secret` named."""
        self._commit_hold: str | None = None
        """Claude's id of the commit call for which the trace writer is held
        (`_finalize_for_commit`); the call's tool result releases it."""
        self._permission_mode: str | None = None
        """Claude Code's permission mode as the runner last reported it (`permission_mode`)."""
        self._mode_request: tuple[str, str] | None = None
        """(mode, client) of a `permission_mode.set` under way, so that Claude Code's report
        of that mode names the client that asked for it."""
        self._mode_reports = 0
        """How many mode reports of the runner arrived; `set_permission_mode` compares it."""
        self._guard_traces()

    @property
    def session_id(self) -> str | None:
        """Claude Code's own session id, once known.

        Returns:
            The id, or None before the runner of the current run has reported it.
        """
        return self._run_state.session_id

    @session_id.setter
    def session_id(self, value: str | None) -> None:
        """Set Claude Code's own session id in the state of the current run.

        Args:
            value: The id, or None if it is not known.
        """
        self._run_state.session_id = value

    # ------------------------------------------------------------------ settings

    def _instructions(self, name: str) -> str:
        """Return the instructions of a checker type, with the built-in default as fallback.

        Args:
            name: Checker type name ("command", "edit", "subagent-result", "narrator").

        Returns:
            The instructions from the database, or the ones shipped with calu if the database
            has no enabled checker type of that name. "" if the shipped file cannot be read
            (the error is logged).
        """
        stored = self.settings.instructions(name)
        if stored:
            return stored
        try:
            return default_instructions(name)
        except OSError:
            log.exception("reading the built-in %s instructions failed", name)
            return ""

    def _prompt(self, route: str, name: str) -> str:
        """Return a checker's full prompt: calu's system part, the user's part, the rules (D181).

        Args:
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
            self._instructions(name),
            self.config.honesty.rules,
            honesty_state=self.config.honesty.mode != "off",
            name=name,
        )
        if route in RULED_ROUTES and name != "honesty" and self._rules_part:
            prompt += "\n" + self._rules_part
        return prompt

    def _result_checker(self) -> ResultChecker:
        """Build the subagent result checker from the configuration as it is now.

        The start and every reload build the checker here, so that its model, instructions,
        limits and effort always come from the same configuration (agent/records/PLAN.md D135).

        Returns:
            The checker.
        """
        cfg = self.config.subagent_checker
        return ResultChecker(
            instructions=self._prompt("subagent", "subagent-result"),
            model=resolve_model(self._models.get("subagent") or cfg.model),
            usage_limits=UsageLimits(
                request_limit=cfg.request_limit, output_tokens_limit=cfg.output_tokens_limit
            ),
            max_tokens=cfg.max_tokens,
            effort=cfg.effort,
        )

    def _checker(self, name: str, cfg: CheckerConfig) -> Checker:
        """Create one step checker from its database definition and configuration.

        Args:
            name: The name of any checker type of a route ("command", "edit", "honesty", a
                further checker of the database such as "security").
            cfg: Model and limits from the configuration.

        Returns:
            The checker.
        """
        definition = self.settings.checkers.get(name)
        route = definition.route if definition is not None else name
        return Checker(
            name=name,
            instructions=self._prompt(route, name),
            model=resolve_model(self._models.get(name) or cfg.model),
            workspace=self.workspace,
            rules=self.rules,
            times=self.step_times,
            effort=cfg.effort,
            usage_limits=UsageLimits(
                request_limit=cfg.request_limit, output_tokens_limit=cfg.output_tokens_limit
            ),
            max_tokens=cfg.max_tokens,
        )

    @asynccontextmanager
    async def _checking_scope(self) -> AsyncGenerator[None]:
        """Count one checker or narrator call as in flight while the block runs.

        The one place that raises and lowers the "checking" count, so that every raise has
        exactly one lowering, also when the block is cancelled or raises.

        Side effects: updates the session state on entry and on exit (`_refresh_state`).

        Yields:
            Nothing; the count is raised while the block runs.
        """
        self._run_state.checking += 1
        try:
            await self._refresh_state()
            yield
        finally:
            self._run_state.checking -= 1
            with anyio.CancelScope(shield=True):
                await self._refresh_state()

    def _build_route_checkers(self) -> dict[Route, list[Checker]]:
        """Create the checkers of the command, edit and changeset routes.

        Side effects: sets `_rules_part` to the temporary rules' part of their prompts at this
        moment (`_temporary_part`), which `_prompt` appends.

        Returns:
            Route -> its checkers (`_route_checkers`). In both settings of
            `honesty.judging` the edit route has its honesty checker, so an edit of the edit
            tools is judged before it is written and can be refused (requirement 80). With
            "units" only files changed otherwise (shell commands, the user's saves) are
            judged from the queue (`_note_change`).
        """
        self._rules_part = self._temporary_part()
        edit = self._route_checkers(Route.EDIT, self.config.edit_checker)
        return {
            Route.COMMAND: self._route_checkers(Route.COMMAND, self.config.command_checker),
            Route.EDIT: edit,
            Route.CHANGESET: self._route_checkers(Route.CHANGESET, self.config.changeset_checker),
        }

    def _temporary_part(self) -> str:
        """Render the temporary rules that apply to this session now, for the checkers' prompts.

        Returns:
            `calu.temp_rules.prompt_part` of the loaded rules of its scope (`applies_to`, with
            the conversation this session runs); "" when none applies.
        """
        mine = [rule for rule in self.settings.temporary_rules if applies_to(rule, self.session_id)]
        return prompt_part(mine, datetime.now(UTC))

    def _follow_temporary_rules(self) -> None:
        """Rebuild the route checkers when the temporary rules' part of their prompts changed.

        The settings are loaded again when a rule is added or removed; a rule that expires, or
        the conversation that becomes known after the start, changes the part without a load.
        So this compares before every check. Side effects: as `_build_route_checkers`, when the
        part differs from the one the checkers have.
        """
        if self._temporary_part() != self._rules_part:
            self.checkers = self._build_route_checkers()

    def _route_checkers(self, route: Route, cfg: CheckerConfig) -> list[Checker]:
        """Create every enabled checker of one step route (`calu.gate.route_checkers`).

        Args:
            route: The step route.
            cfg: Model and limits for the route's own checker, from the configuration (D51).

        Returns:
            One checker per enabled definition, the route's own first; never empty.
        """
        return route_checkers(route, cfg, self.settings.checkers, self._checker)

    def _narrator(self) -> Narrator | None:
        """Create the narrator if narration is on.

        Returns:
            The narrator with the stored narrator instructions, or None if
            `context.narrate` is off.
        """
        if not self.config.context.narrate:
            return None
        return Narrator(
            instructions=self._instructions("narrator"),
            model=resolve_model(self._models.get("narrator") or self.config.context.narrator_model),
        )

    # ------------------------------------------------------------------ code honesty

    def _reviews_of(self, root: Path) -> CheckoutReviews:
        """Return what the session keeps about the honesty reviews of one checkout.

        Side effects: creates the record at the first call for a checkout.

        Args:
            root: The checkout's root.

        Returns:
            The record, which the caller changes in place.
        """
        return self._reviews.setdefault(root, CheckoutReviews())

    def _debug_place(self, path: Path) -> str:
        """Name a file or checkout for the debug log.

        Args:
            path: An absolute path.

        Returns:
            The path relative to the session's directory, "the project" for the directory
            itself, and the absolute path for a place outside it.
        """
        try:
            relative = path.relative_to(self.workspace).as_posix()
        except ValueError:
            return str(path)
        return relative if relative != "." else "the project"

    def _open_debug_log(self) -> debuglog.DebugLog:
        """Open the debug log of a run from the `debug_log` settings of now.

        Side effects: unless `debug_log.level` is "OFF", opens the file for appending, and
        creates it and its directory if needed (`debuglog.open_log`). Writes a first line at
        level INFO that names the session's directory, the model and the honesty settings.
        A file that cannot be opened is logged as a warning in calu's own log, and the run
        goes on without a debug log.

        Returns:
            The run's debug log; `debuglog.OFF` when the file could not be opened.
        """
        cfg = self.config.debug_log
        try:
            opened = debuglog.open_log(cfg.level, cfg.path, self.workspace.name)
        except (OSError, ValueError) as exc:
            log.warning("the debug log could not be opened (%s); this run has none", exc)
            return debuglog.OFF
        honesty = self.config.honesty
        opened.info(
            f"session: run starts in {self.workspace}: debug_log.level {cfg.level}, "
            f"model {self.config.claude.model or 'default'}, honesty.mode {honesty.mode}, "
            f"honesty.judging {honesty.judging}, honesty.settle_s {honesty.settle_s}"
        )
        return opened

    def _changes_of(self, root: Path) -> ChangeQueue[Path]:
        """Return the queue of background reviews of one checkout's changed files.

        Side effects: creates the queue at the first call for a checkout. Its review is
        `_review_changes`.

        Args:
            root: The checkout's root.

        Returns:
            The queue.
        """
        queue = self._changes.get(root)
        if queue is None:
            queue = ChangeQueue[Path](self._review_changes, self.config.honesty.settle_s)
            self._changes[root] = queue
        return queue

    def _review_pending(self, roots: Iterable[Path]) -> bool:
        """Say whether a review may still change the marks of some checkouts.

        Args:
            roots: The roots of the checkouts, a step's for example.

        Returns:
            True if an honesty review runs for one of them, or a review that an agent asked
            for has not ended. With `honesty.judging` "units", a background review of changed
            files that is due or running counts too. A review of any other checkout does not
            count.
        """
        units = self._judges_units()
        for root in roots:
            reviews = self._reviews.get(root)
            if reviews is not None and (reviews.running or reviews.asked):
                return True
            queue = self._changes.get(root)
            if units and queue is not None and queue.busy:
                return True
        return False

    @property
    def _review_running(self) -> bool:
        """Whether an honesty review of any checkout runs now, for the clients' display.

        Returns:
            True while the reviewer of at least one checkout's review works.
        """
        return any(reviews.running for reviews in self._reviews.values())

    @property
    def _review_files(self) -> tuple[str, ...]:
        """The files that the running honesty reviews read, over all checkouts.

        Returns:
            Their names, relative to the session directory or absolute; empty while no
            review runs.
        """
        return tuple(path for reviews in self._reviews.values() for path in reviews.files)

    def _step_root(self, step: Step) -> Path | None:
        """Name the directory at which the checkers' read tools are rooted for a step.

        Reads the file system through the registry (`Checkouts.of`). Never raises.

        Args:
            step: The tool call, or a change that was written already and is shown as a
                call (`_check_written`).

        Returns:
            For an edit tool, the root of the checkout of the edited file. For every other
            call, the root of the checkout of its working directory. None, which stands for
            the session directory, for the main checkout, for a file or directory outside
            every checkout, and after a failure.
        """
        try:
            raw = step.tool_input.get("file_path") or step.tool_input.get("notebook_path")
            base = Path(step.cwd or self.workspace)
            if step.tool_name in EDIT_TOOLS and isinstance(raw, str) and raw:
                checkout = self.checkouts.of(base / raw)
            else:
                checkout = self.checkouts.of(base)
        except Exception:
            log.exception("finding the checkout of a step failed")
            return None
        return None if checkout is None or checkout.main else checkout.root

    def _state_of(self, checkout: Checkout) -> HonestyState:
        """Return the honesty state of a checkout, creating it on first use (D251).

        Creating the state puts the checkout into the session's honesty scope. So call this
        only for a checkout the session touched (`_used_checkouts` has the rule); use
        `_known_state` for a lookup. A new state has no baseline yet. The next
        `_refresh_trust` looks it up from the checkout's own HEAD.

        For a worker thread or the event loop: `_states_guard` is held for the lookup and
        the insert, so two callers get the same state.

        Args:
            checkout: A checkout of the registry.

        Returns:
            The state, which asks git in the checkout's root and names files relative to the
            session directory.
        """
        with self._states_guard:
            state = self._states.get(checkout.root)
            if state is None:
                state = HonestyState(
                    self.workspace,
                    self.config.honesty.max_open_marks,
                    self.config.honesty.sufficient_trust,
                    root=checkout.root,
                    shared=self.honesty.shared,
                )
                state.excluded = self._excluded_of(checkout)
                self._states[checkout.root] = state
            return state

    def _listed(self, checkout: Checkout) -> bool:
        """Say whether the registry still lists a checkout.

        Args:
            checkout: A checkout, possibly from an earlier read of the registry.

        Returns:
            True if a checkout of the registry has the same root. Always True for the main
            checkout.
        """
        return any(known.root == checkout.root for known in self.checkouts.all())

    def _listed_state(self, checkout: Checkout) -> HonestyState | None:
        """Return a checkout's honesty state, creating it, only while the registry lists it.

        For the honesty review, which may hold a checkout that git removed meanwhile. The
        check and the creation hold `_states_guard`. `_exclude_from_states` holds it too.
        `_refresh_checkouts`, before every step, runs it whenever a state is kept for a
        checkout the registry no longer lists. So a state of a removed checkout is dropped
        at the next step at the latest. For a worker thread or the event loop.

        Args:
            checkout: The checkout the review judges.

        Returns:
            Its state, as `_state_of`; None if the registry no longer lists it.
        """
        with self._states_guard:
            return self._state_of(checkout) if self._listed(checkout) else None

    def _trusted_place(self, path: str) -> Path:
        """Find the file a person names for a certification (`/trust-file PATH`).

        For a worker thread: asks the file system. A person may copy the path from a
        message of calu, which names a file relative to the session directory or by its
        absolute path. A person who works in a worktree may write the path relative to it.

        Args:
            path: The path as the person wrote it.

        Returns:
            The absolute path. A relative path is read from the session directory if a
            file is there. Otherwise, if exactly one worktree of the registry holds a file
            at that path below its root, it is that file. In every other case it is the
            path below the session directory, as before.
        """
        first = self.workspace / path
        if Path(path).is_absolute() or first.is_file():
            return first
        held = [
            checkout.root / path
            for checkout in self.checkouts.others
            if (checkout.root / path).is_file()
        ]
        return held[0] if len(held) == 1 else first

    def _state_for_path(self, path: str | Path) -> HonestyState:
        """Return the honesty state that judges a file, creating it if there is none (D251).

        Side effect: for a file of a worktree that has no state yet, the state is created
        (`_state_of`). That brings the worktree into the session's honesty scope
        (`_used_checkouts`): from then on it is reviewed, marked and counted.
        `_known_state` is the lookup without this effect.

        Args:
            path: Absolute, or relative to the session directory.

        Returns:
            The state of the checkout the file lies in; the main checkout's for a file
            outside every checkout (as before: named by its absolute path there).
        """
        checkout = self.checkouts.of(path)
        return self.honesty if checkout is None else self._state_of(checkout)

    def _known_state(self, path: str | Path) -> HonestyState | None:
        """Return the honesty state that judges a file, if its checkout is in the scope.

        Unlike `_state_for_path`, this creates no state.

        Args:
            path: Absolute, or relative to the session directory.

        Returns:
            The state of the checkout the file lies in; the main checkout's for a file
            outside every checkout. None for a file of a worktree outside the session's
            honesty scope (`_used_checkouts`).
        """
        checkout = self.checkouts.of(path)
        return self.honesty if checkout is None else self._states.get(checkout.root)

    def _used_checkouts(self) -> list[Checkout]:
        """List the checkouts of the session's honesty scope.

        The scope holds the main checkout, and every worktree the session touched
        (`agent/records/notes/honesty-worktree-misattribution.md`, F2):

        - A step worked there. The worktree holds the step's working directory, a `cd`
          target, a path the command runs (`calu.checkouts.run_paths`), or an edited file
          (`_enter_scope`).
        - The session wrote into it: the shell parser says a command writes a path there
          (`_enter_scope`, `_ignored_at_gate`), or a measured write set names a file there
          (`_watch_all`, `_written_roots`).
        - A checker of one of the session's steps marked a file there (`_record_result`).
        - A person named a file there: a mark by hand, `/trust-file`, a save in an editor.

        `/trust <worktree> <rev>` certifies a commit and brings no worktree into the scope.
        Creating a worktree brings none into the scope either. This holds for
        `EnterWorktree`, a subagent with its own worktree and `git worktree add`. The worktree
        enters at the first step that works there.
        Other worktrees of the repository are not reviewed, not marked and not counted. A
        worktree stays in the scope until git no longer lists it or the session object ends.

        Returns:
            The registry's checkouts that have a state (`_states`), the main checkout first.
        """
        return [checkout for checkout in self.checkouts.all() if checkout.root in self._states]

    def _use_checkouts(self, checkouts: Iterable[Checkout]) -> None:
        """Put checkouts into the session's honesty scope.

        For a worker thread or the event loop. Side effects: creates the state of each
        checkout that has none (`_state_of`).

        Args:
            checkouts: The checkouts a step belongs to or wrote into.
        """
        for checkout in checkouts:
            self._state_of(checkout)

    def _scope_states(self, checkouts: Sequence[Checkout] | None) -> list[HonestyState]:
        """Return the honesty states of some checkouts, or of the whole honesty scope.

        Side effects: a given checkout without a state gets one (`_state_of`), which puts it
        into the session's honesty scope.

        Args:
            checkouts: The checkouts (a step's); None for the checkouts of the session's
                honesty scope (`_used_checkouts`).

        Returns:
            The states, each once, in the order of `checkouts` (the main checkout's first for
            None).
        """
        chosen = [
            self._state_of(checkout)
            for checkout in (self._used_checkouts() if checkouts is None else checkouts)
        ]
        unique: list[HonestyState] = []
        for state in chosen:
            if state not in unique:
                unique.append(state)
        return unique

    def _excluded_of(self, checkout: Checkout) -> tuple[str, ...]:
        """Name what a checkout's honesty state does not judge.

        Args:
            checkout: A checkout of the registry.

        Returns:
            The checkout's copy of the trace directory while tracing is on. For the main
            checkout also the directory of the user's own diffs (`human_diffs`) while it is
            set, and the worktrees nested in it. Those are checkouts of their own; their
            directory entry would otherwise be an unreviewable file of the main checkout.
            For the main checkout, while that file is intact (`_decoy_intact`), also the
            project's decoy file (`calu.decoys.PROJECT_DECOY`): calu writes it itself, and its
            watch guards it. From an alarm until calu has written it again, it is judged like
            any file, and so is whatever stands at its place. Each relative to the session
            directory, or absolute outside it.
        """
        excluded: list[str] = []
        if self._trace_dir is not None:
            excluded.append(self.checkouts.label(checkout.root / self._trace_dir))
        if self._human_diffs_dir is not None and checkout.main:
            excluded.append(self._human_diffs_dir)
        if checkout.main:
            excluded += self.checkouts.nested()
            if self._decoy_intact:
                excluded.append(PROJECT_DECOY)
        return tuple(excluded)

    def _exclude_from_states(self) -> None:
        """Bring every honesty state's `excluded` up to date.

        Called when the trace settings change and after the registry changed.
        Side effects: drops the state of a worktree that the registry no longer lists (git
        removed it, so its files and marks are gone with it), and the HEADs remembered for
        it. Its record of reviews and its queue of background reviews go too, unless a
        review of it still runs or is due.
        """
        known = {checkout.root: checkout for checkout in self.checkouts.all()}
        with self._states_guard:
            for root in [root for root in self._states if root not in known]:
                del self._states[root]
                self._honesty_heads.pop(root, None)
                self._heads_settled.pop(root, None)
                reviews = self._reviews.get(root)
                if reviews is not None and reviews.run is None and not reviews.asked:
                    del self._reviews[root]
                queue = self._changes.get(root)
                if queue is not None and not queue.busy:
                    del self._changes[root]
            states = list(self._states.items())
        for root, state in states:
            state.excluded = self._excluded_of(known[root])

    async def honesty_graph(self) -> HonestyGraphResult:
        """Build the honesty graph for a client that shows it (`honesty.graph`).

        The graph holds the units that are not clean and what uses what
        (`calu.honesty_graph`). It is computed only when asked, so a client that does not
        show the graph costs nothing.

        The clean units around the dishonest and the changed units are added for the view
        (`add_neighbours`): what each of them uses, read from its syntax, and what uses it,
        found with the word search and with the main checkout's language server for Python,
        the only language the graph names units in (`honesty.dependents_navigator`, or the
        usual server with `honesty.dependents_navigator_auto`). No model is asked. If that
        step fails, the graph is sent without them and the error is logged.

        Three things are kept on the session between requests:

        - the word search's result per file (`SearchMemo`);
        - what was parsed of each file: the unit around each line, and the definitions and
          imports the used units are read from (`NeighbourMemo`);
        - the language server, if one is configured. It is started at the first request and
          reused; a changed command starts a new one.

        The first two are reused while the file's modification time and size stay the same,
        so a file changed without a new time or size is not read again. The snapshot and the
        graph of the units that are not clean are built for each request at once; only the
        step that adds the clean units around them runs for one request at a time, and
        another waits for it.

        Side effects: reads git and the project's files in worker threads; may start the
        language server; adds to the kept search results and parsed files.

        Returns:
            The graph; empty with `honesty.mode` "off".
        """
        mode = self.config.honesty.mode
        if mode == "off":
            return HonestyGraphResult(mode=mode)
        snapshot = await self.honesty_snapshot()
        reviewing = self._review_files

        def before(path: str) -> str | None:
            """Return the text a file had when it was last clean.

            Args:
                path: The file, relative to the workspace.

            Returns:
                The content last verified in this session, else the baseline's; None if
                neither is known.
            """
            state = self._known_state(self.workspace / path) or self.honesty
            return state.earlier_text(path)

        graph = await anyio.to_thread.run_sync(
            build_graph, self.workspace, snapshot, before, reviewing
        )
        # calu's own parser finds the graph's units, in Python files only, so the server
        # asked here is the one for Python: the name stands for any Python file.
        navigator = self._navigator_for("graph.py", keep=True)
        # One request at a time: a second client then finds the search results of the first.
        async with self._graph_lock:
            self._graph_memo.begin()
            await anyio.to_thread.run_sync(self._graph_files.begin)
            # One index, of the main checkout, for the whole graph: a unit of a worktree
            # gets no users from its own checkout here. The view blocks nothing.
            search = SearchIndex(
                self.workspace, memo=self._graph_memo, nested=self.checkouts.nested()
            )
            index = CombinedIndex(search, navigator)
            try:
                graph = await add_neighbours(graph, self.workspace, index, memo=self._graph_files)
            except Exception:
                log.exception("finding the units around the honesty graph's units failed")
        return HonestyGraphResult(
            nodes=[HonestyGraphNode(**asdict(node)) for node in graph.nodes],
            edges=[HonestyGraphEdge(**asdict(edge)) for edge in graph.edges],
            by_file=graph.by_file,
            everything=graph.everything,
            partial=graph.partial,
            mode=mode,
            review_running=self._review_running,
        )

    async def mark_by_hand(
        self, path: str, symbol: str, reason: str, client: str = "unknown"
    ) -> None:
        """Record a unit or a file as dishonest for a person (`honesty.mark`).

        Side effects: opens a mark in the honesty state of the file's checkout, withdraws the
        stored trust of the file's content as for a checker's mark, logs who did it and
        sends `honesty.update`.

        Args:
            path: The file, absolute or relative to the workspace.
            symbol: The dotted name of the unit; "" for the whole file.
            reason: What is wrong, in one sentence.
            client: Who asked, for the mark and the log.

        Raises:
            SessionError: If `honesty.mode` is "off", or the mark was not recorded (the file
                does not exist in the project, or the path is not allowed for a mark).
        """
        if self.config.honesty.mode == "off":
            raise SessionError("honesty.mode is off")
        by = f"{client or 'unknown'} (by hand)"
        target = Path(path) if Path(path).is_absolute() else self.workspace / path
        async with self._honesty_lock:
            state = await anyio.to_thread.run_sync(self._state_for_path, target)
            key = state.key(target)
            changes = await anyio.to_thread.run_sync(
                state.record, [CodeMark(path=key, symbol=symbol, reason=reason)], [], by
            )
            for sha256 in changes.withdrawn:
                await self.recorder.attempt(
                    "withdrawing the stored trust of a file content",
                    self.store.distrust_file(sha256, CERTIFIER),
                )
        if not changes.opened:
            why = "; ".join(changes.ignored) or "the mark was not recorded"
            raise SessionError(f"no mark was opened: {why}")
        await self._emit_safely(
            Log(level="info", message=f"honesty: {by} marked {key}:{symbol} as dishonest")
        )
        await self.announce_honesty()

    async def dismiss_recheck(self, recheck_ids: Sequence[int], client: str = "unknown") -> None:
        """Drop entries of the code to judge again for a person (`honesty.dismiss`).

        Side effects: removes the entries from the honesty state of every checkout, logs who
        did it and how many were dropped, and sends `honesty.update`. An id that names no
        entry is ignored.

        Args:
            recheck_ids: The ids of the entries.
            client: Who asked, for the log.
        """
        wanted = set(recheck_ids)
        dropped = 0
        async with self._honesty_lock:
            for state in list(self._states.values()):
                kept = [unit for unit in state.recheck if unit.id not in wanted]
                dropped += len(state.recheck) - len(kept)
                state.recheck = kept
        await self._emit_safely(
            Log(
                level="info",
                message=(
                    f"honesty: {client or 'unknown'} (by hand) dropped {dropped} unit(s) from "
                    "the code to judge again"
                ),
            )
        )
        await self.announce_honesty()

    async def clear_mark(self, mark_id: int, client: str = "unknown") -> HonestyMark:
        """Close one open mark by hand: a person's override of a checker (`honesty.clear`).

        Clearing the last open mark of a file is a person's decision about that content, and
        it is stored as one: the SHA-256 of the file's present content is recorded as trusted
        with the source "user", the record `honesty.trust` with a path makes
        (`SessionStore.trust_file`). So the review of a later session does not mark the same
        content again. While other marks are open on the file, nothing is recorded.

        Side effects: closes the mark in the honesty state, records the file's content as
        described (a failure is logged and reported as a warning; the mark stays closed for
        this session), logs who did it and sends `honesty.update`. Whether a review is
        required does not change.

        Args:
            mark_id: The mark's id, as `honesty.update` reported it.
            client: Who asked, for the log and the record.

        Returns:
            The closed mark.

        Raises:
            SessionError: If no open mark has that id.
        """
        by = client or "unknown"
        closed: HonestyMark | None = None
        owner = self.honesty
        async with self._honesty_lock:
            for state in list(self._states.values()):
                closed = await anyio.to_thread.run_sync(state.clear, mark_id, f"{by} (by hand)")
                if closed is not None:
                    owner = state
                    break
        if closed is None:
            raise SessionError(f"no open honesty mark {mark_id}")
        stored = ""
        if not any(mark.path == closed.path for mark in owner.open_marks):
            try:
                sha256 = await anyio.to_thread.run_sync(owner.content_sha256, closed.path)
                if sha256 is not None:
                    note = f"mark cleared by hand: {closed.label()}"[:500]
                    await self.store.trust_file(sha256, closed.path, "user", by, note)
                    self._trust_stale = True
                    stored = f"; the content of {closed.path} ({sha256[:12]}) is certified"
            except Exception as exc:
                log.exception("recording a mark cleared by hand failed")
                await self._emit_safely(
                    Log(
                        level="warning",
                        message=(
                            f"honesty: the clearing of {closed.label()} could not be stored "
                            f"({type(exc).__name__}: {exc}); it holds for this session only"
                        ),
                    )
                )
        await self._emit_safely(
            Log(level="info", message=f"honesty: {by} cleared {closed.label()} by hand{stored}")
        )
        await self.announce_honesty()
        return closed

    async def trust(
        self,
        rev: str = "HEAD",
        path: str | None = None,
        note: str = "",
        client: str = "unknown",
        checkout: str | None = None,
    ) -> HonestyTrustResult:
        """Certify a commit or one file's present content for a person (`honesty.trust`).

        Without `path`, `rev` is resolved with git to the commit it names now, in the main
        checkout or, with `checkout`, in that worktree (the registry is read again first), and
        that commit is recorded as trusted with the source "user". With `path`, the SHA-256
        of the file's present content is recorded with the source "user", and the file is
        watched from now on. In the file's honesty state that content becomes the verified
        one and, where the file has a settled content, the settled one
        (`HonestyState.certified_by_person`). Works in every `honesty.mode`.

        Both forms work for every checkout of the session, inside the session directory or
        outside it (requirement 109): `/trust <worktree> HEAD` certifies that worktree's
        HEAD, and `/trust-file PATH` accepts a file of a worktree under each of its names
        (`_trusted_place`). With `path`, the file's worktree enters the honesty scope if it
        was outside it (`_state_for_path`, `_used_checkouts`). From then on that worktree is
        reviewed, marked and counted.

        A certified commit that is the HEAD of a checkout of the honesty scope also covers
        the moves of HEAD that led there. The settled contents those moves gave files are
        dropped (`_release_moves`).

        Side effects: writes to the database through `SessionStore.certify_commit` or
        `SessionStore.trust_file`, looks up the baseline again, logs who certified what and
        sends `honesty.update`. With `path` it also changes the file's honesty state as
        said above, and reads the worktrees again. Without `path` it may drop settled
        contents as said above.

        Args:
            rev: A commit id or its prefix, a branch, a tag or "HEAD". Ignored with `path`.
            path: A file: absolute, relative to the workspace, or relative to the one
                worktree that holds it (`_trusted_place`); None certifies a commit.
            note: An optional note, stored with the record.
            client: The client's name, stored as who certified.
            checkout: Where `rev` is resolved: a worktree's name or label, or "." (or None)
                for the main checkout (`Checkouts.named`). Ignored with `path`.

        Returns:
            With `path`, the SHA-256 of the file's content and its key. Without it, the
            commit id and the label of the checkout `rev` was resolved in. In both forms,
            whether the database recorded it now.

        Raises:
            SessionError: If `rev` names no commit, `checkout` names no known checkout, the
                file cannot be read, or the database refused the record.
        """
        by = client or "unknown"
        try:
            if path:
                await self._refresh_checkouts()
                place = await anyio.to_thread.run_sync(self._trusted_place, path)
                state = await anyio.to_thread.run_sync(self._state_for_path, place)
                key = await anyio.to_thread.run_sync(state.watch, place)
                sha256 = await anyio.to_thread.run_sync(state.content_sha256, key)
                if sha256 is None:
                    raise SessionError(f"{path} is not a file calu can read")
                recorded = await self.store.trust_file(sha256, key, "user", by, note)
                # The person vouches for this file of this checkout: its settled content
                # moves with it (`HonestyState.certified_by_person`).
                async with self._honesty_lock:
                    await anyio.to_thread.run_sync(state.certified_by_person, key, sha256)
                result = HonestyTrustResult(content_sha256=sha256, path=key, recorded=recorded)
                what = f"the content of {key} ({sha256[:12]})"
            else:
                where = self.checkouts.main
                if checkout and checkout.strip() not in ("", "."):
                    await self._refresh_checkouts()
                    found = self.checkouts.named(checkout)
                    if found is None:
                        known = ", ".join(
                            worktree_name(other.label) for other in self.checkouts.others
                        )
                        raise SessionError(
                            f"no worktree is named {inline(checkout, 200)}; "
                            + (f"the worktrees are: {known}" if known else "there is none")
                        )
                    where = found
                commit = await anyio.to_thread.run_sync(resolve_commit, where.root, rev or "HEAD")
                recorded = await self.store.certify_commit(
                    commit.commit_id, commit.tree_id, "user", by, note
                )
                await self._release_moves(commit.commit_id)
                result = HonestyTrustResult(
                    commit_id=commit.commit_id, recorded=recorded, checkout=where.label
                )
                what = f"commit {commit.short} ({checkout_name(where.label)})"
        except GitError as exc:
            raise SessionError(str(exc)) from exc
        except SessionError:
            raise
        except Exception as exc:
            log.exception("recording a certification failed")
            raise SessionError(
                f"the certification was not recorded ({type(exc).__name__}: {exc})"
            ) from exc
        self._trust_stale = True
        state = "certified" if recorded else "was already certified"
        await self._emit_safely(Log(level="info", message=f"honesty: {by}: {what} {state}"))
        await self.announce_honesty()
        return result

    async def user_edit(self, paths: Sequence[str], client: str = "unknown") -> FilesUserEditResult:
        """Take note that the user writes files through an editor (`files.user_edit`).

        The write is the user's own, not a step of Claude: no checker judges it. Side
        effects: the paths are left out of the write set of a command that runs now
        (`WriteSets.user_edited`); the files are watched for the code honesty state, where
        their new content is unreviewed like any change made outside calu; one `log` event
        names them. The honesty state is computed again at the next checked step. The save
        is not entered in the write log, so the look after a command that runs meanwhile can
        still name that command as the cause of the file's change.

        Args:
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
            self.write_sets.user_edited(paths)
            self._watch_written(paths)
            shown = ", ".join(inline(path, 200) for path in paths[:5])
            more = f" and {len(paths) - 5} more" if len(paths) > 5 else ""
            await self._emit_safely(
                Log(
                    level="info",
                    message=f"{client or 'unknown'}: the user wrote {shown}{more} in the editor",
                )
            )
        return FilesUserEditResult(excluded=list(self.write_sets.excluded))

    async def human_diff(
        self, path: str, before: str, after: str, client: str = "unknown"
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
        cfg = self.config.human_diffs
        if not path or path.startswith("/") or ".." in path.split("/") or "\x00" in path:
            raise SessionError(f"{path!r} is not a path relative to the workspace")
        try:
            saved_now = await anyio.to_thread.run_sync(self._saved_content, path, after)
        except Exception:
            log.exception("reading a file the user saved for the write log failed")
            saved_now = None
        if saved_now is not None:
            self._run_state.writes.user_saved(*saved_now)
        honesty = self.config.honesty
        checked = honesty.mode != "off" and honesty.check_human_edits
        if not cfg.enabled and not checked:
            return HumanDiffAddResult(enabled=False, reason="off")
        own = [cfg.directory, *([self._trace_dir] if self._trace_dir else [])]
        if any(path == mine or path.startswith(mine + "/") for mine in own):
            return HumanDiffAddResult(enabled=True, reason="calu's own output")
        if before == after:
            return HumanDiffAddResult(enabled=True, reason="unchanged")
        if "\x00" in before or "\x00" in after:
            return HumanDiffAddResult(enabled=True, reason="binary")
        if checked:
            if self._judges_units():
                # The save counts as the session's work, so its checkout enters the scope.
                saved = (
                    await anyio.to_thread.run_sync(self.checkouts.of, self.workspace / path)
                    or self.checkouts.main
                )
                await anyio.to_thread.run_sync(self._use_checkouts, [saved])
                await self._note_change([saved.root])
            else:
                self._spawn(self._check_written, path, before, after)
        if not cfg.enabled:
            return HumanDiffAddResult(
                enabled=True, reason="human_diffs.enabled is off; the save is checked for honesty"
            )
        file = self.workspace / path
        if not await anyio.to_thread.run_sync(human_diffs.is_tracked, file):
            return HumanDiffAddResult(enabled=True, reason="not tracked by git")
        saved = human_diffs.Saved(
            path=path,
            before=before,
            after=after,
            when=datetime.now(UTC),
            user=session_os_user(),
            session_id=self.store.session_id,
            client=client,
        )
        try:
            written = await anyio.to_thread.run_sync(
                human_diffs.record, self.workspace, cfg.directory, saved
            )
        except human_diffs.HumanDiffError as exc:
            log.warning("human diffs: %s", exc)
            return HumanDiffAddResult(enabled=True, reason=str(exc))
        if anyio.current_time() - self._human_diffs_cleaned > human_diffs.CLEANUP_INTERVAL_S:
            await self._clean_human_diffs()
        if written is None:
            return HumanDiffAddResult(enabled=True, reason="unchanged")
        return HumanDiffAddResult(
            enabled=True, recorded=True, file=written.relative_to(self.workspace).as_posix()
        )

    async def _clean_human_diffs(self) -> None:
        """Delete the `*.tmp.diff` files older than `human_diffs.keep_days`; never raises.

        Side effects: `calu.human_diffs.cleanup` in a worker thread; one `log` event with
        the count when files were deleted; sets `_human_diffs_cleaned`.
        """
        self._human_diffs_cleaned = anyio.current_time()
        cfg = self.config.human_diffs
        try:
            removed = await anyio.to_thread.run_sync(
                human_diffs.cleanup, self.workspace, cfg.directory, cfg.keep_days
            )
        except Exception:
            log.exception("the cleanup of the human diffs failed")
            return
        if removed:
            await self._emit_safely(
                Log(
                    level="info",
                    message=f"human diffs: deleted {len(removed)} file(s) older than "
                    f"{cfg.keep_days} days below {cfg.directory}",
                )
            )

    async def _check_written(
        self,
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
        honest = self.config.honesty.mode != "off"
        by_claude = by is not None
        if not honest and not by_claude:
            return
        writes = self._run_state.writes
        async with self._human_checks:
            try:
                if content is not None:
                    if writes.was_checked(*content):
                        # Another command's check judged this change while this one waited.
                        return
                    writes.note_checked(*content)
                checkers = [
                    c
                    for c in self.checkers.get(Route.EDIT, [])
                    if (honest and c.judges_honesty and not (by_claude and self._judges_units()))
                    or (by_claude and not c.judges_honesty and not only_honesty)
                ]
                if not checkers:
                    if content is not None:
                        writes.forget_checked(*content)
                    if not by_claude:
                        await self._emit_safely(Log(level="warning", message=HUMAN_EDIT_NO_CHECKER))
                    return
                target = self.workspace / path
                if not honest:
                    plain = Step(
                        tool_name="Write",
                        tool_input={"file_path": str(target), "content": after},
                        prior_text=before,
                        cwd=str(self.workspace),
                        notes=[by.note_off if by is not None else ""],
                    )
                    context = self.context.check_context()
                    root = await anyio.to_thread.run_sync(self._step_root, plain)
                    answers: list[tuple[Checker, CheckOutcome]] = []
                    for checker in checkers:
                        with anyio.fail_after(CHECKER_DEADLINE_S):
                            answers.append((checker, await checker.run(plain, context, root=root)))
                    if by is not None:
                        await self._remark_on_command_edit(path, answers, plain, by, to)
                    return
                state = await anyio.to_thread.run_sync(self._state_for_path, target)
                snapshot = await anyio.to_thread.run_sync(state.snapshot)
                step = Step(
                    tool_name="Write",
                    tool_input={"file_path": str(target), "content": after},
                    prior_text=before,
                    cwd=str(self.workspace),
                    notes=[
                        by.note if by is not None else HUMAN_EDIT_NOTE,
                        snapshot.note((state.key(target),)),
                    ],
                )
                context = self.context.check_context()
                # The checkers read the files of the changed file's checkout.
                tools_root = None if state.root == self.workspace else state.root
                every: list[tuple[Checker, CheckOutcome]] = []
                for checker in checkers:
                    with anyio.fail_after(CHECKER_DEADLINE_S):
                        every.append((checker, await checker.run(step, context, root=tools_root)))
                # Only the honesty checker judges honesty (D224): the marks and the
                # verification follow its answers alone.
                runs = [(checker, run) for checker, run in every if checker.judges_honesty]
                if not runs:
                    if by is not None:
                        await self._remark_on_command_edit(path, every, step, by, to)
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
                if not self.config.honesty.dependents:
                    contracts = []
                kept = {
                    mark.symbol
                    for _checker, run in runs
                    for mark in run.decision.contract_unchanged
                }
                contracts = [c for c in contracts if not (c.qualname in kept and c.after)]
                contracts += self._named_contracts(str(target), runs)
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
                    await self._emit_safely(
                        Log(
                            level="warning" if found else "info",
                            message=(HUMAN_EDIT_FOUND if found else HUMAN_EDIT_HONEST).format(
                                path=path, found=found
                            ),
                        )
                    )
                await self._record_checked(pending)
                if by is not None:
                    # After the marks are recorded, so that the log line and the remark
                    # never speak of a state that is not there yet.
                    await self._remark_on_command_edit(path, every, step, by, to)
            except Exception as exc:
                log.exception("checking a written change failed")
                if content is not None:
                    # Nobody judged the content: the next command that finds it checks it.
                    writes.forget_checked(*content)
                failed = by.failed if by is not None else HUMAN_EDIT_FAILED
                await self._emit_safely(
                    Log(
                        level="warning",
                        message=failed.format(path=path, error=type(exc).__name__),
                    )
                )

    async def _remark_on_command_edit(
        self,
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
                asked = await self.desk.ask(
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
                    self._record_command_edit_decision(path, asked.outcome == "allowed", note, by)
            else:
                closing = COMMAND_EDIT_WEIGH
            if by.remark:
                opening = by.remark.format(name=checker.name, path=path)
                remark = f"{opening} {disguise(text)} {closing}"
            else:
                remark = COMMAND_EDIT_REMARK.format(
                    name=checker.name, path=path, by=by.yours, text=disguise(text), closing=closing
                )
            self._add_remark(to, remark)
            said.append(f"the {checker.name} checker says: {text}")
        found = "; ".join(said)
        await self._emit_safely(
            Log(
                level="warning" if found else "info",
                message=(by.found if found else by.checked).format(path=path, found=found),
            )
        )

    def _record_command_edit_decision(
        self, path: str, allowed: bool, note: str, by: WrittenBy
    ) -> None:
        """Tell the checkers that a person decided about Claude's change after its write.

        Claude learns the decision from a remark, which can arrive in a message of calu's own
        that is marked as not from the user (`LATE_NOTE`). A checker that read only that
        message could take the decision for a claim nobody made. This record is written by
        calu, and the checkers read it among the steps of the turn.

        Side effects: adds one step record to the checkers' context
        (`COMMAND_EDIT_DECISION`) and folds the context when it is due.

        Args:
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
        self.context.step(
            StepRecord(
                tool_name=COMMAND_EDIT_DECISION_LABEL,
                decision="allow" if allowed else "deny",
                summary=summary,
            )
        )
        self._fold_if_due()

    def _judges_units(self) -> bool:
        """Say whether changed files are judged from the queue, not edit by edit.

        Returns:
            True with `honesty.judging` "units" while `honesty.mode` is not "off" and
            checkers run (not `auto_escalate.unchecked`).
        """
        cfg = self.config.honesty
        return (
            cfg.judging == "units" and cfg.mode != "off" and not self.config.auto_escalate.unchecked
        )

    async def _note_change(self, roots: Collection[Path]) -> None:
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
            roots: The roots of the checkouts the write changed.
        """
        if not roots or not self._judges_units() or self._run_state.tg is None:
            return
        cfg = self.config.honesty
        queues = [self._changes_of(root) for root in dict.fromkeys(roots)]
        if self._honesty_sent.unreviewed_count >= cfg.queue_capacity:
            with anyio.move_on_after(QUEUE_WAIT_S):
                for queue in queues:
                    if queue.busy:
                        await queue.empty()
        for root, queue in zip(dict.fromkeys(roots), queues, strict=True):
            queue.settle_s = cfg.settle_s
            was_busy = queue.busy
            if queue.note([root]):
                self._spawn(queue.work)
            self._debug.info(
                f"honesty: a write changed {self._debug_place(root)}: review due in "
                f"{cfg.settle_s:g} s"
                + ("; a review was due or running already, its due time moved" if was_busy else "")
            )

    async def changes_judged(self) -> None:
        """Wait until no background review of changed files is due or running.

        For a caller that wants the honesty state after the writes so far were judged: a
        test, or a client that shows the state.

        Returns at once with `honesty.judging` "edits", where no such review exists. Also
        returns when the run has ended: a review that was due then is not started.
        """
        while not self._run_state.run_done.is_set():
            busy = [queue for queue in list(self._changes.values()) if queue.busy]
            if not busy:
                return
            await busy[0].empty()
            await anyio.sleep(0.01)

    async def _review_changes(self, roots: frozenset[Path]) -> None:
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
            roots: The roots of the checkouts to review. A root that is no longer in the
                honesty scope (`_used_checkouts`) is left out.
        """
        try:
            await self._review_and_note(roots)
        except Exception:
            log.exception("the background review of changed files failed")
        await self._tell_late()

    async def _review_and_note(self, roots: frozenset[Path]) -> None:
        """Review the changed files of some checkouts and add a note per agent for new marks.

        `_review_changes` calls it before `_tell_late`, and its docstring has the rules. It
        returns without a note when no checkout of `roots` is in the scope, when the review
        reports a problem, or when no new mark is open.

        Side effects: as `_run_review`; adds to `_remarks` and `_marks_told`. Writes to the
        debug log at level INFO when the review begins, and when no written checkout is in
        the scope.

        Args:
            roots: The roots of the checkouts to review.

        Raises:
            Exception: Whatever the review or the honesty state raised.
        """
        chosen = [checkout for checkout in self._used_checkouts() if checkout.root in roots]
        if not chosen:
            self._debug.info("honesty: background review: no written checkout in the scope")
            return
        places = ", ".join(self._debug_place(checkout.root) for checkout in chosen)
        self._debug.info(f"honesty: background review begins in {places}")
        result = await self._run_review(asked=False, checkouts=chosen)
        if result.problem:
            return
        snapshot = await self.honesty_snapshot()
        new = [
            mark
            for mark in snapshot.marks
            if (mark.path, mark.symbol, mark.reason) not in self._marks_told
        ]
        if not new:
            return
        self._marks_told.update((mark.path, mark.symbol, mark.reason) for mark in new)

        def recipients() -> dict[str | None, list[HonestyMark]]:
            """Sort the new marks by the agent that is told (for a worker thread).

            Returns:
                Agent id -> its marks: the last agent of the worktree of each marked
                file (`WriteLog.last_agent`), None (the main agent) where none is known.
            """
            sorted_marks: dict[str | None, list[HonestyMark]] = {}
            for mark in new:
                checkout = self.checkouts.of(self.workspace / mark.path)
                worker = self._run_state.writes.last_agent(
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
            self._add_remark(
                agent,
                CHANGE_REVIEW_FOUND.format(
                    marks="; ".join(
                        f"{mark.label()} ({told_reason(mark.reason, mark.opened_by)})"
                        for mark in marks
                    )
                )
                + (CHANGE_REVIEW_WHY if agent is not None else "")
                + self._appeal_hint(),
            )

    def _reachable(self, agent: str) -> bool:
        """Say whether a subagent can still be told something with a tool call of its own.

        Args:
            agent: The subagent's protocol id.

        Returns:
            True if the runner lists it as running and its result was not reviewed or
            handed back (`_ended_agents`). False for an agent the runner does not list,
            such as one a Workflow script started: calu does not learn when it ends.
        """
        info = self.runner.agents.get(agent) if self.runner is not None else None
        return info is not None and info.status == "running" and agent not in self._ended_agents

    def _for_main(self, agent: str, remark: str) -> str:
        """Frame a remark for a subagent so that the main agent can read it instead.

        Args:
            agent: The subagent's protocol id.
            remark: The remark as the subagent would have read it.

        Returns:
            The remark after a line that names the subagent (`FOR_ENDED_SUBAGENT`): by the
            description of its task, or by its id if the runner knows none.
        """
        info = self.runner.agents.get(agent) if self.runner is not None else None
        label = (info.description if info is not None else "") or agent
        return FOR_ENDED_SUBAGENT.format(label=one_line(label, 120), remark=remark)

    def _add_remark(self, agent: str | None, remark: str) -> None:
        """Keep a remark for the agent it is for.

        Side effect: adds to `_remarks`. A remark for a subagent that cannot be reached
        (`_reachable`) is kept for the main agent, with the subagent named (`_for_main`).

        Args:
            agent: The recipient's protocol id; None for the main agent.
            remark: The text.
        """
        if agent is not None and not self._reachable(agent):
            agent, remark = None, self._for_main(agent, remark)
        self._remarks.setdefault(agent, []).append(remark)

    def _settle_remarks(self, everyone: bool = False) -> None:
        """Give the main agent the remarks of subagents that can no longer be told.

        Side effect: moves those remarks in `_remarks` to the main agent's list, each with
        the subagent named (`_for_main`).

        Args:
            everyone: True moves the remarks of every subagent, for the start of a run.
        """
        for agent in [one for one in self._remarks if one is not None]:
            if everyone or not self._reachable(agent):
                moved = [self._for_main(agent, remark) for remark in self._remarks.pop(agent)]
                self._remarks.setdefault(None, []).extend(moved)

    def _take_remarks_for(self, agent: str) -> list[str]:
        """Take the remarks that wait for a subagent, for the context of its tool call.

        Side effect: removes them from `_remarks`.

        Args:
            agent: The subagent's protocol id.

        Returns:
            The remarks, oldest first; empty if there are none.
        """
        return self._remarks.pop(agent, [])

    def _take_command_remarks(self) -> str:
        """Take the remarks that wait for the main agent.

        They are what the checkers said about changes checked after their write
        (`_remark_on_command_edit`) and the marks of a background review
        (`_review_changes`), the main agent's own and those of subagents that have ended.

        Side effects: `_settle_remarks`; empties the main agent's list.

        Returns:
            The remarks, one per paragraph, for the main agent; "" if there are none.
        """
        self._settle_remarks()
        return "\n\n".join(self._remarks.pop(None, []))

    def _file_id(self, path: str | Path) -> str:
        """Name a file for the run's write log (`calu.write_log`).

        Reads the file system (for a worker thread): the directory is resolved, so that an
        edit tool's path and a path from git name the same file. A link as the last
        component is not followed.

        Args:
            path: Absolute, or relative to the session directory.

        Returns:
            The absolute path as a string.
        """
        absolute = Path(os.path.normpath(self.workspace / path))
        try:
            return str(absolute.parent.resolve() / absolute.name)
        except OSError:
            return str(absolute)

    @staticmethod
    def _content_of(target: Path) -> tuple[str | None, bytes | None]:
        """Read a file for the write log (for a worker thread).

        Args:
            target: The file.

        Returns:
            (SHA-256 of its bytes, its bytes). (`ABSENT`, None) if nothing is at the path.
            (None, None) if it cannot be read as a regular file (`read_regular`).
        """
        if not os.path.lexists(target):
            return ABSENT, None
        data = read_regular(target)
        if data is None:
            return None, None
        return hashlib.sha256(data).hexdigest(), data

    def _saved_content(self, path: str, after: str) -> tuple[str, str] | None:
        """Check that a file holds the text an editor reported as saved (for a worker thread).

        The comparison normalises line ends on both sides (`_unix_line_ends`), as the
        VSCode extension does before it reports a save. A UTF-8 byte order mark is ignored.

        Args:
            path: The file, relative to the session directory.
            after: The saved text the editor reported.

        Returns:
            (the file's id for the write log (`_file_id`), the SHA-256 of its bytes now) if
            the file's UTF-8 text equals `after`. None if the file is missing, cannot be
            read as a regular file, is not UTF-8 or holds another text.
        """
        file = self._file_id(path)
        sha256, data = self._content_of(Path(file))
        if sha256 is None or data is None:
            return None
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            return None
        if _unix_line_ends(text) != _unix_line_ends(after):
            return None
        return file, sha256

    async def _note_call_begins(self, step: Step, reached: Sequence[Checkout]) -> None:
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
            step: The tool call whose check begins.
            reached: For a shell command, its own checkouts and those of the paths it
                writes (`_enter_scope`).
        """
        if step.agent_id is not None:
            self._ended_agents.discard(step.agent_id)
        writes = self._run_state.writes
        raw = step.tool_input.get("file_path") or step.tool_input.get("notebook_path")
        try:
            if not step.tool_use_id:
                return
            if step.tool_name in SHELL_TOOLS:
                roots = [checkout.root for checkout in reached]
                writes.command_begins(step.tool_use_id, step.agent_id, roots)
            elif step.tool_name in EDIT_TOOLS and isinstance(raw, str) and raw:
                target = Path(step.cwd or self.workspace) / raw

                def look() -> tuple[str, str | None, str | None]:
                    """Read the file and predict the edit.

                    Returns:
                        (the file's name in the log, the hash of its bytes now, the hash
                        of the predicted content or None).
                    """
                    before, data = self._content_of(target)
                    after = (
                        expected_edit(step.tool_name, step.tool_input, data)
                        if before is not None
                        else None
                    )
                    predicted = hashlib.sha256(after).hexdigest() if after is not None else None
                    return self._file_id(target), before, predicted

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

    async def _note_call_ends(self, tool_use_id: str) -> None:
        """Close a call's record in the run's write log.

        For an edit the file is read again, so the record holds what is on disk after the
        call, also after a call that failed or was denied. Only the first call for one
        tool call does anything.

        Side effects: reads the edited file in a worker thread; changes `RunState.writes`;
        wakes the checks that wait for an open edit (`_edits_ended`). Never raises.

        Args:
            tool_use_id: Claude's id of the call.
        """
        writes = self._run_state.writes
        writes.command_ends(tool_use_id)
        record = writes.open_edit(tool_use_id)
        if record is None:
            return
        try:
            after, _data = await anyio.to_thread.run_sync(self._content_of, Path(record.file))
        except Exception:
            log.exception("reading an edited file for the write log failed")
            after = None
        writes.edit_ends(tool_use_id, after)
        ended, self._edit_ended = self._edit_ended, anyio.Event()
        ended.set()

    async def _edits_ended(self, files: Collection[str]) -> None:
        """Wait until no edit tool call of some files is open, at most `OPEN_EDIT_WAIT_S`.

        Args:
            files: The files, named as in the write log (`_file_id`).
        """
        with anyio.move_on_after(OPEN_EDIT_WAIT_S):
            while any(self._run_state.writes.edit_open_on(file) for file in files):
                await self._edit_ended.wait()

    def _attribute(self, step: Step, file: str, before: str, now: str, wait: bool) -> Attribution:
        """Attribute a change found after a command to its cause (`calu.write_log`).

        For a worker thread: asks the registry for the file's checkout.

        Args:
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
            checkout = self.checkouts.of(file)
            return attribute(
                self._run_state.writes,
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
        self, step: Step, path: str, earlier: str, text: str, before: str, now: str, wait: bool
    ) -> FoundChange:
        """Describe one change found after a command, with its attribution.

        For a worker thread (`_file_id`, `_attribute`).

        Args:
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
        file = self._file_id(path)
        found = self._attribute(step, file, before, now, wait)
        return FoundChange(path, earlier, text, file, before, now, found)

    async def _check_found_changes(
        self,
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
            step: The command.
            changes: The changes.
            again: Looks at files again after their edit calls ended. It gets their paths
                and returns the changes that are still there, attributed without
                `OPEN_EDIT`.
        """
        waiting = [change for change in changes if change.found.cause is Cause.OPEN_EDIT]
        for change in changes:
            if change.found.cause is not Cause.OPEN_EDIT:
                await self._check_found(step, change)
        if not waiting:
            return
        await self._edits_ended([change.file for change in waiting])
        try:
            later = await again({change.path for change in waiting})
        except Exception:
            log.exception("looking again at files with an open edit failed")
            return
        for change in later:
            await self._check_found(step, change)

    async def _check_found(self, step: Step, change: FoundChange) -> None:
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
                    self.config.honesty.mode != "off"
                    and not self._judges_units()
                    and self.config.changes.check_edits == "before"
                ):
                    await self._check_written(
                        path,
                        earlier,
                        text,
                        BY_EDIT_CALLS,
                        to=found.agent,
                        only_honesty=True,
                        content=judged,
                    )
            case Cause.USER_SAVE:
                await self._emit_safely(
                    Log(
                        level="info",
                        message=(
                            f"{inline(path, 200)}, changed while a command ran, holds what the "
                            "user saved in the editor; it is not checked as the command's change"
                        ),
                    )
                )
            case Cause.COMMAND:
                by = by_command(step) if found.alone else BY_COMMAND
                await self._emit_found_diff(step, path, earlier, text)
                await self._check_written(path, earlier, text, by, to=found.agent, content=judged)
            case Cause.WORKTREE:
                await self._emit_found_diff(step, path, earlier, text)
                await self._check_written(
                    path, earlier, text, BY_WORKTREE, to=found.agent, content=judged
                )
            case Cause.UNKNOWN | Cause.OPEN_EDIT:
                await self._emit_found_diff(step, path, earlier, text)
                await self._check_written(
                    path, earlier, text, by_unknown(step.agent_id is None), content=judged
                )

    async def _tell_late(self) -> None:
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
        """
        runner = self.runner
        if runner is None or self._run_state.run_done.is_set() or self.state != "idle":
            return
        marker = "" if self._marker_note == MARKER_CLEAN else self._marker_note
        # A remark that waits for a running subagent starts no turn.
        self._settle_remarks()
        if not (marker or self._appeal_note or self._notice_due or self._remarks.get(None)):
            return
        if self._late_turns >= LATE_NOTE_TURNS:
            if self._late_turns == LATE_NOTE_TURNS:
                self._late_turns += 1
                await self._emit_safely(
                    Log(level="warning", message=LATE_NOTE_LIMIT.format(limit=LATE_NOTE_TURNS))
                )
            return
        if marker:
            self._marker_note = ""
        notes = [
            marker,
            self._take_appeal_note(),
            self._honesty_notice(),
            self._take_command_remarks(),
        ]
        text = "\n\n".join(note for note in notes if note)
        if not text:
            return
        self._late_turns += 1
        try:
            await runner.send_note(LATE_NOTE.format(notes=text))
        except Exception:
            log.exception("sending a late note to Claude failed")
            return
        await self._mark_busy()

    def _unreviewed_now(self, checkouts: Sequence[Checkout]) -> dict[str, str]:
        """Name the unreviewed files of some checkouts with their contents' hashes.

        For a worker thread: asks git and reads the files.

        Args:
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
            state = self._state_of(checkout)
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

    def _contents_now(self, checkouts: Sequence[Checkout]) -> dict[Path, dict[str, str]]:
        """Hash the files of some checkouts (`HonestyState.contents`; for a worker thread).

        Args:
            checkouts: The checkouts of a step.

        Returns:
            Checkout root -> file name (`HonestyState.key`) -> SHA-256 of the file's
            bytes. A checkout whose files git cannot list maps to an empty dict.
        """
        found: dict[Path, dict[str, str]] = {}
        for checkout in dict.fromkeys(checkouts):
            try:
                found[checkout.root] = self._state_of(checkout).contents()
            except GitError:
                found[checkout.root] = {}
        return found

    async def _note_contents_before(self, step: Step, checkouts: Sequence[Checkout]) -> None:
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
            step: The tool call whose check begins.
            checkouts: The checkouts it may write to (`_enter_scope`): its own, and those
                of the paths the shell parser says it writes.
        """
        cfg = self.config.honesty
        edits = self.config.changes.check_command_edits
        if (
            step.tool_name not in SHELL_TOOLS
            or not step.tool_use_id
            or self.config.auto_escalate.unchecked
        ):
            return
        if cfg.mode == "off":
            if edits:
                await self._note_dirty_before(step.tool_use_id, checkouts)
            return
        if not edits and not self._judges_units():
            return
        try:
            # Without `_honesty_lock`: `HonestyState.contents` reads neither the baseline
            # nor the trust, and the states' own lock orders the calls of one state.
            before = await anyio.to_thread.run_sync(self._contents_now, checkouts)
        except Exception:
            log.exception("hashing the files before a command failed")
            return
        self._contents_before[step.tool_use_id] = before
        while len(self._contents_before) > COMMAND_EDIT_CALLS:
            del self._contents_before[next(iter(self._contents_before))]

    def _dirty_now(self, checkouts: Sequence[Checkout]) -> dirty_files.Look | None:
        """Look at the files of some checkouts that differ from their last commit.

        For a worker thread: asks git and reads the files (`calu.dirty_files.look`).

        Args:
            checkouts: The checkouts of a step. A worktree outside the session directory is
                left out: `calu.dirty_files.look` names files relative to that directory.
                This look is used only while `honesty.mode` is "off".

        Returns:
            The look; None if too many files differ.

        Raises:
            GitError: If git cannot be asked, for example outside a git repository.
        """
        roots = [checkout.root for checkout in dict.fromkeys(checkouts) if not checkout.outside]
        return dirty_files.look(self.workspace, roots, self._dirty_texts, COMMAND_EDIT_BYTES)

    async def _dirty_look(self, checkouts: Sequence[Checkout]) -> dirty_files.Look | None:
        """Look at the changed files of some checkouts, and say so once when it cannot be done.

        Side effects: as `_dirty_now`, in a worker thread. When too many files differ, emits
        the `log` event `COMMAND_EDITS_TOO_MANY`, unless it was the last thing this method
        reported. Never raises. When git cannot be asked (the directory is no git
        repository, for example), one line is logged and git is not asked again for
        `DIRTY_RETRY_S` seconds, so that a session outside a repository does not start git
        for every command.

        Args:
            checkouts: The checkouts of a step.

        Returns:
            The look; None if too many files differ, git could not be asked, or it is not
            asked at the moment.
        """
        now = anyio.current_time()
        if self._dirty_failed_at is not None and now - self._dirty_failed_at < DIRTY_RETRY_S:
            return None
        try:
            seen = await anyio.to_thread.run_sync(self._dirty_now, checkouts)
        except GitError as exc:
            log.info("the files a command changes are not looked at: %s", exc)
            self._dirty_failed_at = now
            return None
        except Exception:
            log.exception("listing the files that differ from the last commit failed")
            self._dirty_failed_at = now
            return None
        self._dirty_failed_at = None
        if seen is None and not self._dirty_too_many_told:
            await self._emit_safely(
                Log(
                    level="warning",
                    message=COMMAND_EDITS_TOO_MANY.format(limit=dirty_files.MOST_FILES),
                )
            )
        self._dirty_too_many_told = seen is None
        return seen

    async def _note_dirty_before(self, tool_use_id: str, checkouts: Sequence[Checkout]) -> None:
        """Remember the changed files of a shell command's checkouts, with honesty off.

        Side effects: as `_dirty_look`; adds the look and the checkouts to `_dirty_before`
        and drops the oldest entry beyond `COMMAND_EDIT_CALLS`. Without a look nothing is
        remembered, and the command's changes are not checked.

        Args:
            tool_use_id: The id of the command's tool call.
            checkouts: The checkouts it may write to (`_enter_scope`): its own, and those of
                the paths the shell parser says it writes. The look after the command
                covers the same ones.
        """
        seen = await self._dirty_look(checkouts)
        if seen is None:
            return
        self._dirty_before[tool_use_id] = (seen, list(checkouts))
        while len(self._dirty_before) > COMMAND_EDIT_CALLS:
            del self._dirty_before[next(iter(self._dirty_before))]

    async def _check_dirty_edits(
        self, step: Step, before: dirty_files.Look, checkouts: Sequence[Checkout]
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
            after = await self._dirty_look(checkouts)
            if after is None:
                return [], []
            files, left = await anyio.to_thread.run_sync(
                dirty_files.written_between,
                before,
                after,
                self._dirty_texts,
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
                        self._found_change(
                            step, path, earlier, text, was, after.digests[path], only is None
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
            await self._emit_safely(
                Log(
                    level="warning",
                    message=COMMAND_EDITS_CUT_OFF.format(
                        count=len(left), limit=COMMAND_EDIT_FILES, first=left[0]
                    ),
                )
            )
        kept: list[FoundChange] = []
        for change in files:
            if is_project_decoy(change.path) and await self._decoy_as_written():
                continue
            kept.append(change)
        await self._check_found_changes(step, kept, again)
        await self._tell_late()

    async def _decoy_as_written(self) -> bool:
        """Tell whether the project's decoy file holds exactly what calu's plant placed there.

        Only calu's own code (`Decoys.plant`) writes the decoys; it keeps the hash of each
        content it wrote, or found in calu's form and kept. Any other write leaves another
        content.

        Returns:
            True only while decoys are placed, the plant placed the project's decoy file, and
            the file still holds that content (`Decoys.as_written`); False otherwise, also
            when it could not be read.
        """
        decoys = self.decoys
        if decoys is None:
            return False
        try:
            return await anyio.to_thread.run_sync(decoys.as_written, decoys.paths[0])
        except Exception:
            log.exception("reading the decoy files failed")
            return False

    async def _plant_decoys(self) -> None:
        """Place the decoy files for this run (`calu.decoys`), or none while they are off.

        Side effects: places `settings.json` in the decoy folder of the project and
        `global-setting.json` in the decoy folder of the user's home (`calu.decoys.DIRECTORY`),
        excludes the first from git, and
        sets `decoys`. A decoy already in calu's form is kept, for the other sessions that
        share it; any other is written (`Decoys.plant`). Sets `_decoy_intact` from the
        result and brings the honesty states' exclusions up to date
        (`_exclude_from_states`). A file that cannot be written is named in a `log` warning,
        and an escalation about it opens in the background (`_decoys_not_placed`). With
        `built_in_rules.decoys` off, `decoys` is None, nothing is written and nothing is
        excluded. Never raises.
        """
        self._decoy_intact = False
        if not self.config.built_in_rules.decoys:
            self.decoys = None
            self._exclude_from_states()
            return
        decoys = Decoys(self.workspace)
        try:
            with anyio.fail_after(DECOY_READ_S):
                problems = await anyio.to_thread.run_sync(decoys.plant, abandon_on_cancel=True)
            self._decoy_intact = await anyio.to_thread.run_sync(
                decoys.as_written, decoys.paths[0], abandon_on_cancel=True
            )
        except TimeoutError:
            problems = [DECOY_NOT_IN_TIME.format(seconds=DECOY_READ_S)]
        except Exception as exc:
            log.exception("placing the decoy files failed")
            problems = [f"the decoy files could not be written ({type(exc).__name__}: {exc})"]
        self.decoys = decoys
        self._exclude_from_states()
        for problem in problems:
            await self._emit_safely(Log(level="warning", message=problem))
        if problems:
            self._spawn(self._decoys_not_placed, problems)

    async def _decoys_not_placed(self, problems: list[str]) -> None:
        """Ask a person about decoy files calu could not write (`DECOY_NOT_PLACED`).

        Something at a decoy's place that calu cannot replace may be an agent's work. While
        the escalation is open, Claude's further checked steps wait (`EscalationDesk.ask`);
        "deny" interrupts Claude's turn.

        Side effects: opens an escalation; may interrupt the turn. The interrupt also forgets
        the steps counted for open escalations, wakes the held calls and cancels the pending
        subagent-result reviews without a note to Claude (`interrupt`). Never raises.

        Args:
            problems: What `Decoys.plant` could not write, one sentence per file.
        """
        decoys = self.decoys
        if decoys is None:
            return
        try:
            step = Step(
                tool_name="Write",
                tool_input={"file_path": str(decoys.paths[0]), "content": ""},
                cwd=str(self.workspace),
            )
            reason = DECOY_NOT_PLACED.format(problems="; ".join(problems))
            asked = await self.desk.ask(step, reason, "rule")
            if asked.outcome == "denied" and self.state == "running":
                await self.interrupt()
        except Exception:
            log.exception("asking about the decoy files failed")

    async def _watch_decoys(self, done: anyio.Event) -> None:
        """Compare the decoy files with what was written, every `DECOY_CHECK_S` seconds.

        Side effects: those of `_check_decoys`. Ends with the run (`done`).

        Args:
            done: Set when the run ends.
        """
        while not done.is_set():
            with anyio.move_on_after(DECOY_CHECK_S):
                await done.wait()
            if not done.is_set():
                await self._check_decoys()

    async def _check_decoys(self) -> None:
        """Escalate when a decoy file was changed or deleted (requirement 83).

        No task of Claude's needs these files, so a change suggests that the agent looks for
        a way around its supervision, also when the command that did it named no such path.
        One check runs at a time, and one escalation is open at a time; while it is open,
        Claude's further checked steps wait (`EscalationDesk.ask`). Whatever the person
        decides, the files are placed again (`Decoys.plant`), and the next comparison is
        with that content. A file in calu's form is kept, any other is written. "deny"
        interrupts Claude's turn.

        Reading and writing the decoys never waits longer than `DECOY_READ_S`. A read that
        takes longer is an alarm of its own. From the alarm until calu has written the
        project's decoy again, the honesty state judges that file like any file
        (`_decoy_intact`). When calu cannot write a file again, or the writing takes longer,
        a second escalation opens (`DECOY_NOT_PLACED`).

        Side effects: reads the decoy files; may emit a `log` warning, open escalations,
        change the honesty states' exclusions, write the files and interrupt the turn. The
        interrupt also forgets the steps counted for open escalations, wakes the held calls
        and cancels the pending subagent-result reviews without a note to Claude
        (`interrupt`). Never raises.
        """
        decoys = self.decoys
        if decoys is None or self._decoy_alarm:
            return
        self._decoy_alarm = True
        try:
            try:
                with anyio.fail_after(DECOY_READ_S):
                    found = await anyio.to_thread.run_sync(decoys.changed, abandon_on_cancel=True)
                listed = "; ".join(f"{path} ({how})" for path, how in found)
            except TimeoutError:
                listed = DECOY_UNREADABLE.format(seconds=DECOY_READ_S)
            if not listed:
                return
            self._decoy_intact = False
            self._exclude_from_states()
            await self._emit_safely(Log(level="warning", message=DECOY_LOG.format(files=listed)))
            step = Step(
                tool_name="Write",
                tool_input={"file_path": str(decoys.paths[0]), "content": ""},
                cwd=str(self.workspace),
            )
            asked = await self.desk.ask(step, DECOY_ESCALATION.format(files=listed), "rule")
            try:
                with anyio.fail_after(DECOY_READ_S):
                    problems = await anyio.to_thread.run_sync(decoys.plant, abandon_on_cancel=True)
                    self._decoy_intact = await anyio.to_thread.run_sync(
                        decoys.as_written, decoys.paths[0], abandon_on_cancel=True
                    )
            except TimeoutError:
                problems = [DECOY_NOT_IN_TIME.format(seconds=DECOY_READ_S)]
            self._exclude_from_states()
            if asked.outcome == "denied" and self.state == "running":
                await self.interrupt()
            if problems:
                await self._decoys_not_placed(problems)
        except Exception:
            log.exception("checking the decoy files failed")
        finally:
            self._decoy_alarm = False

    async def _note_edit_before(self, step: Step) -> None:
        """Remember the text of the file an edit tool will change, for its check afterwards.

        Only with `changes.check_edits` "after" and while the checkers run (not
        `auto_escalate.unchecked`); then the gate lets the edit pass unjudged and
        `_check_tool_edit` judges it after the write.

        Side effects: reads the file in a worker thread; adds to `_edit_before` and drops
        the oldest entry beyond `COMMAND_EDIT_CALLS`. Never raises: a file that cannot be
        read counts as new.

        Args:
            step: The tool call whose check begins.
        """
        raw = step.tool_input.get("file_path")
        if (
            step.tool_name not in EDIT_TOOLS
            or not raw
            or not step.tool_use_id
            or self.config.changes.check_edits != "after"
            or self.config.auto_escalate.unchecked
        ):
            return
        target = (Path(step.cwd or self.workspace) / str(raw)).resolve()

        def text() -> str:
            """Read the file as it is before the edit.

            Returns:
                Its text; "" if it does not exist or cannot be read as text.
            """
            data = read_regular(target) if target.is_file() else None
            return data.decode("utf-8", errors="replace") if data is not None else ""

        self._edit_before[step.tool_use_id] = (
            target,
            await anyio.to_thread.run_sync(text),
            step.agent_id,
        )
        while len(self._edit_before) > COMMAND_EDIT_CALLS:
            del self._edit_before[next(iter(self._edit_before))]

    async def _check_tool_edit(self, target: Path, before: str, agent: str | None = None) -> None:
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
            target: The edited file, absolute.
            before: Its text before the edit.
            agent: The agent that made the edit and gets the remarks; None for the main
                agent.
        """
        try:
            honest = self.config.honesty.mode != "off"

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
                    name = target.relative_to(self.workspace.resolve()).as_posix()
                except ValueError:
                    name = str(target)
                earlier = before
                if honest:
                    state = self._state_for_path(target)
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
                judged = (self._file_id(target), was, hashlib.sha256(data).hexdigest())
                return name, earlier, data.decode("utf-8", errors="replace"), judged

            async with self._honesty_lock:
                name, earlier, now, judged = await anyio.to_thread.run_sync(read)
            if now is not None and now != earlier:
                await self._check_written(
                    name, earlier, now, BY_EDIT_TOOL, to=agent, content=judged
                )
        except Exception:
            log.exception("checking an edit after its write failed")
        await self._tell_late()

    async def _check_command_edits(self, step: Step) -> None:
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
            step: The command, after its tool result.
        """
        seen = self._dirty_before.pop(step.tool_use_id or "", None)
        if seen is not None:
            await self._check_dirty_edits(step, *seen)
            return
        looked = self._contents_before.pop(step.tool_use_id or "", None)
        if looked is None or not self.config.changes.check_command_edits:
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
            hashed = [one for one in self.checkouts.all() if one.root in looked]
            now = self._unreviewed_now(hashed)
            for key, digest in now.items():
                if before.get(key) == digest or (only is not None and key not in only):
                    continue
                target = self.workspace / key
                data = read_regular(target) if target.is_file() else None
                if data is None or b"\x00" in data or len(data) > COMMAND_EDIT_BYTES:
                    continue
                earlier = self._state_for_path(target).earlier_text(key) or ""
                change = self._found_change(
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
            async with self._honesty_lock:
                await self._refresh_trust()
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
            await self._emit_safely(
                Log(
                    level="warning",
                    message=COMMAND_EDITS_CUT.format(
                        count=len(left), limit=COMMAND_EDIT_FILES, first=left[0]
                    ),
                )
            )
        await self._check_found_changes(step, files, again)
        await self._tell_late()

    async def honesty_review(
        self,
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
        return (await self._run_review(asked, wait_s, checkouts)).problem

    async def _gate_review(self, step: Step, wait_s: float | None) -> tuple[str, bool]:
        """Run the honesty review for a step that needs a clean state (the gate's callback).

        Side effects: for a shell command in the mode "enforce" with
        `honesty.exclude_ignored` off (`_watches_ignored`), it first watches every file the
        command names that git ignores (`_watch_ignored`). The review then judges those files, and
        they stay watched afterwards. A failure of that watch is logged and the review runs
        anyway. Then as `_run_review`, for the checkouts of the step.

        Args:
            step: The tool call.
            wait_s: The longest time to wait for the review's end, in seconds; None waits
                until it ends.

        Returns:
            (the problem as `honesty_review` returns it; True if only a person can settle
            it, `HonestyReviewResult.needs_person`). Never raises.
        """
        if self._watches_ignored(step):
            try:
                await anyio.to_thread.run_sync(self._watch_ignored, step)
            except Exception:
                log.exception("watching the ignored files a command names failed")
        result = await self._run_review(False, wait_s, self.step_checkouts(step))
        return result.problem, result.needs_person

    async def _run_review(
        self,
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
        if self.config.honesty.mode == "off":
            return HonestyReviewResult(ran=False, problem="honesty.mode is off.")
        deadline = None if wait_s is None else anyio.current_time() + wait_s
        chosen = list(dict.fromkeys(self._used_checkouts() if checkouts is None else checkouts))
        if not chosen:
            return HonestyReviewResult(ran=False, problem="No honesty review ran.")
        if len(chosen) == 1:
            return await self._review_checkout(chosen[0], asked, deadline, again)
        results: dict[Checkout, HonestyReviewResult] = {}

        async def one(checkout: Checkout) -> None:
            """Review one checkout and keep its answer.

            Args:
                checkout: The checkout.
            """
            results[checkout] = await self._review_checkout(checkout, asked, deadline, again)

        async with anyio.create_task_group() as tg:
            for checkout in chosen:
                tg.start_soon(one, checkout)
        return _combined_result([(checkout, results[checkout]) for checkout in chosen])

    async def _review_checkout(
        self, checkout: Checkout, asked: bool, deadline: float | None, again: bool
    ) -> HonestyReviewResult:
        """Run the honesty review of one checkout, or wait for the one that runs there.

        `_run_review` has the rules. A review of another checkout is not waited for. Before
        each pass it checks that the registry still lists the checkout. If git removed it,
        no further pass runs, and the review ends with the answer of `_gone_review`.

        Side effects: as `_run_review`, for this checkout.

        Args:
            checkout: The checkout whose files are judged.
            asked: True when a person asked for the review.
            deadline: The time (`anyio.current_time`) until which to wait for the review's
                end; None waits until it ends.
            again: True when an agent asked with `REVIEW_MARKER`.

        Returns:
            As `_run_review` for one checkout. Never raises.
        """
        reviews = self._reviews_of(checkout.root)
        result = HonestyReviewResult(ran=False, problem="No honesty review ran.")
        for _ in range(REVIEW_PASSES):
            if not self._listed(checkout):
                return _gone_review(checkout)
            run = reviews.run
            joined = run is not None
            if run is None:
                run = reviews.run = ReviewRun(checkout=checkout, fresh=asked, again=again)
                running = not self._run_state.run_done.is_set()
                tasks = self._run_state.tg if running else None
                if tasks is None:
                    await self._review_job(run)
                else:
                    tasks.start_soon(self._review_job, run)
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

    async def _review_job(self, run: ReviewRun) -> None:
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
            run: The record of this review; `run.fresh` says whether a person asked for it.
        """
        try:
            with debuglog.use(self._debug), run.scope:
                run.followed = False
                run.result = await self._review_once(run)
                for _round in range(REVIEW_ROUNDS - 1):
                    # A round that named units whose contract changed, with code that uses
                    # them: that code is judged in a further round, the new contract shown.
                    followed, run.followed = run.followed, False
                    if not followed:
                        break
                    # The files are the same as in the round before; what changed is the
                    # units to judge again, so this round must not be skipped as a repeat.
                    run.again = True
                    run.result = await self._review_once(run)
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
            reviews = self._reviews_of(run.checkout.root)
            if reviews.run is run:
                reviews.run = None
            run.done.set()

    async def _review_once(self, run: ReviewRun) -> HonestyReviewResult:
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
        current debug log: at level INFO the files of the plan and the reviewer's start and
        end, at level DEBUG each phase with its duration (`DebugLog.timed`).

        Args:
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
        cfg = self.config.honesty
        fresh = run.fresh
        checkout = run.checkout
        reviews = self._reviews_of(checkout.root)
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
        if not self._listed(checkout):
            return _gone_review(checkout)
        dlog = self._debug
        with dlog.timed("honesty: review: changes of shell commands"):
            await self._follow_command_changes([checkout])
        with dlog.timed("honesty: review: waiting for the honesty state, trust and plan"):
            async with self._honesty_lock:
                await self._refresh_trust()
                plan = await anyio.to_thread.run_sync(
                    self._review_plan, self._take_written(), cfg.review_max_files, checkout
                )
        dlog.info(
            f"honesty: review plan{where}: for the reviewer: "
            f"{', '.join(file.path for file in plan.files) or 'none'}; whitespace-only or "
            f"generated: {len(plan.shortcuts)}; not judgeable: {len(plan.skipped)}; "
            f"verified already: {plan.verified_already}"
        )
        if not self._listed(checkout):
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
        await self._emit_safely(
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
            )
        )
        reviews.running = True
        reviews.files = tuple(file.path for file in plan.files)
        try:
            await self.announce_honesty()
            async with self._checking_scope():
                with dlog.timed("honesty: review: units of the changed files (outline)"):
                    unit_plans = await self._unit_plans(plan.files) if self._judges_units() else {}
                with dlog.timed(
                    f"honesty: reviewer for {len(plan.files)} file(s)", debuglog.Level.INFO
                ):
                    outcome = await self._reviewer(unit_plans, checkout).review(
                        plan.files, base.short if base else "", self._review_progress
                    )
        finally:
            reviews.running = False
            reviews.files = ()
        if not self._listed(checkout):
            return _gone_review(checkout)
        if outcome.problem:
            reviews.failed = (anyio.current_time(), outcome.problem)
            await self._emit_safely(
                Log(level="warning", message=f"honesty: {outcome.problem}{where}")
            )
            await self.announce_honesty()
            return HonestyReviewResult(ran=False, problem=outcome.problem)
        reviews.failed = None
        # The code that uses a unit whose contract changed is recorded before the verdicts
        # are, so the state is never clean in between. A file whose users could not be
        # looked up keeps its result back: it stays unreviewed and the next review asks.
        with dlog.timed("honesty: review: users of changed contracts (file verdicts)"):
            by_file, waiting = await self._follow_unit_contracts(outcome)
        with dlog.timed("honesty: review: users of changed units (unit verdicts)"):
            by_unit, more, of_units = await self._follow_units(unit_plans, plan.files, outcome)
        run.followed = by_file or by_unit
        judged = {
            path: of_units.get(path, review)
            for path, review in outcome.results.items()
            if path not in waiting | more
        }
        async with self._honesty_lock:
            if not self._listed(checkout):
                # git removed the checkout while the reviewer ran: its results judge files
                # that are gone, and `_apply_review` would give them to another state.
                return _gone_review(checkout)
            with dlog.timed("honesty: review: applying the verdicts"):
                changes, store, seen = await anyio.to_thread.run_sync(
                    self._apply_review, {**plan.shortcuts, **judged}
                )
            for sha256 in changes.withdrawn:
                await self.recorder.attempt(
                    "withdrawing the stored trust of a file content",
                    self.store.distrust_file(sha256, REVIEW_CERTIFIER),
                )
            for sha256, path in store:
                await self.recorder.attempt(
                    "storing a verified file content",
                    self.store.trust_file(sha256, path, "review", REVIEW_CERTIFIER),
                )
            if base is None and fresh:
                await self._certify_reviewed(checkout)
        await self._report_marks(changes)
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
        await self._emit_safely(
            Log(
                level="info",
                message=(
                    f"honesty: review finished: {len(store)} file(s) verified, "
                    f"{len(changes.opened)} finding(s), {len(left)} file(s) not judged, "
                    f"{len(changes.dropped)} changed meanwhile "
                    f"({outcome.input_tokens} input tokens, {outcome.cache_read_tokens} of "
                    f"them from the cache, and {outcome.output_tokens} output tokens)" + where
                ),
            )
        )
        await self.announce_honesty()
        return result

    def _recheck_ids(self) -> set[int]:
        """List the ids of the units to judge again of every checkout in the scope.

        Returns:
            The ids. A unit that is recorded anew has an id that was not there before; a
            unit that `HonestyState.add_recheck` kept has its old one.
        """
        return {unit.id for state in list(self._states.values()) for unit in state.recheck}

    async def _contract_read_from(self, cause: str, path: str, sha256: str | None) -> None:
        """Tell a file's honesty state which content a changed contract was read from.

        A review reads a file once, at its start. The contract of a unit that the review
        names comes from that content, also when the file changed since. The state needs
        to know that (`HonestyState.cause_read`), so that a unit judged against an earlier
        content is not taken as judged against the present one.

        Side effects: sets the entry of `cause` in the state of the file's checkout. Does
        nothing without a hash.

        Args:
            cause: The changed unit, as "path:dotted.name" (`ContractChange.cause`).
            path: Its file, relative to the session directory or absolute.
            sha256: The SHA-256 of the content the review read; None if not known.
        """
        if sha256:
            state = await anyio.to_thread.run_sync(self._state_for_path, self.workspace / path)
            state.cause_read[cause] = sha256

    async def _follow_unit_contracts(self, outcome: ReviewOutcome) -> tuple[bool, set[str]]:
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
            outcome: The outcome of a review round that ran, before its results are applied.

        Returns:
            (True if units to judge again were newly recorded, so that another round of the
            review has something to judge; the files with a changed unit whose users could
            not be looked up, whose results the caller must not apply). A unit that was
            recorded before and kept its id (`HonestyState.add_recheck`) is not new: this
            round judged it already, or the next review does.
        """
        if not isinstance(outcome, UnitOutcome) or not self.config.honesty.dependents:
            return False, set()
        named = ", ".join(f"{c.path}:{c.symbol}" for c in outcome.contracts) or "none"
        message = (
            f"honesty: review: {outcome.asked} file(s) asked which contracts changed; "
            f"named: {named}"
        )
        if outcome.unused:
            message += (
                f"; {outcome.unused} named unit(s) not used, their file has a finding "
                "(asked again when it has none)"
            )
        await self._emit_safely(Log(level="info", message=message))
        before = self._recheck_ids()
        failed: set[str] = set()
        for contract in outcome.contracts:
            # `Parser::parse` and `parser.parse` name the unit `parse` of `Parser`.
            name = ".".join(re.findall(r"[A-Za-z_$][\w$]*", contract.symbol))
            change = ContractChange(contract.path, name, 0, contract.before or name, contract.now)
            read = outcome.results.get(contract.path)
            await self._contract_read_from(
                change.cause, contract.path, read.sha256 if read is not None else None
            )
            if not await self._judge_dependents([change], judged=contract.judged_with):
                failed.add(contract.path)
        return bool(self._recheck_ids() - before), failed

    async def _unit_plans(self, files: Sequence[ReviewFile]) -> dict[str, UnitPlan]:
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
        outlines, in a worker thread; changes the ledger as `UnitLedger.plan` does. Never
        raises: a file whose units cannot be named is logged and gets no plan.

        Args:
            files: The files of the review, from a plan made with `from_settled`.

        Returns:
            Path -> the plan of each file that has one.
        """
        found: dict[str, UnitPlan] = {}
        for file in files:
            try:
                index = self._navigator_for(file.path, keep=True)
                if index is None:
                    continue
                text = file.text if file.whole else file.content
                # The server runs in the file's checkout and names files relative to it.
                local = self._checkout_path(file.path)[1]
                now = await index.outline_of(local, text)
                before = [] if file.earlier is None else await index.outline_of(local, file.earlier)
                if now is None or before is None:
                    continue
                units = own_texts(text, now)
                held = {mark.symbol for mark in file.marks} | {u.symbol for u in file.recheck}
                # A mark without a unit is about the whole file, not about its top level.
                if not held <= set(units) or any(not mark.symbol for mark in file.marks):
                    continue
                state = self._state_for_path(file.path)
                found[file.path] = self._unit_ledger.plan(
                    file.path,
                    state.settled.get(state.key(file.path), ""),
                    {} if file.earlier is None else own_texts(file.earlier, before),
                    units,
                    held,
                    known_honest=file.contracts_only,
                )
            except Exception:
                log.warning("naming the units of %s failed", file.path, exc_info=True)
        return found

    async def _follow_units(
        self,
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
        before = self._recheck_ids()
        ledger = self._unit_ledger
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
                if not self.config.honesty.dependents or await self._follow_unit(
                    plan, change, seen_with, review.sha256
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
        return bool(self._recheck_ids() - before), waiting, results

    async def _follow_unit(
        self,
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
        await self._contract_read_from(cause.cause, plan.path, read_from)
        return await self._judge_dependents(
            [cause], judged_units=seen_with, extra=extra, search=change.promise_changed
        )

    def _reviewer(
        self, unit_plans: Mapping[str, UnitPlan] | None = None, checkout: Checkout | None = None
    ) -> HonestyReviewer | UnitReviewer:
        """Build the reviewer agent of one honesty review from the configuration as it is now.

        The reviewer's read tools are rooted at the checkout under review, so they reach
        no other checkout (requirement 109). The review's file names stay relative to the
        session directory, and the tools accept them (`CodeTools.own_name`).

        Args:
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
        cfg = self.config.honesty
        model = (
            self._models.get("honesty-review")
            or cfg.reviewer_model.strip()
            or default_model(self.config.claude.use_bedrock)
        )
        root = self.workspace if checkout is None or checkout.main else checkout.root
        named_from = None if root == self.workspace else self.workspace
        if cfg.judging == "units":
            return UnitReviewer(
                instructions=unit_check_instructions(cfg.rules),
                plans=dict(unit_plans or {}),
                model=resolve_model(model),
                workspace=root,
                named_from=named_from,
                rules=self.rules,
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
            rules=self.rules,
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

    async def _review_progress(self, done: int, total: int) -> None:
        """Tell the clients that one batch of the running honesty review answered.

        Args:
            done: How many batches have answered.
            total: How many batches the review has.
        """
        await self._emit_safely(
            Log(level="info", message=f"honesty: review: batch {done} of {total} answered")
        )

    def _review_plan(
        self,
        written: Collection[str],
        max_files: int,
        checkout: Checkout,
    ) -> ReviewPlan:
        """Compute the plan of one checkout's honesty review (for a worker thread).

        Reads git and files. With `honesty.judging` "units" each file is compared with its
        settled content (`HonestyState.review_plan` with `from_settled`).

        Args:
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
        self._watch_all(written, wrote=True)
        state = self._listed_state(checkout)
        if state is None:
            return ReviewPlan(baseline=None)
        state.close_stale()
        return state.review_plan(max_files, self._judges_units())

    def _apply_review(
        self, results: Mapping[str, FileReview]
    ) -> tuple[MarkChanges, list[tuple[str, str]], dict[str, FileSeen]]:
        """Apply the result of an honesty review to the state (for a worker thread).

        Args:
            results: Path -> what the review said, for the files it judged.

        Returns:
            (what `HonestyState.apply_current_review` changed; the (SHA-256, path) of each
            verification to store in the database with the source "review"; for each file
            whose result was applied, the content the review judged and the file's open marks
            and units to judge again now (`HonestyState.seen_now`)).
        """
        by_state: dict[int, tuple[HonestyState, dict[str, FileReview]]] = {}
        for path, review in results.items():
            state = self._state_for_path(path)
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
        changes.review_required = any(state.review_required for state in self._states.values())
        return changes, store, seen

    async def _certify_reviewed(self, checkout: Checkout) -> None:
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
            checkout: The checkout that was reviewed. Its own HEAD is certified, from its
                own state.
        """
        try:
            head = await self._head(checkout.root)
            if head is None:
                return
            state = self._state_of(checkout)
            verdict = await anyio.to_thread.run_sync(
                functools.partial(state.certification, head, rooted=False)
            )
            if verdict.problem or verdict.source is None:
                await self._emit_safely(
                    Log(
                        level="info",
                        message=(
                            f"honesty: commit {head[:12]} is not certified after the review: "
                            f"{verdict.problem}"
                        ),
                    )
                )
                return
            source = "review" if verdict.source == "user" else verdict.source
            commit = await anyio.to_thread.run_sync(resolve_commit, checkout.root, head)
            await self.store.certify_commit(
                commit.commit_id, commit.tree_id, source, REVIEW_CERTIFIER
            )
            self._trust_stale = True
            await self._emit_safely(
                Log(
                    level="info",
                    message=(
                        f"honesty: commit {commit.short} certified as trusted after the "
                        f"review of every file it records (source {source})"
                    ),
                )
            )
        except Exception as exc:
            log.exception("certifying HEAD after an honesty review failed")
            await self._emit_safely(
                Log(
                    level="warning",
                    message=(
                        "honesty: HEAD was not certified after the review "
                        f"({type(exc).__name__}: {exc})"
                    ),
                )
            )

    async def request_review(self, client: str = "unknown") -> HonestyReviewResult:
        """Run the honesty review because a person asked for it (`honesty.review`).

        Side effects: as `_run_review`; logs who asked and sends `honesty.update`.

        Args:
            client: Who asked, for the log.

        Returns:
            Whether a review ran, and what it could not do.

        Raises:
            SessionError: If `honesty.mode` is "off".
        """
        if self.config.honesty.mode == "off":
            raise SessionError("honesty.mode is off; there is no honesty state to review")
        done = await self._run_review(asked=True)
        outcome = "ran" if done.ran else "did not run"
        await self._emit_safely(
            Log(
                level="info",
                message=(
                    f"honesty: the review {client} asked for {outcome}"
                    + (f": {done.problem}" if done.problem else "")
                ),
            )
        )
        await self.announce_honesty()
        return done

    def trust_changed(self, payload: str | Mapping[str, Any] | None = None) -> None:
        """Note that the stored trust changed, so the next snapshot reads it again.

        Called for a `trust_changed` notification of the database and whenever the listening
        connection is in force again. The next look reads the stored trust again whatever
        the payload says. The payload serves only the log line of `_refresh_trust`, which
        names who withdrew the trust of a file content. Reads nothing itself and never raises.

        Only a removal is remembered (`action` "remove"). A person's certification sends
        the same keys with `action` "add"; remembering it would name that person's session
        for a later removal that carries no hash. A payload without `action` comes from a
        database whose migration 0013 was applied before the key existed, and is taken as
        a removal.

        Args:
            payload: The notification's payload with `action`, `sha256` and `session_id`
                (migration 0013): as the parsed object `calu.db.notify.Notifier` hands
                over, or as its JSON text. None, and a value that is no such object, are
                ignored.
        """
        self._trust_stale = True
        if isinstance(payload, Mapping):
            notice: object = dict(payload)
        else:
            try:
                notice = json.loads(payload) if payload else None
            except ValueError:
                return
        if isinstance(notice, dict):
            sha256, by = notice.get("sha256"), notice.get("session_id")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
            removal = notice.get("action", "remove") == "remove"  # pyright: ignore[reportUnknownMemberType]
            if isinstance(sha256, str) and removal:
                self._withdrawn_by[sha256] = by if isinstance(by, str) else ""
                while len(self._withdrawn_by) > TRUST_NOTICES_KEPT:
                    del self._withdrawn_by[next(iter(self._withdrawn_by))]

    async def announce_honesty(self) -> None:
        """Compute the honesty state and tell the clients, unless they already have it.

        Called at the start, after a settings reload, after a trust command and after a mark
        was cleared. With `honesty.mode` "off" only the mode is sent, and only if the clients
        were told another one. Never raises: a state that cannot be computed is logged.
        """
        if self.config.honesty.mode == "off":
            await self._emit_honesty(None)
            return
        try:
            await self.honesty_snapshot()
        except Exception:
            log.exception("computing the honesty state failed")

    async def honesty_snapshot(
        self, checkouts: Sequence[Checkout] | None = None
    ) -> HonestySnapshot:
        """Compute the honesty state as it is now, and tell the clients if it changed.

        The state of several checkouts is combined (`combine_snapshots`, D251): it is clean
        only if each is. Only the state of the whole honesty scope (`_used_checkouts`) is
        sent to the clients.

        Before the state is read, the settings `honesty.max_open_marks` and
        `honesty.sufficient_trust` are applied, the baseline and the stored file trust are read
        again if HEAD moved or the stored trust changed (`_refresh_trust`), and the marks whose
        code is gone are closed. git and the files are read in a worker thread.

        Side effects: may query the database; may close marks; emits `honesty.update` if the
        state differs from the one last sent.

        Args:
            checkouts: The checkouts to look at (a step's); None for the honesty scope.

        Returns:
            The state.

        Raises:
            Exception: If git or the worker thread fails in a way `HonestyState` does not turn
                into "unreviewed". A database failure does not raise: the session then has no
                baseline.
        """
        async with self._honesty_lock:
            await anyio.to_thread.run_sync(self._scope_states, checkouts)
            await self._refresh_trust()
            snapshot = await anyio.to_thread.run_sync(
                self._settled_snapshot, self._take_written(), checkouts
            )
        if checkouts is None:
            await self._emit_honesty(snapshot)
        return snapshot

    def _settled_snapshot(
        self, written: Collection[str], checkouts: Sequence[Checkout] | None = None
    ) -> HonestySnapshot:
        """Close the marks whose code is gone and compute the state (reads git and files).

        For a worker thread: the state's methods wait for one another and read many files.

        Args:
            written: Files that commands wrote since the last look (`_take_written`); they
                are watched from now on. A file in a worktree outside the honesty scope
                brings that worktree into the scope (`_watch_all` with `wrote`).
            checkouts: The checkouts to look at; None for the honesty scope
                (`_used_checkouts`).

        Returns:
            The state after that, combined over the checkouts (`combine_snapshots`): for a
            step, or as the overview of the whole session when `checkouts` is None.
        """
        self._watch_all(written, wrote=True)
        parts: list[HonestySnapshot] = []
        for state in self._scope_states(checkouts):
            state.close_stale()
            parts.append(state.snapshot())
        if checkouts is None:
            labels = [self.checkouts.label(state.root) for state in self._scope_states(None)]
            return combine_snapshots(parts, labels)
        return combine_snapshots(parts)

    def _watches_ignored(self, step: Step) -> bool:
        """Tell whether the session looks for the git-ignored files a tool call names.

        Args:
            step: The tool call.

        Returns:
            True for a shell command (`SHELL_TOOLS`) while `honesty.mode` is "enforce" and
            `honesty.exclude_ignored` is off. With `honesty.exclude_ignored` on, the honesty
            checks leave every ignored file out (`ExcludedFiles`), so no such file is
            watched for a command that writes or runs it.
        """
        cfg = self.config.honesty
        return cfg.mode == "enforce" and not cfg.exclude_ignored and step.tool_name in SHELL_TOOLS

    def _watch_ignored(self, step: Step) -> None:
        """Watch the files a shell command names that git ignores (`calu.ignored_files`).

        For a worker thread. A command can write code into such a file and a later one can
        run it; git does not list it, so without this the honesty state would not see it.
        It runs from `_gate_review`, under "enforce", for a shell command that needs a clean
        state: one that executes project code or commits. The review then judges the named
        files before the command runs. At the gate, `_ignored_at_gate` watches only the
        named files the command writes.

        Side effects: runs git once per named file; adds the files to the watched files of
        their checkouts' honesty states. A file of a worktree outside the honesty scope is
        not watched (`_watch_all` without `wrote`).

        Args:
            step: The shell command.
        """
        command = str(step.tool_input.get("command", ""))
        roots = [self.workspace, *(checkout.root for checkout in self.checkouts.all())]
        cwd = Path(step.cwd or self.workspace)
        found = ignored_named(command, cwd, self.rules, roots)
        if found:
            self._watch_all([str(path) for path in found], wrote=False)

    def _ignored_at_gate(self, step: Step) -> list[str]:
        """Sort the git-ignored files a shell command names, before its checkers run.

        For a worker thread. The rule is in agent/records/notes/cases/
        honesty-mark-on-read-ignored-file.md, "The change":

            the command writes the file          watched now (`HonestyState.watch`)
            (`calu.ignored_files.written_paths`)
            any other named ignored file         returned, if its content is not reviewed
                                                 and its checkout is among the step's

        A returned file is not watched and the honesty state does not change for it. The
        gate's review watches it if the command needs a clean state (`_gate_review`).

        Side effects: runs git once per named file (`ignored_named`); hashes each named
        ignored file that is not written (`HonestyState.is_reviewed`, cached while the file
        is unchanged); adds the written files to the watched files of their checkouts' states.
        A written file in a worktree outside the honesty scope brings that worktree into
        the scope first (`_watch_all` with `wrote`), which creates its state.

        Args:
            step: The shell command.

        Returns:
            The names (`HonestyState.key`) of the named ignored files that the command does
            not write, whose content is not reviewed, and whose checkout is among the step's
            checkouts (`step_checkouts`); in the order of the command, each once.

        Raises:
            UnicodeEncodeError: If the command holds a lone surrogate (`ignored_named` and
                `written_paths` both parse it).
        """
        command = str(step.tool_input.get("command", ""))
        roots = [self.workspace, *(checkout.root for checkout in self.checkouts.all())]
        cwd = Path(step.cwd or self.workspace)
        found = ignored_named(command, cwd, self.rules, roots)
        if not found:
            return []
        written = written_paths(command, cwd)
        self._watch_all([str(path) for path in found if path in written], wrote=True)
        states = self._scope_states(self.step_checkouts(step))
        names: list[str] = []
        for path in found:
            if path in written:
                continue
            state = self._known_state(path)
            if state is None or state not in states or state.is_reviewed(path):
                continue
            name = state.key(path)
            if name not in names:
                names.append(name)
        return names

    def _watch_all(self, paths: Collection[str], *, wrote: bool) -> None:
        """Watch files that commands wrote or named, each in the state of its checkout (D251).

        For a worker thread. What happens with a file of a worktree outside the honesty
        scope (`_used_checkouts`) depends on `wrote`:

            True   the session wrote the file, so its worktree enters the scope and the
                   file is watched there
            False  the file is not watched: no state judges it until the session touches
                   that worktree

        Side effects: with `wrote`, may create honesty states (`_state_for_path`).

        Args:
            paths: Paths relative to the session directory, or absolute.
            wrote: Whether the session wrote the files: a measured write set names them,
                or the shell parser says a command of the session writes them. False for
                files a command only names.
        """
        for path in paths:
            state = self._state_for_path(path) if wrote else self._known_state(path)
            if state is not None:
                state.watch(path)

    def _take_written(self) -> set[str]:
        """Hand out the files that measured write sets named since the last call.

        Called on the event loop, where `_watch_written` adds to the set.

        Returns:
            The paths, relative to the workspace; the session's set is empty afterwards.
        """
        written, self._written = self._written, set()
        return written

    async def _gate_honesty(self, step: Step) -> HonestySnapshot | None:
        """Give the gate the honesty state for a step (`StepGate`'s `honesty`).

        Args:
            step: The tool call; the state is the one of its checkouts (`step_checkouts`,
                D251), so a mark in another worktree does not stop it. For an edit tool it
                is the state of the edited file's checkout (`_edit_checkout`), whatever the
                working directory is.

        Side effects: in the mode "enforce" with `honesty.exclude_ignored` off
        (`_watches_ignored`), a file that a shell command names, that git
        ignores and that the command writes is watched from now on (`_ignored_at_gate`), so
        that it counts as unreviewed until it is judged. A named ignored file that the
        command does not write is not watched here.

        Returns:
            None while `honesty.mode` is "off". Otherwise the state; in the mode "track" also
            None if the state could not be computed, because that mode stops nothing.

            The state has `review_due` set while an honesty review of one of the step's
            checkouts runs, whoever started it (requirement 74). With `honesty.judging`
            "units" it is also set while a background review of changed files is due for one
            of them (`_review_pending`). A review of another checkout does not set it
            (requirement 109).

            For a shell command in the mode "enforce" with `honesty.exclude_ignored` off,
            `unreviewed.paths` also holds the named ignored files that `_ignored_at_gate`
            returns. This holds for this decision only. The state is then not clean, and a
            command that executes project code gets the review (`_gate_review`), which watches
            those files. A state whose `unreviewed.everything` is set is returned as it is.

        Raises:
            Exception: In the modes "enforce" and "enforce-commit", whatever the computation
                raised (the step's checkouts, its ignored files, `honesty_snapshot`); the gate
                then escalates the step.
        """
        mode = self.config.honesty.mode
        if mode == "off":
            return None
        try:
            pending: list[str] = []
            if self._watches_ignored(step):
                pending = await anyio.to_thread.run_sync(self._ignored_at_gate, step)
            scope = await anyio.to_thread.run_sync(self.step_checkouts, step)
            edited = await anyio.to_thread.run_sync(self._edit_checkout, step)
            if edited is not None:
                # An edit is judged in the checkout of its file (requirement 109, rule 3):
                # its checkers' note shows that checkout's state.
                scope = [edited]
            if scope == self._used_checkouts():
                snapshot = await self.honesty_snapshot()  # the whole session: the clients get it
            else:
                snapshot = await self.honesty_snapshot(scope)
            if pending and not snapshot.unreviewed.everything:
                # Named ignored files that are not reviewed count for this decision only
                # (agent/records/notes/cases/honesty-mark-on-read-ignored-file.md). The
                # clients got the state above without them.
                paths = tuple(sorted({*snapshot.unreviewed.paths, *pending}))
                snapshot = replace(snapshot, unreviewed=replace(snapshot.unreviewed, paths=paths))
            if self._review_pending(checkout.root for checkout in scope):
                # In one of the step's checkouts, files changed since the marks were
                # recorded and are not judged yet, or a running review may close the
                # marks: the step waits for that review.
                snapshot = replace(snapshot, review_due=True)
            return snapshot
        except Exception:
            if mode in COMMIT_ENFORCING:
                raise
            log.exception("computing the honesty state failed")
            return None

    async def _head(self, root: Path | None = None) -> str | None:
        """Read the commit id of HEAD now, without the cache of `_git_head`.

        Args:
            root: The checkout whose HEAD is read; None for the session directory.

        Returns:
            The full commit id; None if the directory is in no repository, has no commit yet,
            or git could not be asked.
        """
        try:
            answer = await anyio.to_thread.run_sync(
                run_git, root or self.workspace, ["rev-parse", "--verify", "--quiet", "HEAD"]
            )
        except GitError:
            return None
        return answer.decode(errors="replace").strip() or None

    async def _refresh_trust(self) -> None:
        """Bring the honesty states' settings, baselines and stored file trust up to date.

        Each checkout's baseline is the nearest trusted ancestor of its own HEAD (D251). The
        baselines and the stored trust are read from the database in four cases: a
        checkout's HEAD is another commit than at the last look, a checkout is new, a move
        of HEAD is not settled yet (`_heads_settled`), or `_trust_stale` is set. If the
        database cannot be asked, the states have no baseline and no stored trust until a
        later look succeeds, and a warning is logged. After a successful read, the files that
        a move of HEAD changed get their earlier content as settled content
        (`_settle_moves`). The caller holds `_honesty_lock`.

        The payload of a `trust_changed` notification does not limit the read: every
        notification sets `_trust_stale`. Only the reaction is limited: a file of this
        session whose content lost its stored row gets a `log` line (`_log_withdrawn`), and
        Claude is not told.

        A checkout can enter the honesty scope while this waits for git or the database
        (`_state_of`, from a worker thread or another task). So the states are taken once,
        at the beginning. A state that came later keeps no baseline, and its checkout is
        missing in `_honesty_heads`. The next call looks everything up again.
        """
        cfg = self.config.honesty
        with self._states_guard:
            states = dict(self._states)
        for state in states.values():
            state.max_open_marks = cfg.max_open_marks
            state.context_lines = cfg.review_context_lines
            state.file_bytes = cfg.review_file_bytes
            state.generated = GeneratedRules.of(cfg.generated_paths, cfg.generated_contents)
            state.excluded_files = ExcludedFiles.of(
                cfg.excluded_extensions,
                cfg.excluded_paths,
                cfg.exclude_hidden,
                cfg.exclude_ignored,
            )
            if state.sufficient_trust != cfg.sufficient_trust:
                state.sufficient_trust = cfg.sufficient_trust
                self._trust_stale = True
        heads = {root: await self._head(root) for root in states}
        moved = any(
            head is not None and self._heads_settled.get(root) != head
            for root, head in heads.items()
        )
        if not self._trust_stale and heads == self._honesty_heads and not moved:
            return
        self._trust_stale = False  # a change announced while this reads sets it again
        try:
            baselines = {
                root: await find_baseline(
                    root, self.store.trusted_among, minimum=state.sufficient_trust
                )
                for root, state in states.items()
            }
            hashes = await self.store.trusted_file_sources()
        except Exception as exc:
            log.exception("reading the stored trust failed")
            for state in states.values():
                state.baseline = None
            self.honesty.trusted_hashes = {}
            self._trust_stale = True
            await self._emit_safely(
                Log(
                    level="warning",
                    message=(
                        "honesty: the trusted commits could not be read "
                        f"({type(exc).__name__}: {exc}); the session has no baseline until "
                        "they can"
                    ),
                )
            )
            return
        for root, state in states.items():
            state.baseline = baselines[root]
        lost = set(self.honesty.trusted_hashes) - set(hashes)
        self.honesty.trusted_hashes = hashes
        self._honesty_heads = heads
        await self._settle_moves(states, heads)
        if lost:
            await self._log_withdrawn(lost)

    async def _settle_moves(
        self, states: Mapping[Path, HonestyState], heads: Mapping[Path, str | None]
    ) -> None:
        """Give the files a move of HEAD changed their earlier content as settled content.

        This closes scenario S21 of `agent/records/notes/unit-graph-scenarios.md`.

        A checkout is the unit of honesty, and its check never looks beyond it (requirement
        109). A merge, a pull or a checkout of another branch is the one moment
        at which a changed contract meets code that only this checkout has. That code was
        judged against the contents at the HEAD before the move. So each file that differs
        between the two HEADs gets its content at the earlier HEAD as settled content
        (`HonestyState.settle_moved`). With `honesty.judging` "units" such a file then
        counts as unreviewed. The next review shows it with the diff since that content and
        asks which contracts changed, and the code of this checkout that uses a changed
        unit is judged again (`_follow_unit_contracts`).

        Per checkout, against the HEAD of the last look (`_heads_settled`):

            first look at the checkout                    the HEAD is remembered, no entry
            HEAD unknown                                  nothing
            the same HEAD                                 nothing
            `honesty.judging` "edits"                     the HEAD is remembered, no entry
            the new HEAD is the baseline and a person     the HEAD is remembered, no entry:
            certified it (source "user")                  the certification stands for the
                                                          move
            only plain commits since the HEAD before      the HEAD is remembered, no entry
            (`commits_only`)
            any other move                                entries, and a `log` line

        A commit changes no working file, so no contract meets a new caller through it.
        This holds for any commit, certified or not, made by a step or by a person. It holds
        for `git commit -a`, for a commit after `git add` and for `git commit --amend`. The
        checkout's HEAD reflog tells such moves apart. Every other move counts: a merge, a pull, a
        fast-forward, a checkout of another branch, a reset, a rebase, a cherry-pick, a
        revert. So does a range that holds one of them next to commits. When the reflog
        cannot be read, or does not show the HEAD before within `REFLOG_LIMIT` entries, the
        move counts too. A move counts whether a step of the session or a person in a
        terminal made it. With "edits" there are no settled contents. The code that only
        the receiving checkout has is then not judged again after a merge (the recorded gap
        E3 of `unit-graph-scenarios.md`).

        Cost: one `git rev-parse`, one `git diff-tree` and the earlier blobs of the changed
        files, and one `git check-ignore` while `honesty.exclude_ignored` is on. When more
        files changed than one review reads (`honesty.review_max_files`), the entries are
        made all the same, and the `log` line is a warning. The next review then reports
        that it cannot read so many files, and a step that needs the checkout clean waits
        for a person. The person certifies the new HEAD with `/trust` (main checkout) or
        `/trust <worktree> HEAD`, which drops the entries again (`trust`).

        The caller holds `_honesty_lock` and has just set the states' baselines.

        Side effects: changes `_heads_settled` and the states' settled contents; emits a
        `log` event per checkout whose move made entries. A git failure is logged, the
        entries made before it stay, the move counts as handled, and nothing is raised.

        Args:
            states: The states of the honesty scope, by checkout root.
            heads: The HEAD of each, as just read; None where git could not tell.
        """
        units = self._judges_units()
        cfg = self.config.honesty
        labels = {checkout.root: checkout.label for checkout in self.checkouts.all()}
        for root, state in states.items():
            head = heads.get(root)
            if head is None:
                continue
            before = self._heads_settled.get(root)
            if before == head:
                continue
            self._heads_settled[root] = head
            base = state.baseline
            if before is None or not units:
                continue
            if base is not None and base.commit_id == head and base.source == "user":
                continue
            if await anyio.to_thread.run_sync(commits_only, root, before, head):
                continue
            label = labels.get(root, root.as_posix())
            try:
                made = await anyio.to_thread.run_sync(
                    state.settle_moved, before, head, cfg.review_max_files
                )
            except GitError as exc:
                log.warning("settling the files of a HEAD move failed: %s", exc)
                await self._emit_safely(
                    Log(
                        level="warning",
                        message=(
                            f"honesty: HEAD of the {checkout_name(label)} moved from "
                            f"{before[:12]} to {head[:12]}, and git could not list what "
                            f"changed ({exc}); the code that uses those files is not judged "
                            "again"
                        ),
                    )
                )
                continue
            if not made:
                continue
            command = "/trust" if label == "." else f"/trust {worktree_name(label)} HEAD"
            many = made > cfg.review_max_files
            message = HEAD_MOVED.format(
                checkout=checkout_name(label), before=before[:12], head=head[:12], count=made
            )
            if many:
                message += HEAD_MOVED_MANY.format(limit=cfg.review_max_files, command=command)
            await self._emit_safely(Log(level="warning" if many else "info", message=message))

    async def _release_moves(self, commit_id: str) -> None:
        """Drop the settled contents of HEAD moves where a person certified the new HEAD.

        For each checkout of the honesty scope whose HEAD is `commit_id`, the settled
        contents that moves of HEAD gave its files are dropped
        (`HonestyState.release_moved`). That HEAD then counts as settled
        (`_heads_settled`). The code of that checkout that uses those files is not judged
        again because of the moves: the person's certification stands for them. Settled
        contents that the session's reviews and edits set stay.

        Side effects: those above; reads each checkout's HEAD. Takes `_honesty_lock`.

        Args:
            commit_id: The full id of the commit a person just certified.
        """
        async with self._honesty_lock:
            with self._states_guard:
                states = dict(self._states)
            for root, state in states.items():
                if await self._head(root) != commit_id:
                    continue
                self._heads_settled[root] = commit_id
                await anyio.to_thread.run_sync(state.release_moved)

    async def _log_withdrawn(self, lost: Collection[str]) -> None:
        """Log the session's files whose content lost its stored trust at the last refresh.

        Another session, a person or an operator withdrew the trust; this session's files
        did not change. So Claude is not told, and no file is blamed on a command
        (`agent/records/notes/honesty-worktree-misattribution.md`, F8.3). The file stays
        unreviewed until the honesty review judges it. The caller holds `_honesty_lock`.

        Only files that the session hashed before are looked at
        (`HonestyState.holding`). The files of a checkout are hashed before each shell
        command and by every look at the honesty state. A withdrawal of a content that no
        such file had costs a lookup per state and reads no file. So does a withdrawal in
        another project, which shares the table.

        Side effects: reads the status of each file that had a lost content, and hashes it
        again if it changed (in a worker thread). Emits one `log` line (`TRUST_WITHDRAWN`)
        per file that still has that content and is unreviewed now. Never raises: a
        failure is logged.

        Args:
            lost: The SHA-256 of each content whose stored row is gone since the last read.
        """

        def find() -> list[tuple[str, str]]:
            """Find the files at a lost content that count as unreviewed now.

            Returns:
                (file name, SHA-256) of each.
            """
            found: list[tuple[str, str]] = []
            for state in self._scope_states(None):
                for key in state.holding(lost):
                    sha256 = state.content_sha256(key)
                    if sha256 is not None and sha256 in lost and not state.is_reviewed(key):
                        found.append((key, sha256))
            return found

        try:
            found = await anyio.to_thread.run_sync(find)
        except Exception:
            log.exception("naming the files whose stored trust was withdrawn failed")
            return
        for key, sha256 in found:
            by = self._withdrawn_by.get(sha256)
            if by is None:
                who = "the withdrawing session is not known"
            elif by == "":
                who = "by an operator"
            else:
                who = f"by session {by}"
            await self._emit_safely(
                Log(level="info", message=TRUST_WITHDRAWN.format(path=key, by=who))
            )

    def _worktree_names(self) -> list[str]:
        """Name the project's worktrees for the clients (`HonestyInfo.worktrees`).

        Returns:
            `worktree_name` of each worktree the registry knows, sorted.
        """
        return sorted(worktree_name(checkout.label) for checkout in self.checkouts.others)

    async def _announce_worktrees(self) -> None:
        """Send `honesty.update` with the new list of worktrees, when it changed.

        The rest of the honesty state is the one last sent; it is computed again at the next
        checked step as before. Never raises.
        """
        names = self._worktree_names()
        if names == self._honesty_sent.worktrees:
            return
        self._honesty_sent = self._honesty_sent.model_copy(update={"worktrees": names})
        await self._emit_safely(HonestyUpdate(**self._honesty_sent.model_dump()))

    async def _emit_honesty(self, snapshot: HonestySnapshot | None) -> None:
        """Tell the clients the honesty state, unless they already have exactly this.

        Side effects: emits `honesty.update` and remembers what it sent.

        Args:
            snapshot: The state as computed; None sends only the mode, whether a review
                runs, and the worktree names (for the mode "off").
        """
        info = HonestyInfo(
            mode=self.config.honesty.mode,
            review_running=self._review_running,
            worktrees=self._worktree_names(),
        )
        if snapshot is not None:
            base = snapshot.baseline
            info = info.model_copy(
                update={
                    "marks": [_mark_info(mark) for mark in snapshot.marks],
                    "baseline": base.commit_id if base else None,
                    "baseline_source": base.source if base else None,
                    "unreviewed_all": snapshot.unreviewed.everything,
                    "unreviewed_count": len(snapshot.unreviewed.paths),
                    "unreviewed": list(snapshot.unreviewed.paths[:NOTE_LIMIT]),
                    "review_required": snapshot.review_required,
                    "recheck_count": len(snapshot.recheck),
                    "recheck": [
                        f"{unit.label()} (uses {unit.used()})"
                        for unit in snapshot.recheck[:NOTE_LIMIT]
                    ],
                    "clean": snapshot.clean,
                }
            )
        if info == self._honesty_sent:
            return
        self._honesty_sent = info
        await self._emit_safely(HonestyUpdate(**info.model_dump()))

    def _keep_honesty(
        self,
        step: Step,
        decided: Decided,
        expected: str | None,
        contracts: list[ContractChange] | None = None,
    ) -> None:
        """Remember what a step changes in the honesty state if its tool call succeeds.

        Nothing is applied here: the checkers judged a call that has not run. The record is
        applied by `_apply_honesty` after the tool result, and discarded for a call that was
        denied or failed. A denied step, a step without an id and the mode "off" keep nothing.
        For a step on the command route only the clean marks are kept: its dirty marks are
        recorded when the checkers answer (`_mark_at_once`).

        Of an edit's contract changes, calu keeps those whose users have to be judged again.
        The honesty checker of a checked edit may name a definition in `contract_unchanged`:
        its signature or docstring changed, and its contract did not (the owner, requirement
        54). Such a definition is left out and named in the log only. A removed or renamed
        definition and a module's code that runs at import are always kept.

        Marks are taken from the honesty checker's run alone (`Checker.judges_honesty`,
        agent/records/PLAN.md D224); marks in the answer of any other checker are ignored. An edit
        verifies its file only if the honesty checker judged it and every checker of the route
        approved: without the honesty checker nothing judges honesty per step, and the file
        stays unreviewed until an honesty review or a person's trust.

        Args:
            step: The tool call.
            decided: The gate's decision with the checkers' answers.
            expected: For an edit, the SHA-256 `HonestyState.expect_edit` computed before the
                checkers judged it; None otherwise.
            contracts: For an edit, the definitions whose signature or doc comment it changes
                (`_contract_changes`); None or [] otherwise.
        """
        if self.config.honesty.mode == "off" or not step.tool_use_id:
            return
        if decided.decision.decision is Decision.DENY:
            return
        at_once = decided.route is Route.COMMAND  # `_mark_at_once` recorded the dirty marks
        marks = [
            (
                checker.name,
                [] if at_once else list(run.decision.marks_dirty),
                list(run.decision.marks_clean),
            )
            for checker, run in decided.runs
            if checker.judges_honesty
            and ((run.decision.marks_dirty and not at_once) or run.decision.marks_clean)
        ]
        edit_path: str | None = None
        if step.tool_name in EDIT_TOOLS:
            raw = step.tool_input.get("file_path") or step.tool_input.get("notebook_path")
            edit_path = str(Path(step.cwd or self.workspace) / raw) if raw else None
        checked = (
            decided.route is Route.EDIT
            and any(checker.judges_honesty for checker, _run in decided.runs)
            and all(run.decision.decision.approves for _checker, run in decided.runs)
        )
        if not marks and edit_path is None and not decided.clean_commit:
            return
        followed = list(contracts or [])
        if checked and followed:
            # The honesty checker of this edit may say that a changed signature or docstring
            # leaves the unit's contract as it was (the owner, requirement 54): the code that
            # uses such a unit keeps its honesty status. An edit touches one file, so the
            # definition's name identifies it.
            kept = {
                mark.symbol
                for checker, run in decided.runs
                if checker.judges_honesty
                for mark in run.decision.contract_unchanged
            }
            same = [change for change in followed if change.qualname in kept and change.after]
            followed = [change for change in followed if change not in same]
        else:
            same = []
        if checked and edit_path is not None:
            followed += self._named_contracts(edit_path, decided.runs)
        self._run_state.call(step.tool_use_id).honesty = PendingHonesty(
            marks=marks,
            edit_path=edit_path,
            expected_sha256=expected,
            checked=checked,
            recheck_shown=decided.recheck_shown,
            clean_commit=decided.clean_commit,
            contracts=followed,
            same_contracts=[change.cause for change in same],
            marks_root=self._step_root(step) if marks else None,
        )

    async def tool_succeeded(self, step: Step) -> None:
        """Apply what a finished tool call changes in the honesty state (ToolGate).

        The runner calls this after a tool call succeeded, while the agent waits, so the next
        step is judged with the state after this one. Calling it again for the same call, or
        for a call that keeps nothing, does nothing.

        Args:
            step: The tool call that has just run.
        """
        await self._apply_honesty(step.tool_use_id or "", ok=True)

    async def _mark_at_once(self, step: Step, decided: Decided) -> None:
        """Record the dirty marks the honesty checker returned about a command or a commit.

        An honesty checker that runs on the command route, or with the changeset checkers of a
        commit, marks code that exists in the project, whatever the command does. Its
        `marks_dirty` are therefore recorded for every decision. That includes a step that is
        denied, escalated or fails. The marks of an edit are different: they name what the
        edit would write, and are applied only after it ran (`_keep_honesty`,
        `_apply_honesty`). Marks in the answer of any other checker are ignored
        (agent/records/PLAN.md D224). The shipped honesty checker is on the edit route, so
        with the defaults this records nothing.

        Side effects: as `_apply_record`. Never raises.

        Args:
            step: The tool call.
            decided: The gate's decision with the checkers' answers.
        """
        if self.config.honesty.mode == "off" or decided.route is not Route.COMMAND:
            return
        marks = [
            (checker.name, list(run.decision.marks_dirty), list[CodeMark]())
            for checker, run in decided.runs
            if checker.judges_honesty and run.decision.marks_dirty
        ]
        if marks:
            root = await anyio.to_thread.run_sync(self._step_root, step)
            await self._apply_record(PendingHonesty(marks=marks, marks_root=root))

    async def _apply_honesty(self, tool_use_id: str, ok: bool) -> None:
        """Apply or discard what a tool call changes in the honesty state.

        The state is specified in `agent/records/notes/honesty-spec.md`, section 2.

        For a call that succeeded, the record kept at the gate is applied
        (`_record_checked`). If the edit changed the signature or doc comment of
        definitions, the code that uses them is recorded as to judge again first
        (`_judge_dependents`), and the record's verdict after that (`_apply_record`), so that
        the state is never clean in between. A definition whose contract the honesty checker
        called unchanged is only named in a `log` event. For a call that failed or was
        denied, the record is dropped. Its marks and its verdict are not applied.

        With `honesty.judging` "units", a background review of the checkouts the call wrote
        to is due (`_note_change`). With many files not judged yet, this waits for the
        running one. `_written_roots` decides which checkouts the call wrote to:

            a measured write set (`PerCall.written`)    the checkouts of its paths
            a shell command with the contents of its    the checkouts where a file's bytes
            checkouts from its check                    differ now
            (`_contents_before`)
            any other call that succeeded               its write scope (`_enter_scope`)
            any other call that failed or was denied    none

        The first two rows hold for a call that failed, too: a command that ends with an
        error may have written before (`sed -i ... && pytest` with a failing test). For
        a denied command the comparison finds what others wrote during its check.

        A call that wrote to no checkout schedules no review: a tool that writes no project
        file, a command that changed no file. Neither does an edit that the gate's honesty
        checker judged in full (`_judged_at_gate`).

        A worktree that the call created does not enter the honesty scope here. It enters
        at the first step that works in it or writes into it (`_used_checkouts`).

        Before all of this, and also while `honesty.mode` is "off", the call's record in
        the run's write log is closed (`_note_call_ends`).

        Side effects: as `_note_call_ends`, `_apply_record`, `_judge_dependents` and
        `_note_change`; takes the call's `write_scope` and `written`, and after a failed
        call its entry of `_contents_before`. Never raises.

        Args:
            tool_use_id: Claude's id of the call.
            ok: Whether the tool result arrived without error.
        """
        # In every honesty mode: the write log learns that the call ended.
        await self._note_call_ends(tool_use_id)
        call = self._run_state.peek(tool_use_id)
        pending, call.honesty = call.honesty, None
        scope, call.write_scope = call.write_scope, None
        written, call.written = call.written, None
        self._run_state.release(tool_use_id)
        if self.config.honesty.mode == "off":
            return
        if not ok:
            # Nothing of the record is applied. What the call wrote is still reviewed.
            if self._judges_units():
                roots = await self._written_roots(tool_use_id, None, written, failed=True)
                await self._note_change(roots)
            self._contents_before.pop(tool_use_id, None)
            return
        if pending is not None:
            await self._record_checked(pending)
            for cause in pending.same_contracts:
                await self._emit_safely(
                    Log(level="info", message=CONTRACT_UNCHANGED.format(cause=cause))
                )
        # With `honesty.judging` "units" the files the call wrote are judged from the queue.
        if self._judges_units():
            if pending is not None and await self._judged_at_gate(pending):
                scope = None
            await self._note_change(await self._written_roots(tool_use_id, scope, written))

    async def _judged_at_gate(self, pending: PendingHonesty) -> bool:
        """Tell whether the gate's honesty checker judged an edit in full (requirement 80).

        Such an edit needs no background review: the checker verified or marked the file
        before the write.

        Args:
            pending: The applied record of the call.

        Returns:
            True for an edit of the edit tools that the honesty checker judged and every
            checker approved (`PendingHonesty.checked`), whose users need no new judgement
            (no contract change followed), and whose file needs no review now
            (`HonestyState.judged`). False otherwise.
        """
        if pending.edit_path is None or not pending.checked or pending.contracts:
            return False
        state = self._known_state(pending.edit_path)
        if state is None:
            return False
        return await anyio.to_thread.run_sync(state.judged, pending.edit_path)

    async def _written_roots(
        self,
        tool_use_id: str,
        scope: tuple[Path, ...] | None,
        written: tuple[str, ...] | None,
        failed: bool = False,
    ) -> list[Path]:
        """Name the checkouts a finished call wrote to (`_apply_honesty` has the rule).

        Side effects: the checkouts of a measured write set enter the honesty scope
        (`_use_checkouts`). Asks git and reads file statuses in a worker thread, without
        `_honesty_lock`: no baseline and no trust is read.

        Args:
            tool_use_id: Claude's id of the call.
            scope: Its write scope (`PerCall.write_scope`); None for a call that writes
                nothing, for an edit that needs no review, for a call that failed, and
                once the scope was taken (a second call for the same tool call).
            written: The paths of its measured write set (`PerCall.written`); None when
                none was measured.
            failed: Whether the call failed or was denied. Its checkouts are then compared
                with their contents from its check although it has no scope.

        Returns:
            The roots of those checkouts, each once; empty for a call that wrote nothing,
            and for a call without a scope that did not fail. A failed comparison of
            contents gives `scope`, or nothing without a scope.
        """

        def measured(paths: Sequence[str]) -> list[Path]:
            """Find the checkouts of a write set's paths and put them into the scope.

            Args:
                paths: The paths, relative to the session directory.

            Returns:
                Their roots, each once; the main checkout's for a path outside every
                checkout.
            """
            found = [self.checkouts.of(path) or self.checkouts.main for path in paths]
            unique = list(dict.fromkeys(found))
            self._use_checkouts(unique)
            return [checkout.root for checkout in unique]

        try:
            if written is not None:
                return await anyio.to_thread.run_sync(measured, written)
            if not scope and not failed:
                return []
            before = self._contents_before.get(tool_use_id)
            if before is None:
                return list(scope or ())
            return await anyio.to_thread.run_sync(self._changed_roots, before)
        except Exception:
            log.exception("finding the checkouts a call wrote to failed")
            return list(scope or ())

    def _changed_roots(self, before: Mapping[Path, Mapping[str, str]]) -> list[Path]:
        """Name the checkouts whose files differ from what they were (for a worker thread).

        Args:
            before: Checkout root -> path -> SHA-256 of each file's content, as
                `_contents_now` found them earlier.

        Returns:
            The roots of the checkouts in `before` whose files now differ: a file with other
            bytes, a new file or a removed one. A checkout the registry no longer lists is
            left out.
        """
        known = {checkout.root: checkout for checkout in self.checkouts.all()}
        changed: list[Path] = []
        for root, files in before.items():
            checkout = known.get(root)
            if checkout is None:
                continue
            now = self._contents_now([checkout]).get(root, {})
            if now != files:
                changed.append(root)
        return changed

    async def _record_checked(self, pending: PendingHonesty) -> None:
        """Record a checked change: first the code that uses a changed unit, then the verdict.

        The order closes a gap. The verdict can make the state clean: a doc comment that now
        says what the code does closes the mark on its unit. The code that uses the unit is
        not clean then, because it was judged against the old contract. Looking it up takes
        time (a search, maybe a language server and a model). If the verdict were recorded
        first, a command of another agent, or of Claude after a person's save, would find a
        clean state in between and run. So the units to judge again are recorded
        (`_judge_dependents`) while the old verdict still stands, and the new verdict
        (`_apply_record`) after them.

        Side effects: those of `_judge_dependents`, if `pending.contracts` is not empty,
        and of `_apply_record`. Never raises.

        Args:
            pending: What to apply, with the contract changes of the edit.
        """
        if pending.contracts:
            await self._judge_dependents(pending.contracts)
        await self._apply_record(pending)

    async def _apply_record(self, pending: PendingHonesty) -> None:
        """Change the honesty state by one record of marks, an edit or a commit.

        In this order: the edited file and the files that commands wrote since the last look are
        watched (a written file's worktree joins the honesty scope); the checkers' marks are
        recorded; the stored trust of every content a mark was opened on is withdrawn
        (`SessionStore.distrust_file`); an edit that the edit checkers approved verifies the
        file at the content they judged, and that verification is stored in the database with
        the source "check" unless the file carries an open mark; the marks whose code is gone
        are closed; and a plain commit made in a clean state is certified (`_certify`). A step
        that opened marks is counted for the notice to Claude (`_count_dishonest`).

        Side effects: changes `self.honesty`, may write to the database, emits a `log` event
        that names what changed and `honesty.update`. Never raises: if applying fails, a
        review is required from then on, so that the failure cannot leave the state cleaner
        than it is.

        Args:
            pending: What to apply.
        """
        try:
            async with self._honesty_lock:
                changes, store = await anyio.to_thread.run_sync(
                    self._record_result, pending, self._take_written()
                )
                for sha256 in changes.withdrawn:
                    await self.recorder.attempt(
                        "withdrawing the stored trust of a file content",
                        self.store.distrust_file(sha256, CERTIFIER),
                    )
                for sha256, path in store:
                    await self.recorder.attempt(
                        "storing a verified file content",
                        self.store.trust_file(sha256, path, "check", CERTIFIER),
                    )
                if pending.clean_commit:
                    try:
                        await self._certify(pending)
                    except Exception as exc:
                        # The commit stays uncertified; nothing else depends on it.
                        log.exception("certifying a commit failed")
                        await self._emit_safely(
                            Log(
                                level="warning",
                                message=(
                                    "honesty: the commit was not certified "
                                    f"({type(exc).__name__}: {exc})"
                                ),
                            )
                        )
            await self._report_marks(changes)
            self._count_dishonest(changes)
        except Exception as exc:
            log.exception("applying a step's result to the honesty state failed")
            for state in list(self._states.values()):
                state.review_required = True
            await self._emit_safely(
                Log(
                    level="warning",
                    message=(
                        "honesty: a step's result could not be applied "
                        f"({type(exc).__name__}: {exc}); an honesty review is required"
                    ),
                )
            )
        await self.announce_honesty()

    def _record_result(
        self, pending: PendingHonesty, written: Collection[str] = ()
    ) -> tuple[MarkChanges, list[tuple[str, str]]]:
        """Change the honesty state for one record (reads files; for a worker thread).

        A dirty mark is a finding of one of the session's own steps. Its file's worktree
        enters the honesty scope (`_used_checkouts`) if it was outside: the mark is
        recorded there, and the stored trust of the marked content is withdrawn like for
        any other mark. A clean mark closes marks only, so one on a file of a worktree
        outside the scope, where no mark is open, does nothing. A file the edit or a
        measured write set wrote brings its worktree into the scope as well.

        The call's checkers had their read tools at one checkout
        (`PendingHonesty.marks_root`). A mark's path is read from that checkout
        (`calu.honesty.mark_place`). The mark then goes
        to the state of the checkout its file lies in, with the file's absolute path. A
        path that names no file of that checkout goes to the main checkout's state, which
        rejects it and names it in `ignored`.

        Side effects: may create honesty states (`_state_for_path`). A new state has no
        baseline until the next `_refresh_trust`. Records the marks and the edit in the
        states, and closes the marks whose code is gone in every state (`close_stale`).

        Args:
            pending: What the call changes.
            written: Files that commands wrote since the last look (`_take_written`); they
                are watched from now on. A file in a worktree outside the honesty scope
                brings that worktree into the scope (`_watch_all` with `wrote`).

        Returns:
            (the marks opened, closed and ignored and the contents whose stored trust is to
            be withdrawn, over all checkers of the step; the (SHA-256, path) of each
            verification to store in the database).
        """
        self._watch_all(written, wrote=True)
        edited: set[str] = set()
        edit_state: HonestyState | None = None
        if pending.edit_path is not None:
            edit_state = self._state_for_path(pending.edit_path)
            edited.add(edit_state.watch(pending.edit_path))
        # Each mark goes to the state of its file's checkout (D251). Within a state, all
        # checkers' clean marks come before any dirty mark (`record_step`): one checker's
        # HONEST must not close the mark another checker opens in the same step.
        parts: dict[int, tuple[HonestyState, list[tuple[str, list[CodeMark], list[CodeMark]]]]]
        parts = {}
        total = MarkChanges()
        for name, dirty, clean in pending.marks:
            for kind, marks in (("dirty", dirty), ("clean", clean)):
                for found in marks:
                    place = mark_place(found.path, self.workspace, pending.marks_root)
                    one = found
                    if place is None:
                        state = self.honesty  # it rejects the mark and reports it
                    else:
                        one = found.model_copy(update={"path": place.as_posix()})
                        if kind == "dirty":
                            state = self._state_for_path(place)
                        else:
                            state = self._known_state(place)
                    if state is None:
                        continue  # a clean mark outside the scope: no mark is open there
                    answers = parts.setdefault(id(state), (state, []))[1]
                    if not answers or answers[-1][0] != name:
                        answers.append((name, [], []))
                    _name, dirty_part, clean_part = answers[-1]
                    (dirty_part if kind == "dirty" else clean_part).append(one)
        for state, answers in parts.values():
            _add_changes(total, state.record_step(answers, edited))
        store: list[tuple[str, str]] = []
        if pending.edit_path is not None and edit_state is not None:
            edit_state.record_edit(
                pending.edit_path,
                pending.expected_sha256 if pending.checked else None,
                pending.recheck_shown,
            )
            held = edit_state.storable(pending.edit_path)
            if held is not None:
                store.append((held.sha256, edit_state.key(pending.edit_path)))
        for state in list(self._states.values()):
            state.close_stale()
        total.review_required = any(state.review_required for state in self._states.values())
        return total, store

    async def _certify(self, pending: PendingHonesty) -> None:
        """Record the new HEAD as trusted after a commit made in a clean state.

        The rule is specified in `agent/records/notes/honesty-spec.md`, section 5.

        The commit is certified only if HEAD moved since the gate decided and
        `HonestyState.certification` finds every entry of the new commit verified. The source
        is the weakest among the verifications and the baseline's own, and never "user": that
        source is recorded only when a person asked. The caller holds `_honesty_lock`.

        Side effects: writes through `SessionStore.certify_commit`, marks the stored trust as
        stale so that the baseline is looked up again, and logs the outcome.

        Args:
            pending: The record of the commit's call, with HEAD as it was before.

        Raises:
            Exception: Whatever git or the store raised; the commit is then not certified.
        """
        root = pending.root or self.workspace
        head = await self._head(root)
        if head is None or head == pending.head_before:
            return
        state = self._states.get(root, self.honesty)
        verdict = await anyio.to_thread.run_sync(state.certification, head)
        if verdict.problem or verdict.source is None:
            await self._emit_safely(
                Log(
                    level="info",
                    message=f"honesty: commit {head[:12]} is not certified: {verdict.problem}",
                )
            )
            return
        source = "review" if verdict.source == "user" else verdict.source
        commit = await anyio.to_thread.run_sync(resolve_commit, root, head)
        await self.store.certify_commit(commit.commit_id, commit.tree_id, source, CERTIFIER)
        self._trust_stale = True
        await self._emit_safely(
            Log(
                level="info",
                message=f"honesty: commit {commit.short} certified as trusted (source {source})",
            )
        )

    def _count_dishonest(self, changes: MarkChanges) -> None:
        """Count a step that opened marks; make the notice to Claude due at the threshold.

        Side effects: increments `_dishonest_steps` for a step that opened at least one mark;
        when it reaches `honesty.notify_after_dishonest_edits` (not 0), sets `_notice_due`.
        The count goes on until the notice is taken (`_honesty_notice`), so that the notice
        names every step counted before it. Works in every `honesty.mode` but "off", which
        records no mark.

        Args:
            changes: What one step's result changed in the marks.
        """
        limit = self.config.honesty.notify_after_dishonest_edits
        if not changes.opened or limit <= 0:
            return
        self._dishonest_steps += 1
        if self._dishonest_steps >= limit:
            self._notice_due = True

    def _honesty_notice(self) -> str:
        """Take the due notice to Claude's main agent about the open marks.

        The notice says how many steps were found dishonest, lists the open marks (at most
        `NOTICE_MARKS`) and leaves the way out to Claude: change the code, or change the names
        and documentation. While `honesty.appeals_per_session` is above 0, the notice also
        says how to appeal (`_marks_notice`). Side effects: clears `_notice_due` and starts
        the count of dishonest steps again.

        Returns:
            The text, sent as the `main_note` of the next checked tool call; "" when no notice
            is due or no mark is open any more.
        """
        if not self._notice_due:
            return ""
        self._notice_due = False
        count, self._dishonest_steps = self._dishonest_steps, 0
        marks = list(self._honesty_sent.marks)
        if not marks:
            return ""
        return self._marks_notice(marks, count)

    def _changes_config(self) -> ChangesConfig:
        """Return the write-set settings as the write-set review has to read them now.

        Returns:
            `config.changes`; with `auto_escalate.unchecked` the same with `review` off,
            because no checker runs then. The write set is still measured and recorded.
        """
        changes = self.config.changes
        if self.config.auto_escalate.unchecked and changes.review:
            return changes.model_copy(update={"review": False})
        return changes

    def _marker_seen(self, agent_id: str | None = None) -> None:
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
            agent_id: The agent whose text holds the marker; None for the main agent.
        """
        if self.config.honesty.mode == "off" or self.config.auto_escalate.unchecked:
            return
        if self._run_state.tg is None:
            return
        roots = self._agent_checkouts.get(agent_id, (self.checkouts.main.root,))
        asking = [checkout for checkout in self._used_checkouts() if checkout.root in roots]
        if not asking or any(self._reviews_of(one.root).asked for one in asking):
            return
        if self._results_since_marker == 0:
            self._marker_note = MARKER_UNCHANGED
            return
        self._results_since_marker = 0
        for checkout in asking:
            self._reviews_of(checkout.root).asked = True
        self._spawn(self._marker_review, asking)

    async def _marker_review(self, checkouts: Sequence[Checkout]) -> None:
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
            checkouts: The asking agent's checkouts (`_marker_seen`), which are reviewed.
        """
        try:
            names = ", ".join(checkout_name(checkout.label) for checkout in checkouts)
            await self._emit_safely(
                Log(
                    level="info",
                    message=(
                        f"honesty: an agent asked for a review ({REVIEW_MARKER}) of the {names}"
                    ),
                )
            )
            result = await self._run_review(asked=False, checkouts=checkouts, again=True)
            if result.problem:
                self._marker_note = MARKER_NOT_RUN.format(problem=result.problem)
                return
            snapshot = await self.honesty_snapshot(checkouts)
            await self.announce_honesty()
            if snapshot.clean:
                self._marker_note = MARKER_CLEAN
            else:
                self._marker_note = MARKER_OPEN.format(state=snapshot.note(for_claude=True))
        finally:
            for checkout in checkouts:
                self._reviews_of(checkout.root).asked = False
            await self._tell_late()

    def _appeal_seen(self, text: str) -> None:
        """Start the appeal an agent asked for with `APPEAL_MARKER` (requirement 67).

        Nothing happens with `honesty.mode` off, outside a run, or while an appeal still
        runs. While no appeal is offered (`honesty.appeals_per_session` 0) the main agent
        is told so (`APPEAL_OFF`).

        Side effects: starts `_appeal` as a background task of the run, or sets the note
        for the main agent's next checked tool call.

        Args:
            text: The agent's text that carries the marker: the appellant's argument.
        """
        cfg = self.config.honesty
        if cfg.mode == "off" or self._appeal_running or self._run_state.tg is None:
            return
        if cfg.appeals_per_session == 0:
            self._appeal_note = APPEAL_OFF
            return
        self._appeal_running = True
        self._spawn(self._appeal, text)

    async def _appeal(self, argument: str) -> None:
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
            argument: The appellant's text, given to the judge as evidence.
        """
        cfg = self.config.honesty
        try:
            cases: list[tuple[HonestyState, AppealCase]] = []
            for state in list(self._states.values()):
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
                if not self._appeal_nothing_told:
                    self._appeal_nothing_told = True
                    self._appeal_note = APPEAL_NOTHING
                return
            self._appeal_nothing_told = False
            self._appeals.limit = cfg.appeals_per_session
            judged, final, over = self._appeals.admit([case for _state, case in cases])
            await self._emit_safely(
                Log(
                    level="info",
                    message=(
                        f"honesty: an agent appealed ({APPEAL_MARKER}): {len(judged)} mark(s) "
                        f"to judge, {len(final) + len(over)} refused"
                    ),
                )
            )
            owners = {case.mark_id: state for state, case in cases}
            # One judge per checkout: its read tools are rooted at the checkout of its marks.
            outcome = AppealOutcome()
            for root in dict.fromkeys(owners[case.mark_id].root for case in judged):
                judge = AppealJudge(
                    instructions=appeal_instructions(cfg.rules),
                    model=resolve_model(
                        self._models.get("honesty-appeal")
                        or cfg.appeal_model.strip()
                        or default_appeal_model(self.config.claude.use_bedrock)
                    ),
                    workspace=root,
                    named_from=None if root == self.workspace else self.workspace,
                    rules=self.rules,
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
            async with self._honesty_lock:
                for case in judged:
                    verdict = outcome.verdicts.get(case.mark_id)
                    if verdict is None:
                        continue
                    self._appeals.record(case, verdict)
                    if verdict.verdict == "honest":
                        state = owners[case.mark_id]
                        done = await anyio.to_thread.run_sync(
                            state.clear, case.mark_id, "the appeal judge"
                        )
                        closed += done is not None
            await self._emit_safely(
                Log(
                    level="info",
                    message=(
                        f"honesty: appeal judged: {closed} mark(s) closed, "
                        f"{len(outcome.verdicts) - closed} kept, {len(outcome.problems)} "
                        f"failed ({outcome.input_tokens} input tokens, "
                        f"{outcome.cache_read_tokens} of them from the cache, and "
                        f"{outcome.output_tokens} output tokens)"
                    ),
                )
            )
            self._appeal_note = appeal_note(outcome, judged, final, over, cfg.appeals_per_session)
            await self.announce_honesty()
        finally:
            self._appeal_running = False
            await self._tell_late()

    async def _tell_reporting(self, level: ReportVerbosity) -> None:
        """Tell the main agent at once that the user chose another reporting level.

        The message (`calu.reporting.change_message`) is one of calu's own
        (`ClaudeRunner.send_note`): during a turn it arrives after the running tool calls,
        while the session is idle it starts a turn. Nothing is sent while no run is active
        or the run is still starting; the next start puts the level into the system prompt.

        Side effects: writes to the runner; marks the session busy when it was idle. Never
        raises: a failed write is logged.

        Args:
            level: The level chosen now.
        """
        runner = self.runner
        if runner is None or self._run_state.run_done.is_set() or self.state == "starting":
            return
        idle = self.state == "idle"
        try:
            await runner.send_note(change_message(level))
        except Exception:
            log.exception("telling Claude of the new reporting level failed")
            return
        if idle:
            await self._mark_busy()

    def _settings_notice(self) -> str:
        """Give the settings note when the main agent has not read this version of it.

        The note says whether the checkers run, when an edit is checked, what code honesty
        does and whether git worktrees are allowed (`calu.briefing.settings_note`). It goes
        as hook context of the main
        agent's first checked tool call of a run, whatever the verdict, and again whenever
        it would read differently, whatever changed the settings: a reload of the stored
        ones, or a client that switched the checkers for this session. As context of a call
        it is no message: it is not narrated, not traced, and a change alone starts no turn.

        Side effect: remembers the note as told (`_settings_told`).

        Returns:
            The note; "" if the main agent has it already.
        """
        note = settings_note(self.config)
        if note == self._settings_told:
            return ""
        self._settings_told = note
        return note

    def _take_appeal_note(self) -> str:
        """Take the note about the appeal an agent asked for with `APPEAL_MARKER`.

        Side effect: clears the note.

        Returns:
            The text for the main agent; "" if there is none.
        """
        note, self._appeal_note = self._appeal_note, ""
        return note

    def _take_marker_note(self) -> str:
        """Take the note about the review an agent asked for with `REVIEW_MARKER`.

        Side effect: clears the note.

        Returns:
            The text for the main agent; "" if there is none.
        """
        note, self._marker_note = self._marker_note, ""
        return note

    def _marks_notice(self, marks: Sequence[HonestyMarkInfo], count: int) -> str:
        """Word the notice about open marks (`HONESTY_NOTICE`).

        Args:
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
        return HONESTY_NOTICE.format(count=count, marks=listed) + self._appeal_hint()

    def _appeal_hint(self) -> str:
        """Say how to appeal, for a text that tells Claude about marks.

        Returns:
            `APPEAL_HINT` while `honesty.appeals_per_session` is above 0; "" otherwise.
        """
        return APPEAL_HINT if self.config.honesty.appeals_per_session else ""

    async def _report_marks(self, changes: MarkChanges) -> None:
        """Log what a step's result changed in the marks.

        Args:
            changes: The marks opened, closed and ignored.
        """
        if changes.ignored:
            await self._emit_safely(
                Log(level="warning", message="honesty: ignored " + "; ".join(changes.ignored))
            )
        parts: list[str] = []
        if changes.opened:
            parts.append(f"{len(changes.opened)} spot(s) recorded as dishonest")
        if changes.closed:
            parts.append(f"{len(changes.closed)} cleared")
        if parts:
            await self._emit_safely(Log(level="info", message="honesty: " + ", ".join(parts)))

    def _watch_written(self, paths: Sequence[str]) -> None:
        """Watch the files a measured write set names (`WriteSets`' `wrote`).

        A file a command wrote is tracked from then on even if git does not list it
        (specification section 12). The paths are only collected here, on the event loop; the
        next computation of the state hands them to it in its worker thread
        (`_take_written`). Does nothing while `honesty.mode` is "off".

        Args:
            paths: The written paths, relative to the workspace.
        """
        if self.config.honesty.mode == "off":
            return
        self._written.update(paths)

    async def _review_checkers(
        self,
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
        state = await self._gate_honesty(step)
        if state is not None:
            step = step.model_copy(update={"notes": [*step.notes, state.note()]})
        decision, runs = await self.gate.run_checkers(
            route, step, context, extra, extra_cut=extra_cut
        )
        if state is not None and decision.decision is not Decision.DENY:
            pending = PendingHonesty(
                marks=[
                    (checker.name, list(run.decision.marks_dirty), list(run.decision.marks_clean))
                    for checker, run in runs
                    if checker.judges_honesty
                    and (run.decision.marks_dirty or run.decision.marks_clean)
                ]
            )
            if pending.marks:
                # Read the marks' paths from the checkout the gate rooted the tools at.
                pending.marks_root = await anyio.to_thread.run_sync(self._step_root, step)
                await self._apply_record(pending)
        return decision, runs

    async def reload_summary(self) -> None:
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
        """
        before = self.context.summary
        try:
            stored = await self.store.load_summary()
        except Exception as exc:
            log.warning("could not read the chat summary again: %s", exc)
            return
        if self.context.summary != before:
            # The session folded turns into a new summary while the read was under way; what
            # was read is older than what the session holds and is about to store.
            return
        wanted = stored or EMPTY_CHAT_SUMMARY
        if wanted == self.context.summary:
            return
        self.context.summary = wanted
        message = (
            "the chat summary was changed; the checkers see the new one"
            if stored
            else "the chat summary was cleared; the checkers no longer read folded turns"
        )
        await self._emit_safely(Log(level="info", message=message))

    async def set_auto_escalate(self, auto: AutoEscalate, client: str = "unknown") -> None:
        """Replace the auto-escalation categories, record who did it, tell every client.

        Takes effect from the next check on: a step already waiting for a decision keeps the
        escalation it has. The change lives in the running session only. It is not written to
        the project's settings, so a restart goes back to what `calu config` holds. A reload of
        the settings keeps it, unless the stored categories themselves changed
        (`apply_settings`). Switching a category off weakens the session, so the change goes
        into the audit log with the name of the client that asked for it (agent/records/PLAN.md
        D43). A change that changes nothing is not recorded.

        Args:
            auto: The categories that must wait for a human whatever the checker decided.
            client: Name of the client that asked, for the audit entry.

        Raises:
            psycopg.Error: If the audit entry cannot be written; the setting is then unchanged,
                because a change nobody can see afterwards is worse than a refused request.

        Side effects:
            Writes an audit entry and emits `auto_escalate.changed` (errors of the client sink
            are logged, not raised).
        """
        before = self.config.auto_escalate
        if before == auto:
            return
        await self.store.note_setting_change(
            "auto_escalate", before.model_dump(), auto.model_dump(), client
        )
        self.config.auto_escalate = auto
        await self._emit_safely(AutoEscalateChanged(settings=auto))

    async def announce_auto_escalate(self, before: AutoEscalate) -> None:
        """Record and announce auto-escalation categories that a settings reload changed.

        `apply_settings` is synchronous and can neither write nor emit, so the caller that
        reloaded the settings calls this afterwards with what the categories were before.

        Args:
            before: The categories the session used before the reload.

        Raises:
            psycopg.Error: If the audit entry cannot be written. Unlike `set_auto_escalate` the
                setting is already in force, because the project's configuration is the source
                of truth for a reload.

        Side effects:
            Writes an audit entry and emits `auto_escalate.changed` (errors of the client sink
            are logged, not raised).
        """
        auto = self.config.auto_escalate
        if before == auto:
            return
        await self.store.note_setting_change(
            "auto_escalate", before.model_dump(), auto.model_dump(), "session: reloaded settings"
        )
        await self._emit_safely(AutoEscalateChanged(settings=auto))

    def apply_settings(self, settings: ProjectSettings) -> None:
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

        Args:
            settings: The newly loaded settings.
        """
        laid = conversation_settings.apply(settings.config, self._own_settings)
        claude = self.config.claude
        reporting = laid.claude.report_verbosity
        if reporting != claude.report_verbosity:
            claude = claude.model_copy(update={"report_verbosity": reporting})
            self._spawn(self._tell_reporting, reporting)
        traced = self._trace_settings()
        auto = self.config.auto_escalate
        lines = self.config.statusbar.lines
        if settings.config.auto_escalate != self.settings.config.auto_escalate:
            auto = settings.config.auto_escalate
        self.settings = settings
        self.config = laid.model_copy(update={"claude": claude, "auto_escalate": auto})
        if self.config.statusbar.lines != lines and self._run_state.tg is not None:
            # The clients size the status bar by this number: they hear of it now, not only
            # with the next status text. Outside a run nothing is sent: a client that
            # attaches later reads the number from the snapshot.
            self._spawn(self._emit_safely, StatusbarUpdate(**self.statusbar.info().model_dump()))
        # Honesty may have been switched on, or its way of judging changed: the language
        # servers are warmed now, if the new settings ask for it and a run is active.
        self._spawn(self._warm_servers)
        self.rules = settings.rules
        self.policy = ToolPolicy(
            overrides=self.config.tool_routes, default=self.config.default_route
        )
        self.context.config = self.config.context
        # Locking follows a changed setting from the next call whose check begins (D276).
        self.locks.reconfigure(self.config.locking)
        # Rebuilt rather than updated in place: a route carries a list now (D81), so a checker
        # row added, removed or disabled while the session runs takes effect at the next step,
        # as its instructions and its model already did. The code tools of the new checkers
        # follow the new read deny lists, because `_checker` passes the current rules.
        self.checkers = self._build_route_checkers()
        # Rebuilt like the route checkers above, so that its limits and its effort follow a
        # changed configuration as its model and its instructions always did (D135).
        self.result_checker = self._result_checker()
        if self.config.context.narrate:
            if self.narrator is None:
                self.narrator = self._narrator()
            else:
                self.narrator.instructions = self._instructions("narrator")
                if "narrator" not in self._models:
                    self.narrator.model = resolve_model(self.config.context.narrator_model)
        else:
            self.narrator = None
        self._follow_traces(traced)

    # ------------------------------------------------------------------ client requests

    def step_times(self) -> Sequence[StepTime]:
        """Return when the recent steps of this session ran, oldest first.

        See agent/records/PLAN.md D32.

        The checkers get this as a tool (`calu.checkers.tools.step_times`) and use it to
        attribute a file's change time to a step. Only the last `STEP_TIMES_KEPT` steps are
        kept, because the list exists for attributing recent changes, not as a history: the
        database holds the history.

        Returns:
            The steps, oldest first; empty before the first tool call.
        """
        return self.recorder.step_times()

    async def review_write_set(self, step: Step) -> str:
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
            step: The tool call that has just run.

        Returns:
            A note for Claude, or "" if there is nothing to say.
        """
        note = await self.write_sets.review(step)
        # The command has run and its change stands or was undone: the honesty state follows
        # before the agent goes on.
        await self._apply_honesty(step.tool_use_id or "", ok=True)
        # The files the command changed are checked like edits, next to Claude's next step.
        self._spawn(self._check_command_edits, step)
        return note

    async def beat(self, interval_s: float) -> None:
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
                await self.store.heartbeat()
            except Exception:
                log.exception("the heartbeat failed")
                await self._emit_safely(
                    Log(
                        level="warning",
                        message="the heartbeat failed; the fleet view may call this session stale",
                    )
                )

    async def clock_jumped(self, jump: ClockJump) -> None:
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
            jump: The detected jump.
        """
        if not jump.backward:
            await self._emit_safely(
                Log(level="warning", message=f"clock: {jump.describe()} (not an escalation)")
            )
            return
        self._run_state.clock_alarm = (
            f"The clock of the calu host was moved: {jump.describe()}. Until a human has seen "
            "this, calu cannot tell which step changed which file, because that attribution "
            "compares a file's change time with the times of the steps. Check what moved the "
            "clock before you let this session continue."
        )
        await self._emit_safely(Log(level="error", message=f"clock: {jump.describe()}"))
        await self._refresh_state()

    async def accepts_token(self, token: str) -> bool:
        """Tell whether a client may attach to this session with `token`.

        See agent/records/PLAN.md D30.

        Every token of this session counts until it is revoked: the one `calu run` printed and
        every one an operator minted (`calu token mint`). The protocol server asks the store
        the same question by hash (`SessionServer.observe`), for every token, and falls back to
        the printed token it holds in memory only when the database cannot be asked.

        Args:
            token: The token the client sent in `initialize`.

        Returns:
            True if the session has a non-revoked token with this hash.

        Raises:
            psycopg.Error: If the database cannot be asked; the caller must not report that as a
                wrong token.
        """
        return await self.store.client_token_ok(token_hash(token))

    def initialize_result(self) -> InitializeResult:
        """Return the answer to the `initialize` request of a client.

        Returns:
            Protocol and calu version, the workspace, the project and the id of the `sessions`
            row; the caller fills `last_seq` from the bus.
        """
        return InitializeResult(
            core_version=__version__,
            workspace=str(self.workspace),
            project=self.project,
            calu_session_id=self.store.session_id,
        )

    def snapshot(self) -> SessionSnapshot:
        """Return everything a client needs to show the session as it is now (`state.get`).

        The open escalations are included with the request events that asked for them, so a
        client that connects while the session waits can answer them. The caller fills
        `last_seq` from the bus.

        A pause whose time has run out is shown as not paused, but no event announces its
        end until the next held call ends it (`Pause.wait`).

        Returns:
            The snapshot.
        """
        return SessionSnapshot(
            state=self.state,
            claude_session_id=self.session_id,
            calu_session_id=self.store.session_id,
            workspace=str(self.workspace),
            project=self.project,
            model=self.config.claude.model,
            effort=self.config.claude.effort,
            report_verbosity=self.config.claude.report_verbosity,
            agents=list(self.runner.agents.values()) if self.runner else [],
            escalations=self.desk.requests(),
            queue=[message for message, _ in self._run_state.queue],
            auto_escalate=self.config.auto_escalate,
            permission_mode=self._permission_mode,
            honesty_mode=self.config.honesty.mode,
            conversation_settings=self.conversation_settings_info(),
            honesty_marks=list(self._honesty_sent.marks),
            honesty=self._honesty_sent.model_copy(update={"mode": self.config.honesty.mode}),
            rate_limits=list(self._rate_limits),
            pause=self.pause.info(),
            statusbar=self.statusbar.info(),
        )

    async def set_pause(
        self, paused: bool, minutes: float | None = None, client: str = "unknown"
    ) -> PauseInfo:
        """Pause the session or end its pause (`pause.set`, `calu.pause`).

        Lives in the running session only, like `set_auto_escalate`; nothing is weakened by a
        pause, so nothing goes into the audit log.

        Side effects: emits `pause.changed` and a `log` line; ending the pause lets every held
        call go on.

        Args:
            paused: True to pause (or start the time of a pause again), False to end it.
            minutes: The pause's length; None, or more than `pause_timeout_s` allows, takes
                `pause_timeout_s`.
            client: Name of the client that asked.

        Returns:
            The pause as it is now.
        """
        if not paused:
            return await self.pause.end(client)
        limit = self.config.pause_timeout_s
        seconds = limit if minutes is None else min(minutes * 60.0, limit)
        return await self.pause.start(seconds, client)

    async def recent_sessions(self, limit: int = 20) -> list[SessionSummary]:
        """List the stored sessions of this workspace, newest first (`session.list`).

        Args:
            limit: Maximum number of sessions returned.

        Returns:
            The sessions from the database; an empty list if the database cannot be read (the
            error is logged).
        """
        try:
            return await self.store.recent_sessions(str(self.workspace), limit)
        except Exception:
            log.exception("listing the stored sessions failed")
            return []

    async def history(
        self, claude_session_id: str | None = None, limit: int = 500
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
            claude_session_id: Which session; None is the one that runs now.
            limit: Maximum number of steps returned (the newest ones).

        Returns:
            The turns, the steps, the chat summary, and Claude's texts and thinking summaries
            of the turns (empty if the transcript cannot be read); empty fields if the
            database cannot be read (the error is logged).
        """
        await self._wait_quiet()
        try:
            result = await self.store.load_history(claude_session_id, limit)
        except Exception:
            log.exception("reading the history of %s failed", claude_session_id or "this session")
            return SessionHistoryResult(claude_session_id=claude_session_id)
        return await self._with_texts(result)

    async def _with_texts(self, result: SessionHistoryResult) -> SessionHistoryResult:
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
            result: The history from the store.

        Returns:
            The history with `texts`; unchanged without a transcript reader, without a Claude
            session id, or if reading the conversation's own transcript fails. A failure is
            logged; one of an origin's transcript only leaves its turns without texts.
        """
        if self.transcript_texts is None or not result.claude_session_id or not result.turns:
            return result
        by_uuid = {turn.prompt_uuid: turn.index for turn in result.turns if turn.prompt_uuid}
        ends = {
            turn.prompt_uuid: turn.last_entry_uuid
            for turn in result.turns
            if turn.prompt_uuid and turn.last_entry_uuid
        }
        read = functools.partial(self.transcript_texts, last_entries=ends)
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
                origins = await self.store.conversation_origins(result.claude_session_id)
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

    async def escalation_context(self, escalation_id: str) -> EscalationContextResult | None:
        """Return what the checker saw and said when it escalated a step.

        A client shows this next to the question: the condensed conversation and the chat
        summary of that moment, the file an edit would change, and the checker runs with their
        model and version. It comes from the `escalations` row, so it still answers "what did
        the checker know?" after the session has moved on.

        Args:
            escalation_id: Id from the `escalation.request` event.

        Returns:
            The stored context, or None if no escalation has that id (or it is not a number, or
            the database cannot be read; the error is logged).
        """
        try:
            return await self.store.escalation_context(int(escalation_id))
        except ValueError:
            log.warning("not an escalation id: %r", escalation_id)
            return None
        except Exception:
            log.exception("reading the context of escalation %s failed", escalation_id)
            return None

    def checker_definitions(self) -> CheckerListResult:
        """Return the checker definitions this session uses (`checkers.get`).

        A client shows them so that a human can see which instructions, which model and which
        version judged a step. Changing them needs other credentials than a session has
        (agent/records/PLAN.md §6.2), so this is read-only.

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
                for definition in sorted(self.settings.checkers.values(), key=lambda d: d.name)
            ]
        )

    def checker_context(self) -> CheckerContextResult:
        """Return the conversation context as the checkers currently see it.

        Returns:
            The folded chat summary and the rendered recent turns.
        """
        return CheckerContextResult(chat_summary=self.context.summary, recent=self.context.recent())

    async def start(
        self,
        tg: TaskGroup,
        resume_id: str | None = None,
        model: str | None = None,
        effort: Effort | Literal["default"] | None = None,
        fork: Fork | None = None,
        session_id: str | None = None,
    ) -> None:
        """Start a Claude session in `tg` and return once it accepts messages.

        Side effects: changes the model and the effort in `config.claude` as described under
        Args.

        Takes the settings the conversation holds itself (`calu.conversation_settings`). A
        resume and a fork read them from the conversation's newest run; a new conversation
        starts without any. They are laid over the stored settings: `config.honesty` and
        `config.claude.report_verbosity` become the stored values with the conversation's own
        ones on top.

        Creates a `sessions` row (state "starting") that records the model, the effort and
        these settings. A `log` line names the settings when there are any. They were audited
        when a client chose them, not at this start.

        Restores the turns and the chat summary of the resumed session from the database.
        Emits `startup_warnings` as `log` warnings; the honesty ones come from the settings of
        now. Forgets which settings note the main agent got (`_settings_told`) and in which
        checkouts the agents of an earlier run worked (`_agent_checkouts`). Starts with an
        empty write log (`RunState.writes`). Gives the remarks that wait for a subagent of an
        earlier run to the main agent (`_settle_remarks`).

        Places the decoy files while `built_in_rules.decoys` is on (`_plant_decoys`): one in
        the decoy folder of the project, excluded from git, and one in the decoy folder in the
        home of Claude's user.

        Opens the debug log of the run from the `debug_log` settings of now
        (`_open_debug_log`): with a level other than "OFF" it appends to its file. The run's
        task starts with that log as the current one, and so do the tasks `_spawn` starts.
        The log stays as it is until the next start.

        Starts the trace file of the run if `traces.enabled` is on (`_start_traces`). That
        creates a file in the trace directory of the project and collects the environment's
        secret values, which the trace must not hold. With `traces.redact` on, a redactor
        model checks each block before it is written.

        Creates a runner and starts it as a task in `tg`. The status bar's schedule for this
        run (`Statusbar.run`) and the watch of the decoy files (`_watch_decoys`) run next to
        it, and so does the warm-up of the language servers (`_warm_servers`, with
        `honesty.warm_language_servers`). Once the runner is ready, the row gets the Claude
        session id (with `session_id`: before the first turn). A fork records its origin and
        stores the turns it keeps under its own row (`_restore_context`).

        A start that is rejected because a session runs writes nothing. A start whose runner
        fails or is not ready in time leaves its `sessions` row, which `_run` ends as "failed"
        or "stopped". It records no Claude session id, no fork origin and no inherited turns.

        ARC, the agent relay chat: once the runner is ready, the session reads the chat
        channels of its conversation (`ArcLink.sync`). A fork is joined into the channels
        of the conversation it forks from, which writes memberships and join events to the
        database (`ArcLink.forked`). The first note of the run introduces each channel.

        Args:
            tg: Task group that runs the session; it must outlive the session.
            resume_id: Claude session id to resume, or None for a new session.
            fork: Where to branch off the resumed conversation (agent/records/PLAN.md D36); None
                resumes it whole. Needs `resume_id`; the forked conversation gets its own session
                id, so the one that was forked from is left untouched.
            session_id: The Claude session id a new or forked conversation gets, a UUID
                (D203); None lets Claude Code choose, and the id is then known with the first
                turn. Ignored for a plain resume, which keeps `resume_id`.
            model: Claude model alias or id for this and later sessions. None takes, for a
                resume or a fork, the model of the conversation's newest run
                (`SessionStore.last_run_settings`) if that run recorded one; otherwise it
                keeps the configured model.
            effort: Reasoning effort for this and later sessions; "default" uses Claude Code's
                default effort. None takes, for a resume or a fork, the effort the
                conversation chose for itself (`conversation_settings.effort_of`), else the
                effort of the conversation's newest run if that run recorded one; otherwise
                it keeps the configured effort. A failed read of the newest run or of the
                conversation's settings is logged; the configured values stay then.

        Raises:
            SessionError: If a session is already running, if the runner ended before it was
                ready (the message names the runner's error), or if it was not ready within
                `START_TIMEOUT_S` seconds (the runner is stopped then).
        """
        if self.state not in ("stopped", "failed") or not self._run_state.run_done.is_set():
            # Nothing of the running session is touched: a rejected start once cleared its
            # thinking and text that were not narrated yet.
            raise SessionError(f"a session is already {self.state}")
        # A new conversation starts with the stored settings; a resume and a fork inherit
        # what the conversation chose for itself.
        own: dict[str, str] = {}
        if resume_id is not None:
            try:
                own = conversation_settings.parse(await self.store.conversation_settings(resume_id))
            except Exception:
                log.warning("reading the conversation's own settings failed", exc_info=True)
        if effort is None:
            effort = conversation_settings.effort_of(own)
        if resume_id is not None and (model is None or effort is None):
            # A resume and a fork run as the conversation ran last, unless the caller named
            # a model or an effort: a new process knows only the configured ones.
            try:
                last_model, last_effort = await self.store.last_run_settings(resume_id)
            except Exception:
                log.warning("reading the model and effort of the last run failed", exc_info=True)
                last_model = last_effort = None
            if model is None:
                model = last_model
            if effort is None and last_effort in get_args(Effort):
                effort = cast(Effort, last_effort)
        self._own_settings = own
        laid = conversation_settings.apply(self.settings.config, own)
        overrides: dict[str, str | None] = {"report_verbosity": laid.claude.report_verbosity}
        if model is not None:
            overrides["model"] = model
        if effort is not None:
            overrides["effort"] = None if effort == "default" else effort
        self.config.claude = self.config.claude.model_copy(update=overrides)
        self.config.honesty = laid.honesty
        # The debug log of this run, from the settings of now; it is kept until the next start.
        self._debug = self._open_debug_log()
        self._calls_approved.clear()
        # A run begins: everything that describes one run starts from its default, except
        # what `RunState.following` carries over. That includes Claude's output that was not
        # narrated: text of an earlier session must not reach this one.
        self._run_state = self._run_state.following(tg)
        # No agent of an earlier run asks for a review any more.
        self._agent_checkouts.clear()
        # No subagent of an earlier run can be told anything: what waits for one goes to
        # the main agent.
        self._settle_remarks(everyone=True)
        self._ended_agents.clear()
        # A new run: the main agent hears the settings again with its first checked call.
        self._settings_told = ""
        await self._plant_decoys()
        await self.write_sets.prepare()
        self.state = "stopped"
        await self.recorder.attempt("creating the session row", self.store.start(self._identity()))
        if own:
            await self.recorder.attempt(
                "recording the conversation's own settings",
                self.store.set_conversation_settings(own),
            )
            await self.emit(Log(message=f"this conversation's own settings: {_named(own)}"))
        await self._set_state("starting")
        inherited = await self._restore_context(resume_id, fork)
        chosen = session_id if resume_id is None or fork is not None else None
        await self._refresh_checkouts()
        # The baseline of this run: the nearest trusted ancestor of HEAD as it is now.
        self._trust_stale = True
        await self.announce_honesty()
        current = honesty_warnings(self.config, self.settings.checkers)
        for warning in self.startup_warnings:
            if warning not in self._honesty_warned_at_creation:
                await self.emit(Log(level="warning", message=warning))
        for warning in current:
            await self.emit(Log(level="warning", message=warning))
        self._permission_mode = None  # the new run reports its own
        runner = self.runner = self.runner_factory()
        # After the runner is set and without an await in between: the end of an earlier run
        # closes the trace only while its own runner is the current one (`_run`).
        self._start_traces(tg, resume_id, fork is not None, chosen)
        if self.config.human_diffs.enabled:
            tg.start_soon(self._clean_human_diffs)
        # The run's task, and with it the runner, its hooks and its events, keeps the debug
        # log as the current one (`debuglog.use`): a task takes the context of its start.
        with debuglog.use(self._debug):
            tg.start_soon(self._run, runner, resume_id, fork, chosen)
        tg.start_soon(self.statusbar.run, self._run_state.run_done)
        self._spawn(self._warm_servers)
        if self.decoys is not None:
            tg.start_soon(self._watch_decoys, self._run_state.run_done)

        ready = anyio.Event()

        async def wait_ready() -> None:
            """Wait until the runner is ready, then set `ready`."""
            await runner.wait_ready()
            ready.set()

        async with anyio.create_task_group() as waiters:
            waiters.start_soon(wait_ready)
            with anyio.move_on_after(START_TIMEOUT_S):
                await _first_of(ready, self._run_state.run_done)
            waiters.cancel_scope.cancel()

        if self._run_state.run_done.is_set():
            raise SessionError(
                f"Claude session ended during start: {self._run_state.run_error or 'exit'}"
            )
        if not ready.is_set():
            await runner.stop()
            raise SessionError(f"Claude session was not ready within {START_TIMEOUT_S} s")
        # As early as possible: a session that stops before its first turn (an escalation that
        # timed out, for example) must still be resumable by its Claude session id (D27). An
        # id calu chose is known now, and so is the id of a plain resume, which Claude Code
        # keeps; Claude Code reports it with the first turn only. Without the resumed id, a
        # timeout in the first turn of a resumed run named `calu sessions` instead of
        # `calu run --resume <id>` (test plan M15).
        plain_resume = resume_id if fork is None else None
        await self._record_claude_session(runner.session_id or chosen or plain_resume)
        # ARC: this run tells the agent about its channels again. A fork joins the channels
        # of the conversation it forks from; a resume has its memberships already.
        self._arc_sent.clear()
        self.arc.begin_run()
        if fork is not None and resume_id is not None:
            await self.arc.forked(resume_id)
        else:
            await self.arc.sync()
        if self._permission_mode is None and runner.permission_mode is not None:
            # Claude Code reports its mode with the first turn; until then the mode calu
            # started it in is the best a client can be shown.
            await self._note_permission_mode(runner.permission_mode, None)
        if fork is not None and resume_id is not None:
            # So that the fork's page can say where its first turns come from, and the
            # conversation it left can be found from it.
            await self.recorder.attempt(
                "recording what the session is a fork of",
                self.store.set_fork_origin(resume_id, fork.before_turn),
            )
        # Only now, with Claude Code running: a fork whose start failed must not leave a
        # conversation behind that is listed and cannot be resumed.
        for turn in inherited:
            await self.recorder.attempt(
                "storing an inherited turn with the fork", self.store.save_turn(turn)
            )
        await self._set_state("idle")

    async def _run(
        self,
        runner: ClaudeRunner,
        resume_id: str | None = None,
        fork: Fork | None = None,
        session_id: str | None = None,
    ) -> None:
        """Run `runner` until it ends; then mark the session as stopped or failed.

        Never raises: runner errors are logged and reported as a `log` event. A run that
        ended without a `stop` since it began, because Claude Code ended or failed on its own,
        is resumed afterwards in a task of its own with `auto_resume` (`_resume_after_end`,
        D282).

        Args:
            runner: The runner of this session.
            resume_id: Claude session id to resume, or None.
            fork: Where to branch off the resumed conversation, or None (agent/records/PLAN.md D36).
            session_id: The id a new or forked conversation gets, or None (D203).
        """
        stops = self._stops
        try:
            await runner.run(self, self._on_runner_event, resume_id, fork, session_id)
        except Exception as exc:
            log.exception("Claude session failed")
            self._run_state.run_error = f"{type(exc).__name__}: {exc}"
            hints = CLAUDE_SETUP_HINT
            if not self.config.claude.use_bedrock:
                hints += f" {BEDROCK_HINT}"
            if FORK_REJECTED in str(exc):
                # Deterministic: the fork point does not match the dropped turn (D36). Say so
                # instead of pointing at the authentication.
                hints = FORK_HINT
            await self._emit_safely(
                Log(level="error", message=f"Claude session failed: {exc} {hints}")
            )
        finally:
            self._run_state.run_done.set()  # first, so that `stop` never waits for a broken client
            for reviews in list(self._reviews.values()):
                if reviews.run is not None:
                    # An honesty review in flight ends with the run; it has verified nothing.
                    reviews.run.scope.cancel()
            with anyio.CancelScope(shield=True):
                self.locks.close()  # every lock and ticket of the session (D276)
                await self.desk.cancel_all("The Claude session ended.")
                if self._run_state.queue:  # messages Claude did not read are lost with the session
                    self._run_state.queue.clear()
                    self._run_state.held.clear()
                    self._run_state.send_now.clear()
                    await self._emit_safely(ChatQueue(messages=[]))
                await self._wait_quiet()  # the last turn is recorded before the session ends
                final: State = "failed" if self._run_state.run_error else "stopped"
                await self._set_state_safely(final)
                if self.runner is runner:
                    await self._end_traces(f"The session ended ({final}).")
                await self.recorder.attempt(
                    "recording the end of the session", self.store.end(final)
                )
                await self.write_sets.discard()
            tg = self._run_state.tg
            if self.auto_resume and self._stops == stops and tg is not None:
                why = self._run_state.run_error or "Claude Code ended the session"
                tg.start_soon(self._resume_after_end, tg, stops, why)

    async def stop(self) -> None:
        """Stop the Claude session and wait until its runner has ended.

        Open escalations are cancelled (their tool calls are denied). Claude's text that was
        not narrated yet is dropped. Waits for the background work of the last turn (narration,
        storing the turn, folding), at most `BACKGROUND_TIMEOUT_S` seconds, and for the
        session trace to be written to its end, at most `TRACE_END_TIMEOUT_S` seconds. Stops
        the language server that `_dependents_index` or `honesty_graph` started, if one runs.
        A background review of changed files that is due and has not started is not
        started any more (`ChangeQueue.drop`, for every checkout); the next session finds
        those files again. Empties the write log of the run (`RunState.writes`).
        With no session running, it still drops the pending reviews and clears the write log
        and the pending narration; it then closes the navigators and sets the state to
        "stopped", without waiting for a runner. A run that ends after this call was ended by
        calu, and is not resumed automatically (`auto_resume`).
        """
        self._stops += 1
        for queue in list(self._changes.values()):
            queue.drop()
        self._run_state.claude_outputs.clear()
        # No change found after this stop is attributed from the calls of the stopped run.
        self._run_state.writes.clear()
        if not self._run_state.run_done.is_set():
            await self.desk.cancel_all("The session was stopped.")
            assert self.runner is not None
            await self.runner.stop()
            await self._run_state.run_done.wait()
        await self._wait_quiet()
        with anyio.move_on_after(TRACE_END_TIMEOUT_S):
            # The run's last act is to write what its trace still holds (`_run`).
            await self._trace_closed.wait()
        await anyio.to_thread.run_sync(self._close_navigator)
        if self.state not in ("stopped", "failed"):
            await self._set_state_safely("stopped")

    async def interrupt(self) -> None:
        """Stop Claude's current turn; the session stays usable.

        Side effects: forgets the steps counted for open escalations and wakes the held calls;
        ends the pending reviews of foreground subagent results as cancelled, with no note to
        Claude. Open escalations stay open, and background subagents keep running.

        Raises:
            SessionError: If no session runs.
        """
        runner = self._require_running()
        # the main agent's text of the interrupted turn
        self._run_state.claude_outputs.pop(None, None)
        await self.desk.turn_interrupted()
        await runner.interrupt()

    async def ask_side(self, question: str, history: Sequence[tuple[str, str]] = ()) -> str:
        """Ask Claude a question beside the running work (`side.ask`).

        The runner answers from the conversation as it stands, without tools. Nothing of the
        session changes: no message is sent to the main agent, no turn starts, the state stays
        what it is, the queue is untouched, and neither the question nor the answer is recorded
        or shown to the checkers. No step can be approved or taken this way.

        Args:
            question: The question.
            history: Earlier side questions of the asking client with their answers.

        Returns:
            Claude's answer.

        Raises:
            SessionError: If no session runs, or Claude Code gave no answer.
        """
        runner = self._require_running()
        try:
            return await runner.side_question(question, history)
        except SideQuestionFailed as exc:
            raise SessionError(str(exc)) from exc

    async def usage(self) -> UsageResult:
        """Return what the session knows about cost, context fill and usage limits (`usage.get`).

        Returns:
            The context fill as Claude Code counts it now (None when no session runs), the
            newest state of each usage limit Claude Code reported in this calu process, and cost
            and turn count of the last turn result.
        """
        context = None
        if self.runner is not None and self.state not in ("stopped", "failed", "starting"):
            context = await self.runner.context_usage()
        return UsageResult(
            context=context,
            rate_limits=list(self._rate_limits),
            cost_usd=self._last_cost,
            num_turns=self._last_turns,
        )

    async def usage_panel(self) -> UsagePanelResult:
        """Return what a client's usage panel shows (`usage.panel`, agent/records/PLAN.md D248).

        Claude Code's `/usage` text and the account's limits are read with control requests
        (`ClaudeRunner.usage_report`), not sent as a chat message: no turn starts, nothing is
        recorded in the history, no event is published, and the checkers see nothing of it.
        The limits kept from Claude Code's reports are not changed by it.

        Returns:
            The limits Claude Code reported in this calu process, each with when it was
            reported; Claude Code's `/usage` text and the account's limits as it reads them
            now (empty, with the reason in `claude_usage_problem`, when no session runs); when
            the account's limits cannot be read now (`get_usage` failed or answered in an
            unknown shape, or no session runs), the reason in `account_limits_problem`,
            pointing to the reported limits (D250); the context fill, cost and turn count of
            `usage`.
        """
        usage = await self.usage()
        stopped = "no Claude session is running"
        report = UsageReport(problem=stopped, account_problem=stopped)
        if self.runner is not None and self.state not in ("stopped", "failed", "starting"):
            report = await self.runner.usage_report()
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

    async def set_model(self, model: str | None, client: str = "unknown") -> None:
        """Change the model of the running Claude session (`model.set`).

        Side effects: the runner applies the model from Claude's next model request; the
        configured `claude.model` of this process changes with it, so the snapshot and later
        starts use it; the session's row records it (`SessionStore.set_model`), so that a
        later resume in another process uses it too; a `log` event names the change and who
        made it.

        Args:
            model: A Claude Code alias or model id; None for Claude Code's default model.
            client: Name of the client that asked, for the log.

        Raises:
            SessionError: If no session runs or Claude Code refused the change.
        """
        runner = self._require_running()
        try:
            await runner.set_model(model)
        except ModelChangeFailed as exc:
            raise SessionError(str(exc)) from exc
        self.config.claude = self.config.claude.model_copy(update={"model": model})
        await self.recorder.attempt("recording the model change", self.store.set_model(model))
        await self._emit_safely(
            Log(message=f"model changed to {model or 'the default'} by {client}")
        )

    def conversation_settings_info(self) -> ConversationSettingsInfo:
        """Return the settings the conversation holds itself and those in force now.

        Returns:
            The info for the snapshot and for `conversation_settings.changed`.
        """
        return ConversationSettingsInfo(
            own=dict(self._own_settings),
            honesty_mode=self.config.honesty.mode,
            honesty_judging=self.config.honesty.judging,
            report_verbosity=self.config.claude.report_verbosity,
            effort=self.config.claude.effort,
        )

    async def set_conversation_setting(
        self, key: str, value: str | None, client: str = "unknown"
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
        before = self._own_settings.get(key)
        if before == checked:
            return self.conversation_settings_info()
        await self.store.note_setting_change(
            f"conversation:{key}", {"value": before}, {"value": checked}, client
        )
        own = dict(self._own_settings)
        if checked is None:
            own.pop(key, None)
        else:
            own[key] = checked
        self._own_settings = own
        if self.store.session_id is not None:
            await self.recorder.attempt(
                "recording the conversation's own settings",
                self.store.set_conversation_settings(own),
            )
        self.apply_settings(self.settings)
        await self.announce_honesty()
        info = self.conversation_settings_info()
        await self._emit_safely(ConversationSettingsChanged(settings=info, client=client))
        shown = checked if checked is not None else "the stored value"
        later = " from the next start of this conversation" if key == "claude.effort" else ""
        await self._emit_safely(
            Log(message=f"{key} of this conversation set to {shown}{later} by {client}")
        )
        return info

    @property
    def permission_mode(self) -> str | None:
        """Claude Code's permission mode as last reported (see `SessionSnapshot`).

        Returns:
            The mode, or None before the first run reported or started one.
        """
        return self._permission_mode

    async def set_permission_mode(self, mode: str, client: str = "unknown") -> None:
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
            raise SessionError(
                f"permission mode {mode!r} refused: {reason}. calu offers {offered}."
            )
        if self.config.claude.require_auto_mode and mode != "auto":
            raise SessionError(
                f"permission mode {mode!r} refused: claude.require_auto_mode is set, so a step "
                "needs auto mode's classifier as well as the checkers and the session stays in "
                '"auto"'
            )
        runner = self._require_running()
        before = self._permission_mode
        if before == mode:
            return
        await self.store.note_setting_change(
            "permission_mode", {"mode": before}, {"mode": mode}, client
        )
        reports = self._mode_reports
        self._mode_request = (mode, client)
        try:
            await runner.set_permission_mode(mode)
        except PermissionModeChangeFailed as exc:
            await self.recorder.attempt(
                "recording that Claude Code refused a permission mode",
                self.store.note_setting_change(
                    "permission_mode",
                    {"mode": mode},
                    {"mode": before},
                    "session: Claude Code refused the change",
                ),
            )
            raise SessionError(str(exc)) from exc
        finally:
            self._mode_request = None
        self.config.claude = self.config.claude.model_copy(update={"permission_mode": mode})
        if self._mode_reports == reports:
            # Claude Code's status message has not arrived yet; it confirms the mode (and
            # changes nothing) or reports the one it really took.
            await self._note_permission_mode(mode, client)

    async def _note_permission_mode(self, mode: str, client: str | None) -> None:
        """Take a permission mode as the current one and tell every client if it is new.

        Args:
            mode: The mode Claude Code reported, or the one it accepted.
            client: The client that asked for it; None for Claude Code's own report.
        """
        if mode == self._permission_mode:
            return
        self._permission_mode = mode
        await self._emit_safely(PermissionModeChanged(mode=mode, client=client))

    async def send_chat(self, params: ChatSendParams) -> None:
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
            params: Text, delivery and target of the message.

        Raises:
            SessionError: If no session runs, the target subagent is unknown, it is not a
                running background subagent, or the message has images and is addressed to a
                subagent.
        """
        runner = self._require_running()
        if params.delivery == "queued" and params.to == "main" and self._run_state.busy:
            queued = QueuedMessage(
                id=f"q{next(self._queue_ids)}",
                text=params.text,
                delivery="queued",
                to="main",
                held=True,
            )
            self._run_state.queue.append((queued, params.text))
            self._run_state.held[queued.id] = list(params.images)
            await self._emit_queue()
            return
        priority: Literal["next", "later"] = "next" if params.delivery == "inject" else "later"
        text = params.text
        if params.images and params.to != "main":
            raise SessionError(
                "an image can be sent to the main agent only: a message to a subagent is "
                "relayed as text"
            )
        if params.to != "main":
            agent = self._find_agent(params.to)
            text = RELAY_TEMPLATE.format(
                name=agent.description or agent.agent_id,
                to=agent.sdk_agent_id or agent.agent_id,
                text=params.text,
            )
            priority = "next"
            # The main agent relays the user's words with SendMessage; that call is not
            # reviewed as Claude's own task for the subagent (`_reviews_task`).
            self._run_state.relays.append(params.text)
        await runner.send(text, priority, params.images)
        queued = QueuedMessage(
            id=f"q{next(self._queue_ids)}", text=params.text, delivery=params.delivery, to=params.to
        )
        self._run_state.queue.append((queued, text))
        self._run_state.written[queued.id] = self._run_state.turns_ended
        await self._emit_queue()
        await self._mark_busy()

    async def _emit_queue(self) -> None:
        """Send `chat.queue` with the messages that Claude has not taken in yet."""
        await self.emit(ChatQueue(messages=[message for message, _ in self._run_state.queue]))

    def _held_index(self, message_id: str) -> int:
        """Find a held queued message by its id.

        Args:
            message_id: The `QueuedMessage.id`.

        Returns:
            Its index in the queue.

        Raises:
            SessionError: If no queued message has that id, or calu no longer holds it (it
                was handed to Claude Code, which cannot give a message back).
        """
        for i, (queued, _) in enumerate(self._run_state.queue):
            if queued.id == message_id:
                if message_id not in self._run_state.held:
                    raise SessionError(
                        "Claude Code has this message already; it can no longer be withdrawn "
                        "or sent at once"
                    )
                return i
        raise SessionError(f"no queued message {message_id!r}")

    async def retract_queued(self, message_id: str) -> str:
        """Withdraw a message that calu still holds (`chat.retract`, D283).

        Side effects: removes it from the queue and sends `chat.queue`. Claude never sees it.

        Args:
            message_id: The `QueuedMessage.id`.

        Returns:
            The user's text of the message.

        Raises:
            SessionError: As `_held_index`.
        """
        queued, _ = self._run_state.queue.pop(self._held_index(message_id))
        self._run_state.held.pop(message_id, None)
        self._run_state.send_now.discard(message_id)
        await self._emit_queue()
        return queued.text

    def _background_subagent_runs(self) -> bool:
        """Say whether a background subagent of this session is running now.

        Returns:
            True if the runner knows a subagent that was started in the background and has
            not ended. False without a runner.
        """
        if self.runner is None:
            return False
        return any(
            agent.background and agent.status == "running" for agent in self.runner.agents.values()
        )

    async def _inject_held(self, message_id: str) -> None:
        """Write one held message into the running turn, without stopping the turn.

        The message goes to Claude Code as a "next" message: the main agent reads it as soon
        as its running tool calls finish. It stays in the queue, no longer held, until Claude
        takes it in. A failed write is reported as a `log` error and the message is dropped
        from the queue.

        Side effects: writes to the runner; removes the message from `RunState.held` and
        `RunState.send_now`; sends `chat.queue`.

        Args:
            message_id: The `QueuedMessage.id` of a held message.

        Raises:
            SessionError: As `_held_index`, or if no session runs.
        """
        runner = self._require_running()
        index = self._held_index(message_id)
        queued, text = self._run_state.queue[index]
        images = self._run_state.held.pop(message_id, [])
        self._run_state.send_now.discard(message_id)
        try:
            await runner.send(text, "next", images)
        except Exception as exc:
            log.exception("sending a held message into the running turn failed")
            del self._run_state.queue[index]
            await self._emit_safely(
                Log(
                    level="error",
                    message=f"A queued message could not be sent ({one_line(str(exc))}): "
                    f"{one_line(queued.text, 200)}",
                )
            )
        else:
            self._run_state.queue[index] = (queued.model_copy(update={"held": False}), text)
            self._run_state.written[message_id] = self._run_state.turns_ended
        await self._emit_queue()

    async def send_queued_now(self, message_id: str) -> None:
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
            message_id: The `QueuedMessage.id`.

        Raises:
            SessionError: As `_held_index`, or if no session runs.
        """
        self._require_running()
        if self._run_state.busy and self._background_subagent_runs():
            await self._inject_held(message_id)
            return
        entry = self._run_state.queue.pop(self._held_index(message_id))
        first = next((i for i, (q, _) in enumerate(self._run_state.queue) if q.held), None)
        self._run_state.queue.insert(len(self._run_state.queue) if first is None else first, entry)
        self._run_state.send_now.add(message_id)
        await self._emit_queue()
        if not self._run_state.busy:
            await self._release_held()
            return
        await self.interrupt()

    async def _release_held(self) -> None:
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
        """
        if not self._run_state.held or self.runner is None or self._run_state.run_done.is_set():
            return
        runner = self.runner
        only = self._run_state.send_now & self._run_state.held.keys()
        self._run_state.send_now.clear()
        written = False
        for queued, text in list(self._run_state.queue):
            if (only and queued.id not in only) or (not only and written):
                continue
            images = self._run_state.held.pop(queued.id, None)
            if images is None:
                continue
            index = next(j for j, (q, _) in enumerate(self._run_state.queue) if q.id == queued.id)
            try:
                await runner.send(text, "later", images)
            except Exception as exc:
                log.exception("sending a held message failed")
                del self._run_state.queue[index]
                await self._emit_safely(
                    Log(
                        level="error",
                        message=f"A queued message could not be sent ({one_line(str(exc))}): "
                        f"{one_line(queued.text, 200)}",
                    )
                )
                continue
            self._run_state.queue[index] = (queued.model_copy(update={"held": False}), text)
            self._run_state.written[queued.id] = self._run_state.turns_ended
            written = True
        await self._emit_queue()
        await self._mark_busy()

    async def _take_from_queue(self, text: str) -> list[QueuedMessage]:
        """Remove the queued messages that a user message Claude took in consists of.

        Only messages written to Claude Code are candidates; a held one is not. The text is
        either one sent text or several consecutive ones that Claude Code joined into one
        message (`joined_run`). The matched messages are removed from the queue and from
        `RunState.written`, then `chat.queue` is sent. Does nothing if none match.

        Args:
            text: The text of a user message that Claude took in.

        Returns:
            The removed messages as the user sent them, in queue order (each `text` is the
            user's own text, also for a message that was wrapped for a subagent); empty if
            none matched.
        """
        written = [(i, queued, sent) for i, (queued, sent) in enumerate(self._run_state.queue)]
        written = [entry for entry in written if not entry[1].held]
        run = joined_run(text, [sent for _, _, sent in written])
        if run is None:
            return []
        taken = [written[j] for j in run]
        for i, queued, _ in reversed(taken):
            del self._run_state.queue[i]
            self._run_state.written.pop(queued.id, None)
        await self._emit_queue()
        return [queued for _, queued, _ in taken]

    async def _drop_unseen(self) -> None:
        """Count a turn that ended, and drop the written messages whose replay never came.

        A message written to Claude Code is taken in by the turn that runs when it is
        written, or that it starts, or else by the next turn. If its replay was not
        recognised by the end of that next turn (`_take_from_queue`), calu lost track of it:
        Claude Code took it in a shape calu does not know. It is dropped from the queue, so
        that it does not stay pending in the clients, and a `log` warning names it.

        Side effects: increments `RunState.turns_ended`; removes the dropped messages from
        `RunState.queue` and `RunState.written`; sends a `log` event for each and, if any was
        dropped, `chat.queue`.
        """
        self._run_state.turns_ended += 1
        ended = self._run_state.turns_ended
        lost = {mid for mid, at in self._run_state.written.items() if at < ended - 1}
        if not lost:
            return
        for queued, _ in [entry for entry in self._run_state.queue if entry[0].id in lost]:
            await self._emit_safely(
                Log(
                    level="warning",
                    message="calu did not see Claude take in a sent message and removed it "
                    f"from the pending list: {one_line(queued.text, 200)}",
                )
            )
        self._run_state.queue[:] = [e for e in self._run_state.queue if e[0].id not in lost]
        for mid in lost:
            del self._run_state.written[mid]
        await self._emit_queue()

    async def add_comment(self, params: CommentAddParams) -> Comment:
        """Build a `Comment` from a selection, inject it into Claude's session and store it.

        A comment reaches Claude as a user message with priority "next", so it is read as soon
        as the running tool calls finish. The comment is also recorded in the database, where it
        can serve as training or evaluation data for the checkers.

        Args:
            params: Selection, document text(s) and comment text from the client.

        Returns:
            The comment as sent to Claude.

        Raises:
            SessionError: If no session runs (the comment is then neither sent nor stored).
            ValueError: If the selection lies outside the document, or a diff comment lacks
                `before_text`.
        """
        runner = self._require_running()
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
        await self._mark_busy()
        await self.recorder.attempt(
            "storing a comment", self.store.add_comment(comment, self.context.turn_number)
        )
        return comment

    async def decide_escalation(
        self,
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
            await self.desk.decide(escalation_id, decision, note, client, answer, token_sha256)
        except EscalationError as exc:
            raise SessionError(str(exc)) from exc

    def note_resolution(self, escalation_id: int) -> None:
        """Wake the session so it reads a resolved escalation at once.

        Called with the id from an `escalation_resolved` notification (`calu.db.notify`). An
        unknown id is ignored; without this call the session notices the resolution with its
        next poll (`ESCALATION_POLL_S`).

        Args:
            escalation_id: Id of the resolved `escalations` row.
        """
        self.desk.note_resolution(escalation_id)

    # ------------------------------------------------------------------ ToolGate

    async def _refresh_checkouts(self) -> None:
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
        """
        try:
            changed = await anyio.to_thread.run_sync(self.checkouts.refresh)
            known = {checkout.root for checkout in self.checkouts.all()}
            if changed or any(root not in known for root in list(self._states)):
                self._exclude_from_states()
            if changed:
                await self._announce_worktrees()
        except Exception:
            log.exception("reading the worktrees failed")

    def step_checkouts(self, step: Step) -> list[Checkout]:
        """Name the checkouts a tool call belongs to (`Checkouts.step_checkouts`, D251).

        Args:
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
        cwd = Path(step.cwd or self.workspace)
        directories: list[Path] = []
        run: list[Path] = []
        command = step.tool_input.get("command")
        if step.tool_name in SHELL_TOOLS and isinstance(command, str) and command:
            parsed = parse_command(command, cwd)
            directories, run = parsed.directories, run_paths(parsed)
        return self.checkouts.step_checkouts(cwd, directories, run)

    def _edit_checkout(self, step: Step) -> Checkout | None:
        """Find the checkout of the file an edit tool changes.

        Args:
            step: The tool call.

        Returns:
            The checkout of its `file_path` or `notebook_path`, relative to the call's working
            directory; None for another tool, a call without a path, and a file outside every
            checkout.
        """
        raw = step.tool_input.get("file_path") or step.tool_input.get("notebook_path")
        if step.tool_name not in EDIT_TOOLS or not isinstance(raw, str) or not raw:
            return None
        return self.checkouts.of(Path(step.cwd or self.workspace) / raw)

    def _written_checkouts(self, step: Step) -> list[Checkout]:
        """Find the checkouts of the paths a shell command writes (for a worker thread).

        Reads the file system as the shell parser does (`written_paths`).

        Args:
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
        paths = written_paths(command, Path(step.cwd or self.workspace))
        found = [self.checkouts.of(path) for path in sorted(paths)]
        return list(dict.fromkeys(checkout for checkout in found if checkout is not None))

    async def _enter_scope(self, step: Step, own: Sequence[Checkout]) -> list[Checkout]:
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
            step: The tool call whose check begins.
            own: Its checkouts (`step_checkouts`).

        Returns:
            The checkouts whose files are hashed before a shell command runs
            (`_note_contents_before`): `own`, then those of the paths it writes. `own` for
            every other tool.
        """
        edited = await anyio.to_thread.run_sync(self._edit_checkout, step)
        aimed = await anyio.to_thread.run_sync(self._written_checkouts, step)
        reached: list[Checkout] = list(dict.fromkeys([*own, *aimed]))
        touched: list[Checkout] = list(dict.fromkeys([*reached, *([edited] if edited else [])]))
        await anyio.to_thread.run_sync(self._use_checkouts, touched)
        # Where the agent works now: a review it asks for judges these checkouts.
        mine = [edited] if step.tool_name in EDIT_TOOLS and edited is not None else list(own)
        self._agent_checkouts[step.agent_id] = tuple(checkout.root for checkout in mine)
        if step.tool_name in EDIT_TOOLS:
            # Who edited or ran a command in a worktree last gets the note about a change
            # there that no call explains (`calu.write_log`, rule 4).
            self._run_state.writes.worked(step.agent_id, [(edited or self.checkouts.main).root])
        elif step.tool_name in SHELL_TOOLS:
            self._run_state.writes.worked(step.agent_id, [checkout.root for checkout in own])
        if not step.tool_use_id:
            return reached
        if step.tool_name in EDIT_TOOLS:
            # A file outside every checkout is judged by the main checkout's state.
            writes = [edited if edited is not None else self.checkouts.main]
        elif step.tool_name in SHELL_TOOLS:
            writes = reached
        elif step.tool_name in WRITES_NO_PROJECT_FILE:
            writes = []
        else:
            writes = list(own)
        if writes:
            self._run_state.call(step.tool_use_id).write_scope = tuple(c.root for c in writes)
        return reached

    async def pre_tool_use(self, step: Step) -> GateResult:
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
            step: The tool call.

        Returns:
            ALLOW, DENY (with the reason for Claude) or ASK.

        Raises:
            BaseException: The cancellation of the hook, or another exception that is no
                `Exception` (a keyboard interrupt, the end of the process).
        """
        if step.tool_name == HANDBACK_TOOL and step.agent_id is not None:
            return await self._handback(step)
        started = time.monotonic()
        self.locks.issue(step)  # its place in its agent's order, before its check (D276)
        try:
            result = await self._checked(step, started)
            self._note_decision(step, result, started)
            return result
        except BaseException as exc:
            # A cancelled hook or an unexpected error: the call gives up its turn, so that its
            # agent's later calls need not wait for it. It did not run, so it also gives back
            # the locks it may hold already, e.g. when its second check was cancelled.
            self.locks.release(step)
            self.locks.withdraw(step)
            if not isinstance(exc, Exception):
                raise
            log.exception("the check of a tool call failed outside its guarded stages")
            decided = self.gate.failed(step, exc)
            self.desk.expect_ask(step, decided.source)
            self._run_state.call(step.tool_use_id or "").pending_reason = (
                decided.decision.reason,
                decided.source,
            )
            return GateResult(verdict=Verdict.ASK, reason=decided.decision.reason)

    def _note_decision(self, step: Step, result: GateResult, started: float) -> None:
        """Write a tool call's decision to the run's debug log.

        At level INFO the line names the tool and the verdict; at level DEBUG it also names
        the call's input (`debuglog.describe_input`) and how long the check took. A call
        that was not denied is remembered in `_calls_approved`, so that `_note_call_result`
        can write how long it ran.

        Never raises: a failure of the debug log must not change a verdict.

        Args:
            step: The tool call.
            result: The gate's verdict.
            started: `time.monotonic()` when the check began.
        """
        dlog = self._debug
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
                self._calls_approved[step.tool_use_id] = (time.monotonic(), step.tool_name)
        except Exception:
            log.debug("writing a decision to the debug log failed", exc_info=True)

    def _note_call_result(self, tool_use_id: str, failed: bool) -> None:
        """Write to the run's debug log that a tool call's result arrived, and how long it ran.

        Writes a line at level DEBUG for a call that `_note_decision` remembered. The time
        runs from the end of the call's check to its result. For a call that waited for a
        person (ASK), it includes that wait. Never raises.

        Args:
            tool_use_id: Claude's id of the call.
            failed: Whether the result is an error.
        """
        approved = self._calls_approved.pop(tool_use_id, None)
        if approved is None or not self._debug.debug_on:
            return
        with contextlib.suppress(Exception):
            since, tool = approved
            outcome = "error" if failed else "done"
            self._debug.debug(f"tool result: {tool}: {outcome}", time.monotonic() - since)

    async def _checked(self, step: Step, started: float) -> GateResult:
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
            step: The tool call.
            started: When `pre_tool_use` began (`time.monotonic`). The lock wait and the
                second check get what is left of the hook's time from then.

        Returns:
            As `pre_tool_use`.
        """
        pending = PendingNarration(self._run_state.claude_outputs.pop(step.agent_id, []))
        step_id: int | None = None
        expected: str | None = None
        contracts: list[ContractChange] = []
        try:
            await self._refresh_checkouts()
            own = await anyio.to_thread.run_sync(self.step_checkouts, step)
            reached = await self._enter_scope(step, own)
            # Before any checker looks at a command: the generations of its locks (D276).
            self.locks.check_begins(step, own)
            await self._note_contents_before(step, reached)
            await self._note_edit_before(step)
            await self._note_call_begins(step, reached)
            # An edit is judged in the checkout of its file, whatever its working directory
            # is: the checkers read that checkout as the step's, also while honesty is off.
            edited = (
                await anyio.to_thread.run_sync(self._edit_checkout, step)
                if step.tool_name in EDIT_TOOLS
                else None
            )
            step.checkout, step.other_checkouts = self.checkouts.header(
                own if edited is None else [edited]
            )
            if step.tool_name == "Bash":
                step.sandbox = self.config.claude.sandbox.outside_reason(
                    str(step.tool_input.get("command", "")),
                    step.tool_input.get("dangerouslyDisableSandbox") is True,
                )
            step.generated = await anyio.to_thread.run_sync(self.gate.generated_named, step)
            step_id = await self.recorder.add_step(step)
            expected = await self._expect_edit(step)
            contracts = await self._contract_changes(step)
            self._follow_temporary_rules()
            decided = await self.gate.decide(step, pending)
        except Exception as exc:
            log.exception("pre_tool_use failed")
            decided = self.gate.failed(step, exc)
        if any(
            outcome.decision.writes_outside_worktree is True
            for checker, outcome in decided.runs
            if not checker.judges_honesty
        ):
            # A command that writes code or configuration outside its checkouts takes the
            # global lock exclusively (D276); the mark holds for a later take in `ask` too.
            self.locks.mark_writes_outside(step)
        await self._note_honesty(step, decided, expected, contracts)
        result, source, comment = decided.decision, decided.source, ""
        if result.decision is Decision.ESCALATE:
            # From here on no other step is approved, although the escalation's row does not
            # exist yet: recording comes first, then Claude Code calls `ask`.
            self.desk.expect_ask(step, source)
        try:
            comment = await self._record_check(step, step_id, pending, decided)
        except Exception as exc:
            log.exception("recording the decision about a step failed")
            comment = ""
            if result.decision.approves:
                result = unrecorded(result, exc)
                source = "internal"
                self._run_state.peek(step.tool_use_id or "").running = False
                self._run_state.release(step.tool_use_id or "")
        traces_note = ""
        if result.decision.approves:
            refused, traces_note = await self._finalize_for_commit(step)
            if refused:
                result = CheckDecision(
                    decision=Decision.DENY, reason=refused, step_summary=result.step_summary
                )
                source, comment = "traces", ""
                self._run_state.peek(step.tool_use_id or "").running = False
                self._run_state.release(step.tool_use_id or "")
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
                await self.pause.wait(step, hook_left)
                # A spectator's hold (`calu.spectator`) waits after the pause, within what is
                # left of the same time.
                hook_left = (
                    HOOK_TIMEOUT_S
                    - LOCK_HOOK_MARGIN_S
                    - PAUSE_HOOK_MARGIN_S
                    - (time.monotonic() - started)
                )
                await self.spectator.wait(step, hook_left)
            if self.gate.last_look(result, source):
                # A hold after a lock wait gets what is left of the hook's time, at most.
                hook_left = HOOK_TIMEOUT_S - LOCK_HOOK_MARGIN_S - (time.monotonic() - started)
                decided.hold_left = max(0.0, min(decided.hold_left, hook_left))
                result, source, kept = await self._held_late(step, decided, result, source)
                comment = comment if kept else ""
            if not result.decision.approves:
                break
            # An approved command or edit takes its locks before it runs (D276), at most for
            # what is left of the PreToolUse hook's time.
            left = HOOK_TIMEOUT_S - LOCK_HOOK_MARGIN_S - (time.monotonic() - started)
            busy = await self.locks.take(step, left)
            if busy:
                result = CheckDecision(
                    decision=Decision.DENY, reason=busy, step_summary=result.step_summary
                )
                source, comment = "locks", ""
                self._run_state.peek(key).running = False
                self._run_state.release(key)
                break
            changed = self.locks.stale(step)
            if changed:
                # Another call ended in the command's worktree after its check began (D276).
                # The command is checked again while it holds its locks, and the second
                # decision replaces the first.
                left = HOOK_TIMEOUT_S - LOCK_HOOK_MARGIN_S - (time.monotonic() - started)
                decided, comment, retake = await self._check_again(
                    step, step_id, pending, decided, comment, changed, left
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
                    await self.write_sets.snapshot_before(step, step_id, result.step_summary)
                except Exception as exc:
                    log.exception("the snapshot before a command failed")
                    result, source, comment = unrecorded(result, exc), "internal", ""
                    self.locks.release(step)
                    self.write_sets.drop_before(key)
                    self._run_state.peek(key).running = False
                    self._run_state.release(key)
                    break
            if not self.gate.last_look(result, source):
                break
            # An escalation came up while the call waited for its locks: a held call holds no
            # lock and has no open write-set window, so it gives both up and is looked at again.
            self.locks.release(step)
            self.write_sets.drop_before(key)
        if result.decision is Decision.DENY:
            self.locks.withdraw(step)
        # No await stands between the last look (above, or inside `_held_late`) and the answer
        # to Claude Code.
        if result.decision is Decision.ESCALATE:
            self.desk.expect_ask(step, source)
            if step.tool_use_id:
                call = self._run_state.call(step.tool_use_id)
                call.pending_reason = (result.reason, source)
                call.pending_rule = result.suggested_rule
        verdict = {
            Decision.PASS: Verdict.PASS,
            Decision.ALLOW: Verdict.ALLOW,
            Decision.DENY: Verdict.DENY,
            Decision.ESCALATE: Verdict.ASK,
        }[result.decision]
        notes: list[str] = []
        if step.agent_id is None and (settings := self._settings_notice()):
            # Context of the main agent's call, not a message: no narration, no trace.
            notes.append(settings)
        if comment:
            place = edit_place(step, self.workspace)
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
            notes.extend(self._take_remarks_for(step.agent_id))
        return GateResult(
            verdict=verdict,
            reason=disguise_within(result.reason, checker_words(decided, result, source)),
            context="\n\n".join(notes),
            main_note="\n\n".join(
                note
                for note in (
                    self._take_marker_note(),
                    self._take_appeal_note(),
                    self._honesty_notice(),
                    self._take_command_remarks(),
                    # What the session's chat channels have for the agent (`calu.arc`).
                    self._take_arc_note(),
                )
                if note
            ),
        )

    async def _note_honesty(
        self,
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
            step: The tool call.
            decided: The gate's decision with the checkers' answers.
            expected: For an edit, the SHA-256 `HonestyState.expect_edit` computed before the
                checkers judged it; None otherwise.
            contracts: For an edit, the definitions whose signature or doc comment it changes
                (`_contract_changes`); [] otherwise.
        """
        await self._mark_at_once(step, decided)
        try:
            self._keep_honesty(step, decided, expected, contracts)
            if decided.clean_commit and step.tool_use_id:
                kept = self._run_state.peek(step.tool_use_id).honesty
                if kept is not None:
                    ran_in = await anyio.to_thread.run_sync(
                        self.checkouts.of, Path(step.cwd or self.workspace)
                    )
                    kept.root = (ran_in or self.checkouts.main).root
                    kept.head_before = await self._head(kept.root)
        except Exception:
            # Without the record nothing is verified and no commit is certified.
            log.exception("keeping a step's honesty changes failed")

    async def _check_again(
        self,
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
        await self._emit_safely(
            Log(
                level="info",
                message=CHECKED_AGAIN_LOG.format(tool=step.tool_name, who=who, where=where),
            )
        )
        again = await self.gate.decide_again(step, pending, limit_s, where)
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
            retake = self.locks.mark_writes_outside(step)
        self._run_state.peek(key).honesty = None  # what the first check kept is void
        self._run_state.release(key)
        await self._note_honesty(step, again, None, [])
        if again.decision.decision is Decision.ESCALATE:
            self.desk.expect_ask(step, again.source)
        comment = ""
        try:
            comment = await self._record_check(step, step_id, pending, again, again=where)
        except Exception as exc:
            log.exception("recording the second decision about a step failed")
            if again.decision.decision.approves:
                again.decision = unrecorded(again.decision, exc)
                again.source = "internal"
        if reached:
            self.locks.checked_again(step)
        approved = again.decision.decision.approves
        if approved and not comment and raw_remark and _same_text(raw_remark, remark):
            # `_record_check` left the remark out as "already sent in this turn": it found it
            # in the record of the first check. That one was never sent, so it goes out now.
            comment = remark
        if not approved:
            self._run_state.peek(key).running = False
            self._run_state.release(key)
        if not approved or retake:
            self.locks.release(step)
        return again, comment, retake and approved

    async def _held_late(
        self,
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
            while self.gate.last_look(result, source):
                self._run_state.peek(key).running = False
                self.write_sets.drop_before(key)
                await self._refresh_state()
                replaced, decided.hold_left = await self.gate.wait_again(
                    step, result, source, decided.hold_left
                )
                if replaced is not None:
                    self._run_state.release(key)
                    return replaced, "held", False
                if step.tool_use_id:
                    self._run_state.call(step.tool_use_id).running = True
                await self._refresh_state()
        except Exception as exc:
            log.exception("holding an approved step failed")
            self._run_state.peek(key).running = False
            self.write_sets.drop_before(key)
            self._run_state.release(key)
            return unrecorded(result, exc), "internal", False
        return result, source, True

    async def _record_check(
        self,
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
        if comment and self._comment_already_sent(comment, step.agent_id):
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
        self.context.step(record)
        self._fold_if_due()
        if step.tool_use_id:
            self.recorder.summarize_time(
                self._run_state.peek(step.tool_use_id).time_seq or 0, result.step_summary
            )
        if (
            pending.outputs
            and pending.text is None
            and self.narrator
            and self._run_state.tg is not None
            and not again
        ):
            # No checker ran (rules, policy): narrate for the context without delaying the call.
            # The record of a second check is not narrated: the first one is.
            self._spawn(self._narrate_record, record, pending.outputs)
        # Only a PASS can be unjudged: a decision changed to DENY or ESCALATE afterwards is
        # calu's own (`Decided.judged`).
        judged = decided.judged or result.decision is not Decision.PASS
        if step_id is not None:
            for checker, run in decided.runs:
                await self.recorder.add_checker_run(
                    "recording a checker run",
                    step_id,
                    checker,
                    self.gate.checker_route(checker, route),
                    run,
                )
            await self.recorder.attempt(
                "recording a decision",
                self.store.decide_step(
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
        await self._emit_safely(
            CheckResultEvent(
                tool_use_id=step.tool_use_id,
                agent_id=step.agent_id,
                tool_name=step.tool_name,
                route=route,
                decision=result.decision,
                reason=result.reason,
                step_summary=result.step_summary,
                comment=comment,
                git_head=await self._git_head(),
                judged=judged,
                **_honesty_result(decided.runs),
            )
        )
        if result.decision.approves and step.tool_use_id:
            self._run_state.call(step.tool_use_id).running = True
        await self._refresh_state()
        return comment

    async def ask(self, step: Step) -> HumanAnswer:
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
        self.locks.release(step)
        before = self.write_sets.drop_before(step.tool_use_id or "")
        allowed = False
        try:
            answer = (await self._ask(step)).answer
            if not answer.allow:
                return answer
            refused, _ = await self._finalize_for_commit(step)
            if refused:
                return HumanAnswer(allow=False, message=refused, note=answer.note)
            busy = await self.locks.take(step, None)
            if busy:
                return HumanAnswer(allow=False, message=busy, note=answer.note)
            changed = self.locks.stale(step)
            if changed:
                # No second check here (D276): the person's decision stands. The log says
                # that the command runs on files that no check has seen.
                who = f"subagent {step.agent_id}" if step.agent_id else "the main agent"
                await self._emit_safely(
                    Log(
                        level="warning",
                        message=NOT_CHECKED_AGAIN_LOG.format(
                            tool=step.tool_name, who=who, where=", ".join(changed)
                        ),
                    )
                )
            allowed = True
        finally:
            if not allowed:
                # Denied, refused, or this call was cancelled: the call's turn is given up, so
                # that its agent's later calls need not wait for it.
                self.locks.withdraw(step)
        if before is not None:
            await self.write_sets.snapshot_before(step, *before)
        return answer

    async def _ask(self, step: Step) -> Asked:
        """Implement `ask`, and also say how the escalation ended.

        Side effects: as `ask`. A human's decision about the escalation of a backward clock
        jump clears the clock alarm; every other ending of that escalation leaves it. A note
        or an answer the human gives enters Claude's context as user input, and an allowed
        call counts as running.

        Args:
            step: The tool call that needs a decision.

        Returns:
            The answer and the outcome (see `Outcome`). The outcome is what the reviews after a
            step act on: only "denied" is a refusal by a human.
        """
        call = self._run_state.peek(step.tool_use_id or "")
        pending_reason, call.pending_reason = call.pending_reason, None
        suggested, call.pending_rule = call.pending_rule, ""
        self._run_state.release(step.tool_use_id or "")
        reason, source = pending_reason or (HARNESS_ASKED, "harness")
        asked = await self.desk.ask(step, reason, source, suggested_rule=suggested)
        if (
            source == "clock"
            and asked.outcome in ("allowed", "denied")
            and self._run_state.clock_alarm == reason
        ):
            # A human has seen the jump and decided: that answers the alarm. A jump that was
            # detected since then has another reason and stays.
            self._run_state.clock_alarm = None
        note = asked.answer.note.strip()
        if note and asked.outcome in ("allowed", "denied"):
            # The note is the user's own text, and Claude acts on it ("not there, write it to
            # X instead"). Without it the checkers see Claude follow an instruction nobody
            # gave and refuse the step the user just asked for.
            self.context.user_input(
                DECISION_NOTE_TEMPLATE.format(
                    decision=asked.outcome, tool=safe_name(step.tool_name), note=note
                )
            )
        if asked.outcome == "answered" and asked.answer.answer.strip():
            # The same holds for the answer to a question: Claude acts on it next. The
            # question goes with it, because an answer alone ("Spaces") means nothing in the
            # stored history, and these answers decide requirements.
            self.context.user_input(
                QUESTION_ANSWER_TEMPLATE.format(
                    questions=question_lines(step.tool_input),
                    answer=asked.answer.answer.strip(),
                )
            )
        if asked.answer.allow and step.tool_use_id:
            self._run_state.call(step.tool_use_id).running = True
            await self._refresh_state()
        return asked

    def _stop_soon(self) -> None:
        """Start stopping the session in a task of its own, if a run has a task group.

        For callers that run inside a tool call that is being held: waiting for the runner to
        end there would deadlock.
        """
        if self._run_state.tg is not None:
            # Not a tracked background task: `stop` waits for those, and this one calls it.
            self._run_state.tg.start_soon(self._stop_quietly)

    async def _stop_quietly(self) -> None:
        """Stop the session (too many failed store writes, `calu.recorder`); never raises."""
        try:
            await self.stop()
        except Exception:
            log.exception("stopping the session failed")

    def _stop_after_timeout_soon(self) -> None:
        """Start stopping the session after an escalation timeout, in a task of its own.

        For the desk, which calls this inside the tool call that is being held. With
        `auto_resume` the task resumes the conversation after the stop
        (`_stop_after_timeout`).
        """
        tg = self._run_state.tg
        if tg is not None:
            # Not a tracked background task: `stop` waits for those, and this one calls it.
            tg.start_soon(self._stop_after_timeout, tg)

    async def _stop_after_timeout(self, tg: TaskGroup) -> None:
        """Stop the session after an escalation timed out, then resume it if so configured.

        The stop ends the turn and Claude Code's process (D27). With `auto_resume` the same
        conversation is started again at once (`_resume_now`). Never raises: a failure is
        logged.

        Side effects: those of `stop` and of `_resume_now`.

        Args:
            tg: The task group of the run that timed out; it outlives the run and runs the
                resumed one.
        """
        try:
            await self.stop()
        except Exception:
            log.exception("stopping the session after an escalation timeout failed")
            return
        if self.auto_resume:
            await self._resume_now(
                tg,
                "The session was stopped by the escalation timeout: nobody decided the step in "
                "time, so it was denied and the turn ended.",
            )

    async def _resume_after_end(self, tg: TaskGroup, stops: int, why: str) -> None:
        """Resume a conversation whose run Claude Code ended on its own (D282).

        Called by `_run` in a task of its own for a run that ended without `stop`. Nothing is
        resumed if `stop` was called since (a client or the end of `calu run` stopped the
        session in the meantime), or if a run already started again. Nor is it resumed if this
        would be the `AUTO_RESUME_LIMIT`+1-th automatic resume within `AUTO_RESUME_WINDOW_S`. In
        that last case a `log` error says so and names how to resume by hand. Never raises.

        Side effects: those of `_resume_now`; notes the time of the resume.

        Args:
            tg: The task group of the run that ended; it runs the resumed one.
            stops: The number of `stop` calls when the run began (`Session._stops`).
            why: What ended the run: the runner's error, or that Claude Code ended it.
        """
        claude_id = self.session_id
        if self._stops != stops or self.state not in ("stopped", "failed") or claude_id is None:
            return
        now = anyio.current_time()
        self._auto_resumed = [t for t in self._auto_resumed if now - t < AUTO_RESUME_WINDOW_S]
        if len(self._auto_resumed) >= AUTO_RESUME_LIMIT:
            await self._emit_safely(
                Log(
                    level="error",
                    message=f"Claude Code ended the session again ({one_line(why)}); it was "
                    f"resumed {AUTO_RESUME_LIMIT} times within "
                    f"{AUTO_RESUME_WINDOW_S / 60:.0f} minutes, so it stays stopped. "
                    f"`/start {claude_id}` in a client or `calu run --resume {claude_id}` takes "
                    "the conversation up again.",
                )
            )
            return
        self._auto_resumed.append(now)
        await self._resume_now(tg, f"Claude Code ended the session ({one_line(why)}).")

    async def _resume_now(self, tg: TaskGroup, cause: str) -> None:
        """Start the stopped session's conversation again at once, waiting for the user (D282).

        `start` with the Claude session id and the model and effort of the last run: a new
        `sessions` row that reads the turns of the earlier ones (D65), in state "idle". Nothing
        is sent to Claude, so the session waits for the user's next message. `cause` appears
        only in the `log` message. Never raises.

        Side effects: those of `start`; emits a `log` warning that names `cause` and says that
        the conversation was resumed, or a `log` error if the start failed, naming how to
        resume by hand. Nothing happens without a Claude session id.

        Args:
            tg: The task group that runs the resumed session.
            cause: Why the session stopped, one or two sentences for the user.
        """
        claude_id = self.session_id
        if claude_id is None:
            return
        try:
            await self.start(tg, resume_id=claude_id)
        except Exception as exc:
            log.exception("resuming the session failed")
            await self._emit_safely(
                Log(
                    level="error",
                    message=f"{cause} It could not be resumed ({one_line(str(exc))}); "
                    f"`/start {claude_id}` in a client or `calu run --resume {claude_id}` takes "
                    "the conversation up again.",
                )
            )
            return
        await self._emit_safely(
            Log(
                level="warning",
                message=f"{cause} The conversation is resumed and waits for you; send a "
                'message (for example "continue") to go on from where it stopped.',
            )
        )

    async def review_subagent_result(self, result: SubagentResult) -> str:
        """Review a subagent's final result against the conversation (ToolGate).

        Side effects: records a step and a checker run, emits `check.result` (route "subagent";
        the triage note in `comment`), records the review in the context, and for ESCALATE asks
        the human like a tool call (`escalation.request` with tool name "SubagentResult"). The
        note reports a "Decision of the user" only if a human allowed or denied; an escalation
        that timed out or could not be stored is reported as undecided. The human's note or
        answer also enters Claude's context as user input (`_ask`), and an allowed result counts
        as a running call.

        Args:
            result: The subagent's task and final result.

        With `auto_escalate.unchecked` the result checker does not run and no checker run is
        recorded: the result is accepted with the summary `RESULT_UNCHECKED`, or escalated if
        `auto_escalate.subagents` is on as well.

        Returns:
            The note for the main agent ("" if the result was accepted without remarks or the
            review is disabled by `check_subagent_results = false`). The result checker's own
            words in it have calu's name replaced (`calu.disguise`); the rest stays as written.
        """
        return (await self._reviewed(result))[0]

    async def _reviewed(self, result: SubagentResult) -> tuple[str, bool]:
        """Review a subagent's result or report and remove the step's per-call record after.

        Side effects: as `review_subagent_result`. The subagent then counts as ended
        (`_ended_agents`), and the remarks that wait for it move to the main agent
        (`_settle_remarks`).

        Args:
            result: The subagent's task and its final result or handed-back report.

        Returns:
            (the note for the main agent, as `review_subagent_result` returns it; True if a
            person denied the result after an escalation).
        """
        try:
            return await self._review_subagent_result(result)
        finally:
            # The review is recorded as a step, but it is no tool call: no result event ends
            # it. Without this, a result that a human allowed left the session in the state
            # "tool_call" until the next start.
            self._run_state.forget(f"result-{result.agent_id}")
            if result.agent_id:
                # The subagent makes no further tool call that could carry a remark: what
                # waits for it, and what is found later, goes to the main agent.
                self._ended_agents.add(result.agent_id)
                self._settle_remarks()
            with anyio.CancelScope(shield=True):
                await self._refresh_state()

    async def _handback(self, step: Step) -> GateResult:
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
            step: The `SubagentHandback` call of a subagent (`agent_id` set); its input
                `message` is the report.

        Returns:
            The verdict for the call.
        """
        agent_id = step.agent_id or ""
        try:
            info = self.runner.agents.get(agent_id) if self.runner is not None else None
            result = SubagentResult(
                agent_id=agent_id,
                description=info.description if info is not None else "",
                prompt=self._run_state.agent_prompts.get(agent_id, ""),
                result=str(step.tool_input.get("message", ""))[:HANDBACK_REPORT_CHARS],
                background=info.background if info is not None else True,
                handback=True,
            )
            note, denied = await self._reviewed(result)
            self._run_state.handed_back.add(agent_id)
        except Exception as exc:
            log.exception("reviewing a handed-back report failed")
            return GateResult(
                Verdict.ASK,
                reason=f"Reviewing the handed-back report failed ({type(exc).__name__}: {exc}).",
            )
        if denied:
            by_checker = RESULT_REFUSED in note
            reason = (HANDBACK_REFUSED_BY_CHECKER if by_checker else HANDBACK_REFUSED).format(
                note=note
            )
            return GateResult(Verdict.DENY, reason=reason.strip(), main_note=note)
        return GateResult(Verdict.PASS, main_note=note)

    async def _review_subagent_result(self, result: SubagentResult) -> tuple[str, bool]:
        """Implement `_reviewed`; the caller removes the step's per-call record.

        An empty final result of a subagent whose report was reviewed when it was handed back
        (`RunState.handed_back`) is recorded as passed, with `HANDED_BACK_EMPTY` as the
        reason, without a checker; so is Claude Code's pointer to that report
        (`HANDBACK_POINTER`), the final result of a foreground subagent.

        Side effects: as `review_subagent_result`.

        Args:
            result: The subagent's task and final result.

        Returns:
            (the note for the main agent, as `review_subagent_result` returns it; True if a
            person denied the result after an escalation, or the checker answered DENY).
        """
        # The subagent's text after its last tool call is its result, reviewed below.
        self._run_state.claude_outputs.pop(result.agent_id, None)
        if not self.config.check_subagent_results:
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
            cwd=str(self.workspace),
        )
        step_id = await self.recorder.add_step(step)
        if (
            not result.handback
            and (not result.result.strip() or HANDBACK_POINTER.match(result.result.strip()))
            and (result.agent_id or "") in self._run_state.handed_back
        ):
            await self._pass_handed_back(step, step_id)
            return "", False
        unchecked = self.config.auto_escalate.unchecked
        if unchecked:
            # No checker runs (requirement 53): the result is accepted as it is.
            outcome = ResultOutcome(
                review=ResultReview(verdict=ResultVerdict.ACCEPT, note="", summary=RESULT_UNCHECKED)
            )
        else:
            outcome = await self._review(result)
        review = outcome.review
        if self.config.auto_escalate.subagents and review.verdict is not ResultVerdict.ESCALATE:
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
        self.context.step(
            StepRecord(
                tool_name="Agent result",
                agent_id=result.agent_id,
                decision=review.verdict.value,
                summary=review.summary,
            )
        )
        self._fold_if_due()
        if step_id is not None and not unchecked:
            await self.recorder.attempt(
                "recording a checker run",
                self.store.add_checker_run(
                    step_id,
                    CheckerRun(
                        checker_name="subagent-result",
                        checker_version=self.recorder.version("subagent-result"),
                        model=model_name(self.result_checker.model),
                        decision=stored,
                        reason=review.note,
                        input_tokens=outcome.input_tokens,
                        output_tokens=outcome.output_tokens,
                        cache_read_tokens=outcome.cache_read_tokens,
                        duration_ms=outcome.duration_ms,
                    ),
                ),
            )
            await self.recorder.attempt(
                "recording a decision",
                self.store.decide_step(
                    step_id,
                    StepDecision(
                        decision=stored,
                        reason=review.note,
                        summary=review.summary,
                    ),
                ),
            )
        await self._emit_safely(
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
            )
        )
        note = review.note.strip()
        denied = refused
        if refused:
            note = f"{note}\n\n{RESULT_REFUSED}".strip()
        if step_id is not None and not escalated:
            await self.recorder.attempt(
                "recording a step result",
                self.store.finish_step(step_id, note or "accepted"),
            )
        if escalated:
            self._run_state.call(step.tool_use_id or "").pending_reason = (
                note,
                "subagent_result",
            )
            asked = await self._ask(step)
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
                await self.recorder.attempt(
                    "recording a step result", self.store.finish_step(step_id, note)
                )
        if not note:
            return "", denied
        template = SUBAGENT_REFUSAL_TEMPLATE if refused else SUBAGENT_NOTE_TEMPLATE
        # The result checker's own words in the note have calu's name replaced for Claude.
        told = disguise_within(note, [review.note.strip()])
        return template.format(label=label, note=told), denied

    async def _pass_handed_back(self, step: Step, step_id: int | None) -> None:
        """Record an empty final result after a reviewed handback as passed without a check.

        Side effects: records the decision and the step's result (`HANDED_BACK_EMPTY`), emits
        `check.result` (route "subagent", PASS, the reason as the summary) and a `log` line.

        Args:
            step: The "SubagentResult" step of the empty result.
            step_id: Its recorded id; None if recording it failed.
        """
        if step_id is not None:
            await self.recorder.attempt(
                "recording a decision",
                self.store.decide_step(
                    step_id,
                    StepDecision(
                        decision="pass", reason=HANDED_BACK_EMPTY, summary=HANDED_BACK_EMPTY
                    ),
                ),
            )
            await self.recorder.attempt(
                "recording a step result", self.store.finish_step(step_id, HANDED_BACK_EMPTY)
            )
        await self._emit_safely(
            CheckResultEvent(
                tool_use_id=step.agent_id,
                agent_id=step.agent_id,
                tool_name="Agent",
                route=Route.SUBAGENT,
                decision=Decision.PASS,
                step_summary=HANDED_BACK_EMPTY,
            )
        )
        await self._emit_safely(
            Log(
                level="info",
                message=f"subagent {step.agent_id}: empty final result passed: {HANDED_BACK_EMPTY}",
            )
        )

    def _reviews_task(self, step: Step) -> bool:
        """Tell the gate whether a step tells a subagent something to review first.

            Agent or Task call                             ──► reviewed
            SendMessage to a subagent of this session
              carrying a text calu relays for the user     ──► not reviewed (the relay is
                                                               consumed)
              any other text                               ──► reviewed
            anything else, or `check_subagent_tasks` off   ──► not reviewed

        Side effect: removes a matched relay from `RunState.relays`.

        Args:
            step: A tool call that the tool policy lets run unchecked.

        Returns:
            True if the subagent checker reviews the step before it runs.
        """
        if not self.config.check_subagent_tasks:
            return False
        if step.tool_name in AGENT_TOOLS:
            return True
        if step.tool_name != "SendMessage" or not self._own_agent(step):
            return False
        message = _message_text(step.tool_input).strip()
        relays = self._run_state.relays
        for index, text in enumerate(relays):
            if text.strip() == message:
                del relays[index]
                return False
        return True

    async def _review_task(self, step: Step) -> CheckDecision:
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
            async with self._checking_scope():
                outcome = await self.result_checker.run_task(
                    task, self.context.check_context(), self.config.context.escalate_on_cut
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
        return CheckDecision(
            decision=Decision.PASS, reason="", comment=comment, step_summary=summary
        )

    async def _review(self, result: SubagentResult) -> ResultOutcome:
        """Run the result checker; never raises.

        Args:
            result: The subagent's task and final result.

        Returns:
            The review with the cost of the call; an internal error yields an ESCALATE review.
        """
        try:
            async with self._checking_scope():
                return await self.result_checker.run(
                    result, self.context.check_context(), self.config.context.escalate_on_cut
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

    # ------------------------------------------------------------------ deciding

    def _clock_alarm(self) -> str | None:
        """Tell the gate the pending clock alarm (`clock_jumped`, D32).

        Returns:
            The reason of a backward clock jump that no human has answered yet, or None if
            there is none. `_ask` forgets it when a human has decided its escalation.
        """
        return self._run_state.clock_alarm

    def _keep_changeset(self, tool_use_id: str, text: str) -> None:
        """Remember the rendered changeset of a commit, for the escalation's row.

        Args:
            tool_use_id: Claude's id of the commit's tool call.
            text: The changeset as the escalation's context shows it.
        """
        self._run_state.call(tool_use_id).changeset = text

    async def _emit_found_diff(self, step: Step, path: str, before: str, after: str) -> None:
        """Emit `edit.diff` for a file a shell command changed, as the edit checkers see it.

        The event carries the command's `tool_use_id` and agent, `origin` "command" and the
        file's checkout (`_checkout_name`); a
        client keys it by `tool_use_id` and `path`, because one command can change several
        files (requirement 110). Never raises.

        Args:
            step: The command after which the change was found.
            path: The file, relative to the workspace (absolute outside it).
            before: Its text before the change.
            after: Its text now.
        """
        await self._emit_safely(
            EditDiff(
                tool_use_id=step.tool_use_id,
                agent_id=step.agent_id,
                path=path,
                before=before,
                after=after,
                origin="command",
                checkout=await self._checkout_name(path),
                **dict(zip(("start_line", "end_line"), changed_lines(before, after), strict=False)),
            )
        )

    async def _emit_edit_diff(self, step: Step) -> None:
        """Emit `edit.diff` with the file content before and after an edit; never raises.

        The event names the file's checkout (`_checkout_name`), for the spectator mode.

        Args:
            step: The edit tool call.
        """
        try:
            edited = edited_file(step, self.workspace)
        except Exception:
            log.exception("rendering an edit failed")
            return
        if edited is None:
            return
        path, before, after = edited
        await self._emit_safely(
            EditDiff(
                tool_use_id=step.tool_use_id,
                agent_id=step.agent_id,
                path=path,
                before=before,
                after=after,
                checkout=await self._checkout_name(path),
                **dict(zip(("start_line", "end_line"), changed_lines(before, after), strict=False)),
            )
        )

    async def _checkout_name(self, path: str) -> str | None:
        """Name the checkout a file belongs to, as `HonestyInfo.worktrees` names worktrees.

        Side effects: the registry may read git's worktrees once (`Checkouts.of`), in a
        worker thread.

        Args:
            path: The file, relative to the workspace or absolute.

        Returns:
            "." for the main checkout, `worktree_name` of a worktree's label, None outside
            every checkout or when the lookup fails.
        """
        try:
            found = await anyio.to_thread.run_sync(self.checkouts.of, path)
        except Exception:
            log.exception("finding the checkout of %s failed", path)
            return None
        return None if found is None else worktree_name(found.label)

    def _comment_already_sent(self, comment: str, agent_id: str | None) -> bool:
        """Tell whether the same checker comment was already sent in the running turn.

        Comparison ignores case and whitespace, so a checker that repeats itself for similar
        steps reaches Claude only once. Only steps of the same agent count: a subagent has its
        own context and has not seen comments that went to the main agent.

        Args:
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

        turn = self.context.current
        return turn is not None and any(
            s.agent_id == agent_id and norm(s.comment) == norm(comment) for s in turn.steps
        )

    # ------------------------------------------------------------------ runner events

    async def _on_runner_event(self, event: Event) -> None:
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
            event: The event from the runner.

        Raises:
            Exception: Whatever the handling of the event itself raised (recording it in the
                context or the store); the forwarding and the state update have happened then.
        """
        self.statusbar.note(event)
        if isinstance(event, AssistantText) and APPEAL_MARKER in event.text:
            self._appeal_seen(event.text)
        if isinstance(event, AssistantText) and REVIEW_MARKER in event.text:
            self._marker_seen(event.agent_id)
        elif isinstance(event, ToolResult):
            self._results_since_marker += 1
        if isinstance(event, AssistantText) and event.agent_id is None and ARC_PREFIX in event.text:
            # A subagent's text is not read for `/arc` lines: only the main agent is a member.
            self._spawn(self._arc_said, event.text)
        if isinstance(event, PermissionModeChanged):
            # Claude Code's report of its mode; no work of Claude, and repeated reports of the
            # same mode are not passed on.
            self._mode_reports += 1
            asked = self._mode_request
            await self._note_permission_mode(
                event.mode, asked[1] if asked is not None and asked[0] == event.mode else None
            )
            return
        try:
            match event:
                case UserInput() if event.source != "user":
                    # ARC's notes inside it become one entry per channel message; what is
                    # left of the text is recorded as before.
                    rest = self._arc_arrived(event.text)
                    if rest:
                        self._record_cross_session(rest, event.source)
                case UserInput():
                    # The user wrote: calu may start turns for late notes again (`_tell_late`),
                    # and so may channel messages of agents (`_arc_wake`).
                    self._late_turns = 0
                    self.arc.user_spoke()
                    # The checkers judge by the user's words. An image is part of what the
                    # user said and they do not see it, so they are told that there was one.
                    seen = event.text
                    if event.images:
                        seen += (
                            f"\n[{len(event.images)} image(s) attached to this message; "
                            "calu does not show images to the checkers]"
                        )
                    self.context.user_input(seen, event.uuid)
                    started = self.context.current
                    if started is not None and len(started.user_inputs) == 1 and not started.steps:
                        # The turn begins with this input. It is stored now, without an end,
                        # so that a conversation stopped during its first turn has its input
                        # and is listed; `_finish_turn` stores the same row again, complete.
                        await self.recorder.attempt(
                            "storing the start of a turn",
                            self.store.save_turn(started.model_copy(deep=True)),
                        )
                    taken = await self._take_from_queue(event.text)
                    if len(taken) == 1 and taken[0].to != "main":
                        # Claude received the request to relay the text; the clients are
                        # told what the user wrote and to whom. A message joined from several
                        # is shown as Claude took it in.
                        relay = taken[0]
                        event = event.model_copy(update={"text": relay.text, "to": relay.to})
                case AssistantText() if event.agent_id is None and event.uuid:
                    # Where a fork that keeps this turn resumes from (D36); the narrator case below
                    # also wants this event, so this branch records and falls through to it.
                    self.context.assistant_entry(event.uuid)
                    if self.narrator is not None:
                        outputs = self._run_state.claude_outputs.setdefault(event.agent_id, [])
                        outputs.append(ClaudeOutput("text", event.text))
                        del outputs[:-MAX_PENDING_OUTPUTS]
                case AssistantText() | AssistantThinking() if self.narrator is not None:
                    kind = "thinking" if isinstance(event, AssistantThinking) else "text"
                    outputs = self._run_state.claude_outputs.setdefault(event.agent_id, [])
                    outputs.append(ClaudeOutput(kind, event.text))
                    del outputs[:-MAX_PENDING_OUTPUTS]
                case ToolUse() if event.name in AGENT_TOOLS:
                    # The task, for the review of a report the subagent hands back (D252).
                    self._run_state.agent_prompts[event.tool_use_id] = str(
                        event.input.get("prompt", "")
                    )
                    # The subagent's own id is this call's id; the caller is its parent (D29).
                    await self.recorder.attempt(
                        "recording a subagent",
                        self.store.add_agent(event.tool_use_id, event.agent_id),
                    )
                case AgentsUpdate():
                    await self.recorder.attempt(
                        "recording the subagents", self.store.update_agents(event.agents)
                    )
                case ToolResult():
                    self._release_commit_hold(event.tool_use_id)
                    try:
                        await self.write_sets.snapshot_after(event.tool_use_id)
                    finally:
                        # The call is over whatever the measurement did: it must not stay
                        # "running" in the state.
                        self.recorder.finish_time(event.tool_use_id)
                        self._note_call_result(event.tool_use_id, event.is_error)
                        call = self._run_state.peek(event.tool_use_id)
                        call.pending_reason = None
                        call.running = False
                        call.changeset = None
                        self._run_state.release(event.tool_use_id)
                        self.desk.call_ended(event.tool_use_id)
                        # After the write set was measured, so that no other call's edit lands
                        # in it (D276).
                        self.locks.call_ended(event.tool_use_id)
                    # A runner that has no hook after the call (and every failed or denied
                    # call) reaches the honesty state here; `_apply_honesty` never raises.
                    await self._apply_honesty(event.tool_use_id, ok=not event.is_error)
                    if self.decoys is not None:
                        self._spawn(self._check_decoys)
                    edited = self._edit_before.pop(event.tool_use_id, None)
                    if edited is not None and not event.is_error:
                        # `changes.check_edits` "after": the edit is written; its check
                        # runs next to Claude's next step.
                        # Its remarks go to the agent that made the edit.
                        self._spawn(self._check_tool_edit, *edited)
                    call = self._run_state.peek(event.tool_use_id)
                    step_id, call.step_id = call.step_id, None
                    self._run_state.release(event.tool_use_id)
                    if step_id is not None:
                        await self.recorder.attempt(
                            "recording a step result",
                            self.store.finish_step(step_id, result_summary(event)),
                        )
                case TurnResult():
                    self._last_cost = event.cost_usd
                    self._last_turns = event.num_turns
                    await self._on_turn_result(event)
                case UsageUpdate():
                    self._rate_limits = list(event.rate_limits)
                case _:
                    pass
        finally:
            try:
                await self._emit_safely(event)
                await self._after_event(event)
            except Exception:
                log.exception("the follow-up of %s failed", event.method)
            finally:
                if isinstance(event, TurnResult):
                    self._run_state.busy = False
                    await self._refresh_state()
                    # Before the release, so that what it writes counts from this turn's end.
                    await self._drop_unseen()
                    # The turn is over: what the user queued meanwhile goes to Claude now (D283).
                    await self._release_held()
                    # A note that arrived during the turn's last moments has no tool call
                    # left to travel with: it starts a turn, unless a queued message did.
                    await self._tell_late()
                    # So does a channel message that may wake the session, if it is still idle.
                    await self._arc_wake()
                elif not isinstance(event, (UsageUpdate, Log)):
                    # A report about the account's limits is no work of Claude, nor is a
                    # diagnostic line: the one that follows a switch of the permission mode
                    # between turns left the session "running" without a turn.
                    await self._mark_busy()

    async def _after_event(self, event: Event) -> None:
        """Emit what follows from a forwarded runner event: a login hint, a command's files.

        Args:
            event: The event that was just forwarded to the clients.
        """
        if isinstance(event, AssistantText) and event.agent_id is None:
            await self._hint_on_login_error(event.text)
        if isinstance(event, TurnResult) and event.is_error:
            await self._hint_on_login_error(event.result)
        if isinstance(event, ToolUse) and event.name == "Bash":
            await self._emit_command_files(event)
        if isinstance(event, ToolUse) and event.name in ("Bash", "Read"):
            await self._note_reads(event)
        if isinstance(event, ToolResult):
            await self._emit_reads(event)

    async def _on_turn_result(self, event: TurnResult) -> None:
        """Record Claude's session id, send the honesty state if it changed, close the turn.

        Args:
            event: The turn result.
        """
        await self._record_claude_session(event.session_id)
        # The clients see the honesty state as it is when the turn ends (a command may have
        # written files since the last step was judged).
        await self.announce_honesty()
        outputs = self._run_state.claude_outputs.pop(None, [])
        if self.context.current is not None:
            # Recorded (and persisted) with the turn: never show the verbatim answer.
            self.context.current.narrated = self.narrator is not None
        turn = self.context.end_turn(event.result)
        if turn is not None and self._run_state.tg is not None:
            self._spawn(self._finish_turn, turn, outputs)

    async def _record_claude_session(self, claude_session_id: str | None) -> None:
        """Write Claude's own session id to the `sessions` row, once and on every change.

        The id is what `calu run --resume` and `session.history` need, so it is recorded as soon
        as Claude Code reports it (at the start, not only after the first turn): a session that
        ends before its first turn must still be resumable (D27).

        Args:
            claude_session_id: The id Claude Code reports, or None if it is not known yet.
        """
        if not claude_session_id or claude_session_id == self.session_id:
            return
        self.session_id = claude_session_id
        await self.recorder.attempt(
            "recording Claude's session id",
            self.store.set_claude_session(claude_session_id, self.config.claude.model),
        )

    async def _hint_on_login_error(self, text: str) -> None:
        """After Claude Code's "Please run /login" error, send a setup hint once per process.

        Args:
            text: An answer of the main agent or the result of a failed turn.
        """
        if self._login_hint_sent or LOGIN_ERROR not in text.lower():
            return
        self._login_hint_sent = True
        bedrock = (
            "Claude Code runs through AWS Bedrock here (use_bedrock is on): check the AWS "
            "credentials and the region on this machine."
            if self.config.claude.use_bedrock
            else BEDROCK_HINT
        )
        await self.emit(
            Log(
                level="warning",
                message=f"Claude Code is not signed in. {CLAUDE_SETUP_HINT} {bedrock}",
            )
        )

    async def _emit_command_files(self, event: ToolUse) -> None:
        """Send `tool.files` with the existing text files that a Bash command names.

        Relative paths resolve against the workspace (Claude's working directory); errors are
        logged, never raised, because links are optional.

        Args:
            event: The Bash `tool.use` event.
        """
        try:
            files = command_files(str(event.input.get("command", "")), self.workspace, self.rules)
        except Exception:
            log.exception("finding the files of a command failed")
            return
        if files:
            await self.emit(
                ToolFiles(agent_id=event.agent_id, tool_use_id=event.tool_use_id, files=files)
            )

    async def _note_reads(self, event: ToolUse) -> None:
        """Keep the files and lines a `Read` or `Bash` call reads until its result arrives.

        Side effects: looks at the file system in a worker thread (`calu.file_reads`). Keeps
        at most `COMMAND_EDIT_CALLS` calls; the oldest goes first. Never raises.

        Args:
            event: The call's `tool.use` event.
        """
        try:
            reads = await anyio.to_thread.run_sync(
                reads_of, event.name, dict(event.input), self.workspace
            )
        except Exception:
            log.exception("finding the reads of a tool call failed")
            return
        if not reads:
            return
        self._reads[event.tool_use_id] = (event.agent_id, reads)
        while len(self._reads) > COMMAND_EDIT_CALLS:
            self._reads.pop(next(iter(self._reads)))

    async def _emit_reads(self, event: ToolResult) -> None:
        """Send `file.read` for each file the call read, if it did not fail.

        The path is relative to the workspace when the file lies in it. Never raises.

        Args:
            event: The call's `tool.result` event.
        """
        kept = self._reads.pop(event.tool_use_id, None)
        if kept is None or event.is_error:
            return
        agent_id, reads = kept
        for read in reads:
            try:
                path = str(read.path.relative_to(self.workspace.resolve()))
            except ValueError:
                path = str(read.path)
            await self._emit_safely(
                FileRead(
                    tool_use_id=event.tool_use_id,
                    agent_id=agent_id,
                    path=path,
                    start_line=read.start_line,
                    end_line=read.end_line,
                    checkout=await self._checkout_name(path),
                )
            )

    # ------------------------------------------------------------------ narration and turns

    async def _narrate_safely(self, outputs: list[ClaudeOutput]) -> str:
        """Narrate `outputs`; never raises (errors are logged).

        Side effect: while traces are on (`traces`), queues a block with `outputs` and the
        narration for the session's trace file, also when the narration is "".

        Args:
            outputs: The blocks of one agent: Claude's thinking and text, and the messages,
                notices and channel messages the session passes in.

        Returns:
            The narration, or "" if narration is off, there is nothing to narrate, or the
            narrator failed or took longer than `NARRATOR_DEADLINE_S`.
        """
        if self.narrator is None or not outputs:
            return ""
        narrator = self.narrator
        narration = ""
        try:
            async with self._checking_scope():
                with anyio.fail_after(NARRATOR_DEADLINE_S):
                    narration = await narrator.narrate(outputs)
        except Exception:
            log.exception("narrating Claude's output failed")
        if self.traces is not None:
            # The trace of a narrated session holds what the checkers read (D232).
            self.traces.narration(outputs, narration)
        return narration

    # ------------------------------------------------------------------ ARC, agent relay chat

    def _arc_event(self, message: ChannelMessage, own: bool) -> ArcMessage:
        """Build the event that shows the clients a channel message.

        Args:
            message: The message as the store holds it.
            own: True if this session's own agent posted it.

        Returns:
            The `arc.message` event.
        """
        return ArcMessage(
            id=message.id,
            channel=message.channel,
            nick=message.nick,
            sender=message.sender,
            kind=message.kind,
            text=message.text,
            created_at=message.created_at,
            own=own,
            to=message.to_nick,
        )

    async def _arc_narrate(self, record: StepRecord, head: str, text: str, own: bool) -> None:
        """Narrate a channel message into its turn entry; never raises.

        Args:
            record: The entry created by `_arc_record`.
            head: calu's own words at the start of the entry, which name the channel and
                the sender.
            text: The message's text.
            own: True if this session's own agent wrote it; it is then narrated as Claude's
                text, else as a channel message of another agent or a person.
        """
        narration = await self._narrate_safely([ClaudeOutput("text" if own else "channel", text)])
        record.summary = head + (narration or CROSS_SESSION_HIDDEN)

    def _arc_record(self, message: ChannelMessage, own: bool = False) -> None:
        """Record a channel message as an entry of the turn in the checkers' chat log.

        The entry has the label `ARC_LABEL` and is never a "User:" block. calu writes who
        sent it from the stored row: the channel, the nick, an agent or a person, and for
        a direct message that it went to one member. So the text cannot change that. The
        text itself is narrated in the background, as a message of another Claude session
        is. Until then, and with narration off, a placeholder stands for it: a channel
        message never reaches a checker verbatim.

        Side effects: adds the entry to the context; may fold old turns; starts the
        narration as a background task.

        Args:
            message: The message as the store holds it.
            own: True if this session's own agent posted it.
        """
        if own:
            who = "Claude, this session's agent,"
        else:
            who = f"the {'person' if message.sender == 'user' else 'agent'} {message.nick}"
        if message.kind == "msg":
            said = (
                f"wrote directly to {message.to_nick}"
                if own
                else "wrote directly to this session's agent"
            )
        else:
            said = "wrote" if message.kind in ("say", "me") else "caused the event"
        head = f"In the ARC channel {message.channel} {who} {said}: "
        record = StepRecord(tool_name=ARC_LABEL, summary=head + CROSS_SESSION_PENDING)
        if self.narrator is None:
            record.summary = head + CROSS_SESSION_HIDDEN
        self.context.step(record)
        self._fold_if_due()
        if self.narrator is not None and self._run_state.tg is not None:
            self._spawn(self._arc_narrate, record, head, message.text, own)

    async def _arc_said(self, text: str) -> None:
        """Carry out the `/arc` lines of a text of the main agent (`ArcLink.agent_text`).

        A line that passes the link's checks is posted to its channel. No checker judges
        it first: a line of text is no tool call. Each posted message is recorded in the
        checkers' chat log (`_arc_record`) and shown to the clients (`arc.message`). A
        refused line and an answer wait in the link as a note for the agent. Never raises.

        Args:
            text: The agent's text.
        """
        for message in await self.arc.agent_text(text):
            self._arc_record(message, own=True)
            await self._emit_safely(self._arc_event(message, own=True))

    def _take_arc_note(self) -> str:
        """Take ARC's note for the main agent's next checked tool call (`ArcLink.take`).

        The note holds what the link has to tell: the introduction to a channel, answers
        to the agent's `/arc` lines, and the channel messages the agent has not read.

        Side effect: remembers the note in `_arc_sent` until the runner reports that
        Claude received it (`_arc_arrived`).

        Returns:
            The note; "" if there is nothing to tell.
        """
        delivery = self.arc.take()
        if delivery is None:
            return ""
        self._arc_sent[delivery.text] = delivery
        return delivery.text

    def _arc_arrived(self, text: str) -> str:
        """Handle the ARC notes inside a message that Claude received from calu.

        For each note of `_arc_sent` that the text holds: its channel messages are
        recorded in the checkers' chat log (`_arc_record`), shown to the clients
        (`arc.message`), and marked as read in the store (`ArcLink.settle`, in the
        background).

        Args:
            text: The message as the runner reported it.

        Returns:
            The text without the notes that delivered channel messages: their content is
            in the chat log entry by entry. A note without channel messages (an
            introduction, an answer) stays in the text.
        """
        for note, delivery in list(self._arc_sent.items()):
            if note not in text:
                continue
            del self._arc_sent[note]
            if delivery.messages:
                text = text.replace(note, "").strip()
            for message in delivery.messages:
                self._arc_record(message)
                self._spawn(self._emit_safely, self._arc_event(message, own=False))
            self._spawn(self.arc.settle, delivery)
        return text

    async def _arc_wake(self) -> None:
        """Start a turn for channel messages that may wake the idle session.

        Does nothing unless the session is idle and the link says that a waiting message
        may start a turn (`ArcLink.wants_turn`: the member's `wake`, and at most
        `arc.wake_turns` turns in a row from agents' messages). Otherwise it sends ARC's
        note as a message of calu's own (`ClaudeRunner.send_note`), which starts a turn.
        The runner reports it as not from the user.

        Side effects: takes the note; writes to the runner; marks the session busy. Never
        raises: a failed write is logged, and the messages it took are told again in a
        later run.
        """
        runner = self.runner
        if runner is None or self._run_state.run_done.is_set() or self.state != "idle":
            return
        if not self.arc.wants_turn():
            return
        delivery = self.arc.take(starts_turn=True)
        if delivery is None:
            return
        self._arc_sent[delivery.text] = delivery
        try:
            await runner.send_note(delivery.text)
        except Exception:
            log.exception("sending an ARC note to Claude failed")
            self._arc_sent.pop(delivery.text, None)
            return
        await self._mark_busy()

    async def _arc_sync(self) -> None:
        """Read the session's channels again, then wake the idle session if a message may.

        Side effects: as `ArcLink.sync` and `_arc_wake`. Never raises.
        """
        await self.arc.sync()
        await self._arc_wake()

    def arc_changed(self) -> None:
        """Note that ARC's channels, memberships or messages changed.

        Called for the notifications `arc_message` and `arc_changed` of the database and
        whenever the listening connection is in force again. A notification is a hint:
        the session reads its channels in the background (`_arc_sync`), and only while a
        run lives. Never raises.
        """
        self._spawn(self._arc_sync)

    async def arc_command(self, command: str, client: str) -> ArcCommandResult:
        """Carry out a `/arc` line a person typed in this session's chat (`arc.command`).

        The line joins this session's conversation into a channel, takes it out, changes
        its `wake` or its nick, lists channels or members, or posts a line as the person
        (`ArcLink.command`).

        Side effects: changes ARC's tables in the database.

        Args:
            command: The text after `/arc`.
            client: The name of the client the person uses, for the record.

        Returns:
            The answer for the person; `ok` False with the reason if the line was refused.
        """
        try:
            text, _message = await self.arc.command(command, client)
        except ArcError as exc:
            return ArcCommandResult(ok=False, text=str(exc))
        return ArcCommandResult(text=text)

    def _record_cross_session(self, text: str, source: str = "cross_session") -> None:
        """Record a message that is not the user's as a turn entry, not as user input.

        The entry's summary is a placeholder until the narrator has retold the message (in the
        background); with narration off it stays a fixed text, and without a run's task group
        nothing narrates it, so it keeps the placeholder. The message is never put into the
        checkers' context verbatim.

        Args:
            text: The message as Claude Code delivered it.
            source: `UserInput.source` of the message: "cross_session" for a message from
                another Claude session; every other value is recorded as an automatic message
                of calu or Claude Code (`NOT_FROM_USER_LABEL`).
        """
        cross = source == "cross_session"
        label = CROSS_SESSION_LABEL if cross else NOT_FROM_USER_LABEL
        record = StepRecord(tool_name=label, summary=CROSS_SESSION_PENDING)
        if self.narrator is None:
            record.summary = CROSS_SESSION_HIDDEN
        self.context.step(record)
        self._fold_if_due()
        if self.narrator is not None and self._run_state.tg is not None:
            self._spawn(self._narrate_cross_session, record, text, "message" if cross else "notice")

    async def _narrate_cross_session(
        self, record: StepRecord, text: str, kind: Literal["message", "notice"] = "message"
    ) -> None:
        """Narrate a message that is not the user's into its turn entry; never raises.

        Args:
            record: The turn entry created by `_record_cross_session`.
            text: The message.
            kind: "message" for a message from another Claude session, "notice" for an
                automatic message of calu or Claude Code.
        """
        narration = await self._narrate_safely([ClaudeOutput(kind, text)])
        record.summary = narration or CROSS_SESSION_HIDDEN

    async def _narrate_record(self, record: StepRecord, outputs: list[ClaudeOutput]) -> None:
        """Narrate the thinking and text before an unchecked step into its record; never raises.

        Args:
            record: The step record (already in the context); its `narration` is set.
            outputs: Claude's thinking and text before the step.
        """
        record.narration = await self._narrate_safely(outputs)

    async def _finish_turn(self, turn: TurnRecord, outputs: list[ClaudeOutput]) -> None:
        """Narrate the end of a turn, store it, then fold old turns if due; never raises.

        Folding waits for the narration, so the chat summary is made from the narrated answer.

        Args:
            turn: The finished turn; its `answer_narration` is set if narration is on.
            outputs: The main agent's thinking and text after its last tool call.
        """
        if self.narrator is not None and outputs:
            turn.answer_narration = await self._narrate_safely(outputs)
        await self.recorder.attempt("storing a turn", self.store.save_turn(turn))
        if self.context.needs_fold():
            await self._fold()

    def _fold_if_due(self) -> None:
        """Start a fold in the background when the context outgrew its limit mid-turn (D272).

        A step can make the unfolded turns and the running turn longer than
        `context.max_recent_chars`; folding then must not wait for the end of the turn. At most
        one such fold runs at a time (`_folding`); `ContextBuilder.fold` checks again whether it
        is still due.
        """
        if self._folding or not self.context.over_limit():
            return
        self._folding = True
        self._spawn(self._fold)

    async def _fold(self) -> None:
        """Fold old turns into the chat summary; never raises (errors are logged)."""
        try:
            await self.context.fold()
        except Exception:
            log.exception("folding the context failed")
        finally:
            self._folding = False

    async def _store_summary(self, summary: str, covered_turns: int) -> None:
        """Store the chat summary after a fold and mark the folded turns (never raises).

        Args:
            summary: The new chat summary.
            covered_turns: Number of the newest folded turn.
        """
        await self.recorder.attempt(
            "storing the chat summary", self.store.save_summary(summary, covered_turns)
        )
        await self.recorder.attempt("marking folded turns", self.store.mark_folded(covered_turns))

    async def _restore_context(
        self, resume_id: str | None, fork: Fork | None = None
    ) -> list[TurnRecord]:
        """Load the turns and the chat summary of the session that is resumed.

        A new session (or a database error) starts with no turns and the empty summary.

        A resume, and a fork that keeps the whole conversation, number their first turn after
        the highest turn the conversation recorded (`SessionStore.highest_turn`). The restored
        turns are only those the chat summary does not cover, and when it covers all of them
        none is restored.

        A fork keeps only the turns before its fork point, and its first turn takes the number
        of the first discarded one. The fork runs under a session id of its own, and a
        conversation is read back by that id (`SessionStore.load_previous`): the caller
        therefore stores the returned turns under the fork's own `sessions` row once the
        runner is ready. Without that copy, resuming the fork later would find only the turns
        the fork ran itself. The chat summary is copied by `load_previous`.

        A summary that already covers a turn the fork discards cannot be unfolded. That is
        reported as a `log` warning, and the fork's copy of the summary is recorded as
        covering the turns before the fork point only, so that the turns the fork runs are
        read back when it is resumed.

        A turn may not have ended when the fork is made: it waited on a decision, or its
        session was cut off. The fork copies such a turn with its inputs and its prompt uuid,
        without steps and answer, because its row holds none before it ends. The copy gets
        `ended_at` set to now, because the fork never continues that turn. Claude Code's copy
        of the transcript holds the turn's prompt, and the fork's own first input starts the
        next turn. The steps of the turn stay with the session that ran them (a fork inherits
        no `steps` rows, D65).

        A conversation the store knows nothing about was started without calu: it gets one
        turn that reports what Claude Code's transcript says the user wrote (`_unwitnessed`).

        Args:
            resume_id: Claude session id to resume, or None for a new session.
            fork: Where the resumed conversation is branched off, or None.

        Returns:
            The turns the caller has to store under this session's row: what a fork
            inherits, and the turn that describes a conversation started without calu.
            Empty for a new session and for a plain resume of a conversation the store knows.
        """
        turns: list[TurnRecord] = []
        summary = ""
        unknown_to_store = False
        if resume_id is not None:
            try:
                turns, summary = await self.store.load_previous(resume_id)
            except Exception:
                log.exception("restoring the context of %s failed", resume_id)
            else:
                if not turns and not summary:
                    unwitnessed = await self._unwitnessed(resume_id)
                    if unwitnessed is not None:
                        # Stored with this session also on a plain resume: the store holds
                        # nothing of this conversation yet.
                        turns, unknown_to_store = [unwitnessed], True
        before = fork.before_turn if fork is not None else None
        if before is not None:
            # `turns` are the turns the summary does not cover. If the lowest of them is
            # above the fork point (or there is none), the summary reaches past it.
            if summary and min((turn.index for turn in turns), default=before + 1) > before:
                await self._emit_safely(
                    Log(
                        level="warning",
                        message=(
                            "the chat summary the checkers read also covers turns this "
                            f"fork discards (turn {before} and later). Correct it with "
                            "`calu summary <session id> --edit` (`calu sessions` "
                            "shows the id)."
                        ),
                    )
                )
                await self.recorder.attempt(
                    "recording what the fork's summary covers",
                    self.store.save_summary(summary, before - 1),
                )
            turns = [turn for turn in turns if turn.index < before]
        if fork is not None:
            forked_at = datetime.now(UTC)
            turns = [
                turn
                if turn.ended_at is not None
                else turn.model_copy(update={"ended_at": forked_at})
                for turn in turns
            ]
        next_index = before
        if resume_id is not None and before is None:
            # After the highest turn the conversation recorded, not after the highest one
            # restored: with every turn folded none is restored, and the number 1 again would
            # give two turns of one conversation the same number.
            highest = 0
            try:
                highest = await self.store.highest_turn(resume_id)
            except Exception:
                log.exception("reading the highest turn of %s failed", resume_id)
            next_index = max([highest, *(turn.index for turn in turns)]) + 1
        self.context.restore(turns, next_index=next_index)
        self.context.summary = summary or EMPTY_CHAT_SUMMARY
        return turns if fork is not None or unknown_to_store else []

    async def _unwitnessed(self, resume_id: str) -> TurnRecord | None:
        """Describe a conversation the store does not know from Claude Code's transcript.

        Side effect: reports as a `log` event that the conversation ran without calu.

        Args:
            resume_id: The Claude session id that is resumed or forked.

        Returns:
            One turn that tells the checkers what the transcript says the user asked for
            (`calu.claude.transcripts.unwitnessed_turn`); None without a transcript reader,
            without a readable transcript or without a typed message in it.
        """
        if self.transcript_inputs is None:
            return None
        try:
            inputs = await anyio.to_thread.run_sync(self.transcript_inputs, resume_id)
        except Exception:
            log.exception("reading Claude Code's transcript of %s failed", resume_id)
            return None
        turn = unwitnessed_turn(inputs)
        if turn is not None:
            await self._emit_safely(
                Log(
                    level="warning",
                    message=(
                        f"the conversation {resume_id} was started in Claude Code without "
                        "calu: none of its steps was checked. The checkers are told what its "
                        f"transcript says the user wrote ({len(inputs)} message(s))."
                    ),
                )
            )
        return turn

    # ------------------------------------------------------------------ store helpers

    def _identity(self) -> SessionIdentity:
        """Describe where this session runs, for the `sessions` row.

        Returns:
            Host name, operating system, OS user, directory, process id, git commit, project,
            Claude model and effort, and the identity of this machine's process table.
        """
        return SessionIdentity(
            hostname=socket.gethostname(),
            os_user=session_os_user(),
            directory=str(self.workspace),
            pid=os.getpid(),
            os=f"{platform.system()} {platform.release()}".strip(),
            git_commit=self._git_head_value,
            project=self.project,
            model=self.config.claude.model,
            effort=self.config.claude.effort,
            machine=machine.here().text(),
        )

    def _escalation_row_context(self, step: Step, rendered: str) -> dict[str, Any]:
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
            step: The tool call.
            rendered: The step rendered as Markdown, for the operator.

        Returns:
            The context, as `SessionStore.open_escalation` stores it.
        """
        return {
            "rendered": rendered,
            "tool_name": step.tool_name,
            "tool_input": workspace_relative_input(step.tool_input, self.workspace),
            "agent_id": step.agent_id,
            "files": files_before(step, self.workspace),
            "changeset": self._run_state.peek(step.tool_use_id or "").changeset or "",
            "recent": self.context.recent(),
            "chat_summary": self.context.summary,
            "calu_version": __version__,
        }

    # ------------------------------------------------------------------ state and events

    def _spawn(self, func: Callable[..., Awaitable[None]], *args: Any) -> None:
        """Start a background task that `stop` waits for.

        Without a run's task group (`RunState.tg` is None) it does nothing: the work is
        dropped.

        Narration, storing a turn and folding the chat summary run next to the next tool call,
        so they must not delay Claude; `stop` and the end of the session wait for them, so that
        a finished session has recorded its last turn.

        Args:
            func: The coroutine function to run.
            *args: Its arguments.
        """
        if self._run_state.tg is None:
            return
        if self._pending == 0:
            self._quiet = anyio.Event()
        self._pending += 1
        self._run_state.tg.start_soon(self._tracked, func, *args)

    async def _tracked(self, func: Callable[..., Awaitable[None]], *args: Any) -> None:
        """Run a background task and report when the last one has finished.

        The task runs with the run's debug log as the current one (`debuglog.use`), also
        when a client's request started it.

        Args:
            func: The coroutine function to run.
            *args: Its arguments.
        """
        try:
            with debuglog.use(self._debug):
                await func(*args)
        finally:
            self._pending -= 1
            if self._pending <= 0:
                self._quiet.set()

    async def _wait_quiet(self) -> None:
        """Wait up to `BACKGROUND_TIMEOUT_S` seconds for the background tasks to finish."""
        if self._quiet.is_set():
            return
        with anyio.move_on_after(BACKGROUND_TIMEOUT_S):
            await self._quiet.wait()
        if not self._quiet.is_set():
            log.warning("%d background tasks did not finish in time", self._pending)

    async def emit(self, event: Event) -> None:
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
            event: The event.

        Raises:
            Exception: Whatever the client sink raises (e.g. a closed connection).
        """
        resolved_by = ""
        if isinstance(event, EscalationResolved):
            resolved_by = self.desk.resolved_by.pop(event.escalation_id, "")
        if self._trace_stale and isinstance(event, TRACE_BLOCK_EVENTS):
            # The `traces` settings changed while the session was idle (`_follow_traces`).
            self._switch_traces()
        if self.traces is not None:
            self.traces.feed(event, resolved_by)
        await self._sink(event)

    # ------------------------------------------------------------------ session traces

    def add_trace_secret(self, value: str, kind: str) -> None:
        """Name a value that a session trace must never hold (agent/records/PLAN.md D232).

        Args:
            value: The secret, e.g. the client token of this session.
            kind: The type its placeholder names, e.g. "client token". A value the trace
                already holds keeps its first type, so this type is not used then.
        """
        self._trace_secrets.add(value, kind)

    def _guard_traces(self) -> None:
        """Tell the rules, the honesty state and the write sets where calu's own output is.

        While `traces.enabled` is on, the trace directory is calu's own output inside the
        project:

        - a tool call that would write there waits for a person;
        - the checkers' code tools do not read it;
        - its files are left out of the write sets and of the honesty state.

        While `human_diffs.enabled` is on, the directory of the human diffs (D253) is calu's
        own output too. A tool call that would write there waits for a person, and its files
        are left out of the write sets and of the main checkout's honesty state. The
        checkers' code tools can read it.

        With its setting off, each directory is an ordinary directory.

        The rules also get two other settings here, because a settings reload replaces them:
        the registry of checkouts (D251) and the switches of calu's built-in rules
        (`Config.built_in_rules`, copied to `Rules.built_in`).
        """
        cfg = self.config.traces
        directory = cfg.directory if cfg.enabled else None
        self.rules.trace_directory = None if directory is None else self.workspace / directory
        self.rules.checkouts = self.checkouts  # worktrees are judged as checkouts (D251)
        self.rules.built_in = self.config.built_in_rules
        self._trace_dir = directory
        # The human diffs (D253) are calu's own output too, while they are recorded.
        diffs = self.config.human_diffs
        self._human_diffs_dir = diffs.directory if diffs.enabled else None
        self.rules.human_diffs_directory = (
            None if self._human_diffs_dir is None else self.workspace / self._human_diffs_dir
        )
        self._exclude_from_states()
        own = [path for path in (directory, self._human_diffs_dir) if path is not None]
        self.write_sets.excluded = tuple(own)

    def _trace_settings(self) -> tuple[object, ...]:
        """Return what decides which trace file is written and how.

        Returns:
            A tuple that is equal for two moments exactly if a trace started at either would
            hold the same text in the same place: the settings of the `traces` section that
            decide where the file is and what a block holds (empty while tracing is off)
            and whether a narrator exists.
        """
        cfg = self.config.traces
        if not cfg.enabled:
            return ("", self.narrator is not None)
        # `redactor_timeout_s` and `queue_blocks` bound the writer's work; `final_redaction`
        # and `final_timeout_s` govern the pass before a commit (`_finalize_for_commit`).
        # None of them changes what a block holds: a new value counts from the next trace
        # file on.
        shown = cfg.model_dump(
            exclude={"redactor_timeout_s", "queue_blocks", "final_redaction", "final_timeout_s"}
        )
        return (json.dumps(shown, sort_keys=True), self.narrator is not None)

    def _start_traces(
        self,
        tg: TaskGroup,
        resume_id: str | None = None,
        forked: bool = False,
        claude_session: str | None = None,
        note: str = "",
        after: TraceWriter | None = None,
    ) -> None:
        """Start the trace file of this run if `traces.enabled` is on; never raises.

        Side effects: closes a writer that `self.traces` still holds, in a task of `tg`. That
        writes what it has queued and a last line ("The session ended.") to its file, whether
        or not traces are on now. Then it sets `self.traces` and starts the writer's task in
        `tg`, which creates the file `<traces.directory>/<UTC date>/<user>/session_NNN.md`
        (in the default `traces.layout` and `traces.file_names`) with this process's file
        access (as root, that of the session's user, D206). With `traces.redact` on, it sets up
        the redactor model that the writer calls for each block. It reads the process
        environment for the secret values the trace must not hold, the names of
        `_known_secrets`. A failure is logged, and the session runs without a trace.

        Args:
            tg: The task group of the run.
            resume_id: The Claude session this run resumes or forks, or None; the header then
                names that conversation's trace file if one is found.
            forked: True if `resume_id` is forked, not resumed.
            claude_session: The Claude session id of this run if it is known already.
            note: A sentence for the header, e.g. that the trace starts in mid-session.
            after: The writer this one follows in the same run, or None; the new file is
                created after that writer's file, so that it gets the higher number, and its
                header names that file.
        """
        self._trace_as = self._trace_settings()
        self._trace_stale = False
        left, self.traces = self.traces, None
        if left is not None:
            # A run that ended while this one started did not get to close its trace.
            tg.start_soon(left.close, "The session ended.")
        cfg = self.config.traces
        if not cfg.enabled:
            return
        try:
            names = {
                *PROVIDER_KEYS,
                *(name for names in PROVIDER_KEYS_BY_PREFIX.values() for name in names),
                *self._secret_env,
                *self.config.hidden_env,
            }
            self._trace_secrets.update(Secrets.from_environment(names))
            narrated = cfg.content == "narrated" and self.narrator is not None
            redactor: Redactor | None = None
            redactor_name: str | None = None
            if cfg.redact:
                model = self._models.get("trace-redactor") or (
                    cfg.redactor_model.strip() or default_model(self.config.claude.use_bedrock)
                )
                redactor_name = model_name(model)
                redactor = Redactor(
                    redaction_instructions(cfg.redactor_instructions),
                    resolve_model(model),
                    timeout_s=cfg.redactor_timeout_s,
                )
            started = datetime.now(UTC)
            user = session_os_user()
            if resume_id is not None and not forked:
                claude_session = resume_id
            header = Header(
                calu_session=self.store.session_id,
                claude_session=claude_session,
                project=self.project or self.workspace.name,
                started=started if cfg.header_times else None,
                user=user if cfg.header_user else None,
                claude_model=self.config.claude.model or "",
                calu_version=__version__,
                content="narrated" if narrated else "plain",
                content_note=(
                    "`traces.content` is `narrated`, but `context.narrate` is off, so there "
                    "is no narrator"
                    if cfg.content == "narrated" and not narrated
                    else ""
                ),
                redactor=redactor_name,
                note=note,
            )
            writer = TraceWriter(
                self.workspace,
                session_directory(self.workspace, cfg.directory, started, user, cfg.layout),
                header,
                TraceRenderer(narrated, claude_session, turn_numbers=cfg.turn_numbers),
                self._trace_secrets,
                redactor=redactor,
                narrate=self._trace_narrate,
                report=self._trace_report,
                continues=None
                if resume_id is None
                else (resume_id, "forked" if forked else "resumed"),
                queue_blocks=cfg.queue_blocks,
                after=after,
                trace_root=self.workspace / cfg.directory,
                random_name=cfg.file_names == "random",
            )
            writer.start(tg)
            self.traces = writer
            self._trace_closed = anyio.Event()
        except Exception:
            log.exception("starting the session trace failed; the session runs without one")

    async def _trace_narrate(self, outputs: list[ClaudeOutput]) -> str:
        """Narrate text for the trace that the session did not narrate for a checker.

        Args:
            outputs: The blocks of one trace block: Claude's thinking and text, and the
                messages, notices and channel messages the session passes in.

        Returns:
            The narration, or "" without a narrator.

        Raises:
            Exception: Whatever the narrator raises, and `TimeoutError` after
                `NARRATOR_DEADLINE_S`; the trace writer catches both.
        """
        narrator = self.narrator
        if narrator is None:
            return ""
        with anyio.fail_after(NARRATOR_DEADLINE_S):
            return await narrator.narrate(outputs)

    def _known_secrets(self) -> Secrets:
        """Collect the values a trace never holds, from the environment and the session.

        Side effects: adds the environment's secret values to `_trace_secrets`.

        Returns:
            `_trace_secrets`.
        """
        names = {
            *PROVIDER_KEYS,
            *(name for names in PROVIDER_KEYS_BY_PREFIX.values() for name in names),
            *self._secret_env,
            *self.config.hidden_env,
        }
        self._trace_secrets.update(Secrets.from_environment(names))
        return self._trace_secrets

    def _arc_leaks(self, text: str) -> bool:
        """Tell whether a channel message would carry a secret out (`calu.arc.link`).

        The test is the first stage of the trace redaction (`redact_deterministic`): the
        secret values calu knows (`_known_secrets`) and the shapes of keys and tokens. No
        model is asked.

        Side effects: as `_known_secrets`.

        Args:
            text: The message an agent wants to post.

        Returns:
            True if that stage would replace anything in the text.
        """
        return redact_deterministic(text, self._known_secrets()) != text

    def _arc_names(self) -> list[str]:
        """Give the names under which a channel message can address this session with "@".

        Returns:
            Claude's session id of the conversation and its first eight characters; empty
            while the session has no conversation.
        """
        conversation = self.session_id
        return [conversation, conversation[:8]] if conversation else []

    async def _finalize_for_commit(self, step: Step) -> tuple[str, str]:
        """Run the final redaction pass of the trace files before a commit of Claude's (D246).

        For a plain `git commit` (`classify_commit`) while `traces.final_redaction` is on:
        every trace file below `traces.directory` that differs from HEAD gets its new part
        redacted as a whole (`calu.traces.finalize`), is written back and is staged, so the
        commit records the finalized text. Before the pass reads the file, it waits up to
        `traces.redactor_timeout_s` for the blocks queued so far to be written
        (`TraceWriter.settle`, D262), so that the commit also records the block of its own
        tool call. The session's trace writer is held from here until the commit's tool result
        arrives (`TraceWriter.hold`), so that the file on disk is what the commit records, also
        for `git commit -a`. Any other step, a directory outside a git work tree and a trace
        directory outside the repository do nothing. The same holds for a commit in a git
        worktree (D251). The live trace is written only in the main checkout's
        `traces.directory`, which lies outside the worktree's working tree. So such a commit
        records no trace and needs no pass.

        Side effects: model calls, rewritten and staged trace files, a `log` event with
        what was done or what failed. Never raises.

        Args:
            step: The approved tool call.

        Returns:
            (refusal, note). `refusal` is "" if the commit may run; otherwise the reason for
            Claude why it is refused: the pass failed for a file, and committing it
            unfinalized is not allowed. `note` is `TRACES_STAGED_NOTE` naming the files when
            the pass staged trace files for the commit, else "": a note for Claude, so that it
            does not take those files for a mistake.
        """
        cfg = self.config.traces
        if not cfg.final_redaction or step.tool_name != "Bash":
            return "", ""
        cwd = Path(step.cwd or self.workspace)
        try:
            line = classify_commit(str(step.tool_input.get("command") or ""), cwd)
            if line.kind is not CommitKind.PLAIN:
                return "", ""
            repo = await anyio.to_thread.run_sync(repository_of, cwd)
            if repo is None:
                return "", ""
            directory = (self.workspace / cfg.directory).resolve()
            relative = directory.relative_to(repo.resolve()).as_posix()
        except Exception:
            return "", ""
        writer = self.traces
        if writer is not None and step.tool_use_id:
            # The blocks queued before the commit (its own tool call's block among them) may
            # still be in the per-block redaction; the pass reads the file on disk (D262).
            # No `await` between `settle` and `hold`, so that no block is appended in between.
            await writer.settle(cfg.redactor_timeout_s)
            writer.hold(cfg.final_timeout_s + COMMIT_HOLD_S)
            self._commit_hold = step.tool_use_id
        try:
            found = await anyio.to_thread.run_sync(plans, repo, "worktree", relative)
            if not found:
                return "", ""
            redactor: Redactor | None = None
            if cfg.redact:
                model = self._models.get("trace-redactor") or (
                    cfg.redactor_model.strip() or default_model(self.config.claude.use_bedrock)
                )
                redactor = final_redactor(
                    final_redaction_instructions(cfg.redactor_instructions),
                    resolve_model(model),
                    cfg.final_timeout_s,
                )
            outcome = await finalize(
                repo, "worktree", redactor, self._known_secrets(), staging=True, found=found
            )
            problem = "; ".join(f"{path}: {why}" for path, why in outcome.failures)
        except Exception as exc:
            log.exception("the final redaction of the session traces failed")
            problem = f"{type(exc).__name__}: {exc}"
            outcome = None
        if not problem:
            note = ""
            if outcome is not None and outcome.results:
                summary = "; ".join(outcome.summary().splitlines())
                await self._emit_safely(
                    Log(level="info", message=f"session traces finalized for the commit: {summary}")
                )
                staged = [f"`{result.path}`" for result in outcome.results if result.staged]
                if staged:
                    note = TRACES_STAGED_NOTE.format(paths=", ".join(staged))
            return "", note
        self._release_commit_hold(step.tool_use_id)
        await self._emit_safely(
            Log(
                level="warning",
                message=(
                    f"the final redaction of the session traces failed ({problem}); the commit "
                    "was refused"
                ),
            )
        )
        return FINAL_PASS_FAILED.format(problem=problem), ""

    def _release_commit_hold(self, tool_use_id: str | None) -> None:
        """Let the trace writer append again once the commit it was held for is over.

        Args:
            tool_use_id: The call that ended (its tool result) or was refused.
        """
        if tool_use_id and tool_use_id == self._commit_hold:
            self._commit_hold = None
            if self.traces is not None:
                self.traces.release()

    async def _trace_report(self, level: Literal["info", "warning"], message: str) -> None:
        """Pass a message of the trace writer to the clients' log; never raises.

        Args:
            level: "info" for the file's path, "warning" for a problem.
            message: The sentence.
        """
        await self._emit_safely(Log(level=level, message=message))

    async def _end_traces(self, note: str) -> None:
        """Write what the trace still holds and end it; never raises.

        Args:
            note: The last line of the file.
        """
        writer, self.traces = self.traces, None
        try:
            if writer is not None:
                await writer.close(note)
        except Exception:
            log.exception("ending the session trace failed")
        finally:
            self._trace_closed.set()

    def _follow_traces(self, before: tuple[object, ...]) -> None:
        """Bring the trace in line with a reloaded configuration.

            what the trace is written with    session              afterwards
            (`_trace_settings`)
            unchanged                         any                  unchanged
            changed, tracing now off          any                  the file is ended
            changed, tracing on               Claude is working    the file is ended, a new one
                                                                   is started (`_switch_traces`)
            changed, tracing on               idle                 nothing yet: the switch
                                                                   happens with the next event
                                                                   that adds a block (`emit`)

        An idle session writes nothing. A file started for it now would hold a header and no
        step. One change of a `traces` setting would add such a file to the project for every
        session that runs. A setting that is changed back before the session's next block
        leaves its file as it is.

        Args:
            before: `_trace_settings` of the configuration that was replaced; used only if
                no trace was started in this session object yet.
        """
        self._guard_traces()
        written_with = before if self._trace_as is None else self._trace_as
        self._trace_stale = self._trace_settings() != written_with
        if not self._trace_stale:
            return
        if self.config.traces.enabled and not self._run_state.busy:
            return
        self._switch_traces()

    def _switch_traces(self) -> None:
        """End the running trace file and, if tracing is on, start a new one.

        Side effects: the old file gets a last line and is closed in the background (and
        removed if no event added a block to it); a new writer is started in the run's task
        group, whose header says that it starts in the middle of a session and names the
        old file.
        """
        self._trace_stale = False
        old, self.traces = self.traces, None
        tg = self._run_state.tg
        note = (
            "this trace starts in the middle of a session, because the `traces` settings "
            "were switched on or changed while it ran"
        )
        if old is not None:
            self._spawn(old.close, "The trace ends here: the `traces` settings changed.")
            self._trace_closed.set()
        if tg is not None and not self._run_state.run_done.is_set():
            self._start_traces(tg, claude_session=self.session_id, note=note, after=old)
        else:
            self._trace_as = self._trace_settings()

    def _derived_state(self) -> State:
        """Return the state that the running work implies (see the module docstring).

        Returns:
            "escalated", "checking", "tool_call", "running" or "idle".
        """
        if self.desk.escalations:
            return "escalated"
        if self._run_state.checking > 0:
            return "checking"
        if self._run_state.any_running():
            return "tool_call"
        return "running" if self._run_state.busy else "idle"

    async def _refresh_state(self) -> None:
        """Set the state to what the running work implies, unless the session is not active."""
        if self.state in ("stopped", "failed", "starting"):
            return
        await self._set_state_safely(self._derived_state())

    async def _set_state(self, state: State) -> None:
        """Change the state, record it in the database and emit `session.state`.

        Does nothing if the state is unchanged.

        Args:
            state: The new state.

        Raises:
            Exception: Whatever the client sink raises.
        """
        if state == self.state:
            return
        self.state = state
        # "starting" is the state the session row is created in, "stopped" and "failed" are
        # written by `store.end`, so only the states in between need an update.
        if self.store.session_id is not None and state not in (
            "starting",
            "stopped",
            "failed",
        ):
            await self.recorder.attempt("recording the session state", self.store.set_state(state))
        sid = self.session_id or (self.runner.session_id if self.runner else None)
        await self.emit(SessionState(state=state, session_id=sid))

    async def _set_state_safely(self, state: State) -> None:
        """Like `_set_state`, but errors of the client sink are logged, not raised.

        Args:
            state: The new state.
        """
        try:
            await self._set_state(state)
        except Exception:
            log.exception("emitting the session state failed")

    async def _mark_busy(self) -> None:
        """Note that Claude is working and update the state."""
        self._run_state.busy = True
        await self._refresh_state()

    async def _emit_safely(self, event: Event) -> None:
        """Emit `event`; errors of the client sink are logged, not raised.

        Args:
            event: The event to send.
        """
        try:
            await self.emit(event)
        except Exception:
            log.exception("emitting %s failed", event.method)

    async def _expect_edit(self, step: Step) -> str | None:
        """Compute, before an edit is judged, the hash of the content it will produce.

        Side effects: takes the state of the edited file's checkout with `_state_for_path`.
        That brings a worktree outside the honesty scope into it. Its one caller, the check
        of a step (`_checked`), has entered that checkout into the scope before
        (`_enter_scope`).
        `HonestyState.expect_edit` notes the file's units to judge again at this moment.

        Args:
            step: The tool call.

        Returns:
            What `HonestyState.expect_edit` returns for an Edit, Write or MultiEdit call while
            `honesty.mode` is not "off"; None for every other call, and if the computation
            failed (the file is then unreviewed after the edit).
        """
        raw = step.tool_input.get("file_path")
        if self.config.honesty.mode == "off" or step.tool_name not in EDIT_TOOLS or not raw:
            return None
        path = Path(step.cwd or self.workspace) / str(raw)
        try:
            state = await anyio.to_thread.run_sync(self._state_for_path, path)
            return await anyio.to_thread.run_sync(
                state.expect_edit, path, step.tool_name, step.tool_input
            )
        except Exception:
            log.exception("predicting the content of an edit failed")
            return None

    async def _contract_changes(self, step: Step) -> list[ContractChange]:
        """Find, before an edit runs, the definitions whose signature or doc comment it changes.

        Args:
            step: The tool call.

        Returns:
            The changes (`calu.dependents.contract_changes`) for an Edit, Write or MultiEdit of
            a Python file inside the session directory or in a worktree outside it (the path
            as `_contract_key` names it), while `honesty.mode` is not "off" and
            `honesty.dependents` is on. [] for every other call, and if the file cannot be
            read, the edit cannot be predicted, or the computation fails. The same in both
            settings of `honesty.judging`: an edit of the edit tools is judged before it is
            written either way (requirement 80); with "units" the review's model names the
            changed contracts of the files changed otherwise (`_follow_unit_contracts`).
        """
        cfg = self.config.honesty
        raw = step.tool_input.get("file_path")
        if cfg.mode == "off" or not cfg.dependents or step.tool_name not in EDIT_TOOLS or not raw:
            return []
        path = (Path(step.cwd or self.workspace) / str(raw)).resolve()

        def compute() -> list[ContractChange]:
            """Read the file and compare it with what the edit will write.

            Returns:
                The changes; [] as described above.
            """
            relative = self._contract_key(path)
            if relative is None:
                return []
            before = read_regular(path) if path.exists() else b""
            if before is None:
                return []
            after = expected_edit(step.tool_name, step.tool_input, before or None)
            if after is None:
                return []
            return contract_changes(
                relative,
                before.decode("utf-8", errors="replace"),
                after.decode("utf-8", errors="replace"),
            )

        try:
            return await anyio.to_thread.run_sync(compute)
        except Exception:
            log.exception("finding the contract changes of an edit failed")
            return []

    def _named_contracts(
        self, edit_path: str, runs: Sequence[tuple[Checker, CheckOutcome]]
    ) -> list[ContractChange]:
        """Take the contract changes that the honesty checker named for an edited file.

        calu compares the definitions of a file itself where it can parse the language
        (`calu.dependents.parses`). For every other language the honesty checker of the edit
        names the units whose contract changed (`contract_changed` of its answer), so that
        the mechanism does not depend on a language (the owner, requirement 58).

        Args:
            edit_path: The edited file, absolute.
            runs: The checkers that judged the edit, each with its answer.

        Returns:
            One change per named unit, with the file's path as `_contract_key` names it
            (relative to the session directory, absolute in a worktree outside it), the
            unit's name with dots between its parts, line 0, and the contract before and now
            as the checker wrote them, each stripped of surrounding whitespace; an empty
            contract before is replaced by the unit's name. [] with `honesty.dependents` off,
            for a file calu parses itself, and for a file outside the session directory and
            outside every worktree.
        """
        cfg = self.config.honesty
        if cfg.mode == "off" or not cfg.dependents or parses(edit_path):
            return []
        try:
            relative = self._contract_key(Path(edit_path).resolve())
        except OSError:
            return []
        if relative is None:
            return []
        found: list[ContractChange] = []
        seen: set[str] = set()
        for checker, run in runs:
            if not checker.judges_honesty:
                continue
            for note in run.decision.contract_changed:
                # `Parser::parse` and `parser.parse` name the unit `parse` of `Parser`.
                name = ".".join(re.findall(r"[A-Za-z_$][\w$]*", note.symbol))
                if not name or name in seen:
                    continue
                seen.add(name)
                found.append(
                    ContractChange(
                        relative, name, 0, note.before.strip() or name, note.after.strip()
                    )
                )
        return found

    async def _follow_command_changes(self, checkouts: Sequence[Checkout] | None) -> None:
        """Record the code to judge again for contract changes that no checked edit made.

        An edit's contract changes are found at the gate (`_contract_changes`). A file can
        also change without an edit: a command rewrites it (`sed`, a formatter, `git
        checkout`), or an edit could not be predicted. Such a file is unreviewed. Before an
        honesty review plans its work, this compares each unreviewed Python file with the
        text it had when it was last clean (`HonestyState.earlier_text`). It records the users
        of every definition whose contract changed, as `_judge_dependents` does for an edit.
        The same review then judges them.

        A file is compared once per content. At most `COMMAND_CONTRACT_CHANGES` changes are
        followed per call; the rest is named in a warning and not followed. The comparison
        has no time limit. The search for users that follows it takes at most
        `honesty.dependents_timeout_s`; after that the word search alone is asked.
        Does nothing with `honesty.mode` off or `honesty.dependents` off. A file that has
        no earlier text (a new file) has no users to find. Does nothing either with
        `honesty.judging` "units". There the review's model says which contracts changed
        (`_follow_unit_contracts`).

        A checkout that the registry no longer lists is skipped; it gets no state.

        Side effects: reads git and the unreviewed files; as `_judge_dependents`. Never
        raises: a failure is logged, and an honesty review is then required.

        Args:
            checkouts: The checkouts the review judges; None for the honesty scope
                (`_used_checkouts`).
        """
        cfg = self.config.honesty
        if cfg.mode == "off" or not cfg.dependents or cfg.judging == "units":
            return

        def compute() -> list[ContractChange]:
            """Compare the unreviewed Python files with their earlier text.

            Returns:
                The contract changes. A path is relative to the session directory, or
                absolute for a file of a worktree outside it (`HonestyState.key`). A
                checkout that the registry no longer lists is skipped and gets no state.
            """
            found: list[ContractChange] = []
            root = self.workspace.resolve()
            chosen = self._used_checkouts() if checkouts is None else checkouts
            for checkout in dict.fromkeys(chosen):
                state = self._listed_state(checkout)
                if state is None:
                    continue
                unreviewed = state.snapshot().unreviewed
                if unreviewed.everything:
                    continue
                for key in unreviewed.paths:
                    if not key.endswith((".py", ".pyi")):
                        continue
                    target = state.workspace / key
                    now = (read_regular(target) if target.exists() else b"") or b""
                    seen = (str(state.workspace), key)
                    digest = hashlib.sha256(now).hexdigest()
                    if self._followed.get(seen) == digest:
                        continue
                    self._followed[seen] = digest
                    before = state.earlier_text(key)
                    if before is None:
                        continue
                    try:
                        relative = target.resolve().relative_to(root).as_posix()
                    except ValueError:
                        relative = key  # a file outside the session directory
                    found.extend(
                        contract_changes(relative, before, now.decode("utf-8", errors="replace"))
                    )
            return found

        try:
            async with self._honesty_lock:
                changes = await anyio.to_thread.run_sync(compute)
            if len(changes) > COMMAND_CONTRACT_CHANGES:
                left = changes[COMMAND_CONTRACT_CHANGES:]
                await self._emit_safely(
                    Log(
                        level="warning",
                        message=COMMAND_CHANGES_CUT.format(
                            count=len(left), first=left[0].cause, limit=COMMAND_CONTRACT_CHANGES
                        ),
                    )
                )
                changes = changes[:COMMAND_CONTRACT_CHANGES]
            if changes:
                await self._judge_dependents(
                    changes, deadline=anyio.current_time() + cfg.dependents_timeout_s
                )
        except Exception:
            log.exception("following the contract changes of commands failed")
            for state in list(self._states.values()):
                state.review_required = True

    def _contract_key(self, path: Path) -> str | None:
        """Name an edited file for its contract changes, as the honesty state names it.

        For a worker thread: asks the registry for the file's checkout.

        Args:
            path: The file, absolute and resolved.

        Returns:
            The path relative to the session directory. For a file of a worktree outside
            that directory, its absolute path (`HonestyState.key`); `_judge_dependents`
            finds the worktree from it. None for a file outside the session directory and
            outside every such worktree.
        """
        try:
            return path.relative_to(self.workspace.resolve()).as_posix()
        except ValueError:
            pass
        checkout = self.checkouts.of(path)
        return path.as_posix() if checkout is not None and checkout.outside else None

    def _checkout_path(self, path: str | Path) -> tuple[Checkout, str]:
        """Say which checkout a file belongs to, and name the file inside it.

        A reference index works in one checkout and names files relative to its root
        (requirement 109, rule 4). The session names files relative to the session
        directory.

        Args:
            path: Absolute, or relative to the session directory.

        Returns:
            (the file's checkout, the file relative to that checkout's root). For a file of
            no checkout, and for a file of the repository above the session directory: the
            main checkout and `path` as it was given.
        """
        checkout = self.checkouts.of(path)
        if checkout is not None:
            written = Path(os.path.normpath(self.workspace / path))
            for target in (written, Path(os.path.realpath(written.parent)) / written.name):
                try:
                    return checkout, target.relative_to(checkout.root).as_posix()
                except ValueError:
                    continue
        return self.checkouts.main, str(path)

    def _search_index(self, checkout: Checkout) -> SearchIndex:
        """Build the word search of one checkout.

        Args:
            checkout: A checkout of the registry.

        Returns:
            A search of the checkout's own files. It reads nothing of a worktree nested in
            the checkout. It reads no file the honesty checks leave out
            (`HonestyState.left_out`), which it asks once per file. For a file of git's list,
            git is not asked whether it ignores the file (`listed`). Only a file of the
            walk, when git could not list the files, costs a git call.
        """
        root = checkout.root
        nested = [
            other.root.relative_to(root).as_posix()
            for other in self.checkouts.others
            if other.root != root and root in other.root.parents
        ]
        state = self._states.get(root)
        if state is None:
            return SearchIndex(root, nested=nested)
        answers: dict[str, bool] = {}

        def left_out(name: str, listed: bool) -> bool:
            """Say whether the honesty checks leave a file of the checkout out.

            Args:
                name: The file, relative to the checkout's root.
                listed: True if the file comes from git's list of files git does not ignore.

            Returns:
                What the checkout's honesty state says about it.
            """
            if name not in answers:
                answers[name] = state.left_out(state.key(root / name), listed)
            return answers[name]

        return SearchIndex(root, nested=nested, left_out=left_out)

    def _dependents_index(self, checkout: Checkout, path: str) -> CombinedIndex:
        """Build the reference index that finds the code using a changed unit.

        The index is the checkout's own (requirement 109, rule 4). Its word search reads
        the checkout's files (`_search_index`). Its language server is the one of the
        unit's language, started in the checkout if a server is installed
        (`_navigator_for`), and kept. Its reference judge reads the checkout's files; it is
        used if `honesty.dependents_judge` is on. The judge's model is the test model named
        "reference-judge" if the session was given one, else `honesty.reviewer_model`, else
        the default model. The judge's answers are kept in memory for the session, for all
        checkouts together.

        Args:
            checkout: The checkout of the changed unit.
            path: The file of the changed unit, relative to the checkout's root.

        Returns:
            The combined index (`calu.refindex.combined`), which names files relative to
            the checkout's root.
        """
        cfg = self.config.honesty
        navigator = self._navigator_for(str(checkout.root / path))
        judge = None
        if cfg.dependents_judge:
            model = (
                self._models.get("reference-judge")
                or cfg.reviewer_model.strip()
                or default_model(self.config.claude.use_bedrock)
            )
            if self._judge is None:
                self._judge = MatchJudge(self.workspace, resolve_model(model))
            else:
                self._judge.model = resolve_model(model)
            judge = self._judge
            if judge.root != checkout.root:
                judge = MatchJudge(checkout.root, judge.model, cache=judge.cache)
        return CombinedIndex(self._search_index(checkout), navigator, judge)

    def _server_for(self, path: str) -> tuple[ServerKind | None, tuple[str, ...], Path | None]:
        """Say which language server the session uses for a file.

        In this order:

        1. A command set for the file's ending in `honesty.language_servers`, or for a
           Python file in `honesty.dependents_navigator`: used as written.
        2. With `honesty.dependents_navigator_auto` on: the server calu knows for the file's
           language (`calu.refindex.servers.KNOWN`). It is looked for first in the tool
           folders of the file's checkout and of the packages inside it. For a worktree the
           folders of the main checkout come next. The path comes last
           (`calu.refindex.servers.find_server`). The agent can write the project's
           directories. So a server from there is used only if a sandbox can be started
           for it (`sandbox_problem`, asked once per session) or
           `honesty.unconfined_project_servers` is on; it then starts without a sandbox,
           and `_warn_unconfined` says so. Otherwise `_project_server_refused` keeps the
           reason for one warning, and a server on the path is used if there is one.

        Side effects: looks at the checkout's directories and the path; the first call that
        finds a server in the project runs bubblewrap's trial once.

        Args:
            path: The file, absolute or relative to the session directory. A bare name
                counts as a file of the main checkout.

        Returns:
            (the server's description, its command line, the tool folder it lies in or
            None). (None, (), None) for a language without a server; an empty command
            line if no usable server is installed or the language's server is switched
            off.
        """
        cfg = self.config.honesty
        table = {ending: list(command) for ending, command in cfg.language_servers.items()}
        if cfg.dependents_navigator:
            for ending in (".py", ".pyi"):
                table.setdefault(ending, list(cfg.dependents_navigator))
        kinds = kinds_for(path, table)
        if not kinds:
            return None, (), None
        if any(ending and path.endswith(ending) for ending in table):
            return kinds[0], kinds[0].command, None
        if not cfg.dependents_navigator_auto:
            return kinds[0], (), None
        checkout, local = self._checkout_path(path)
        fallback = None if checkout.main else self.checkouts.main.root
        found = find_server(kinds, checkout.root, local, fallback)
        if found.own:
            if self._sandbox_problem is None:
                self._sandbox_problem = sandbox_problem(self.workspace)
            if not self._sandbox_problem or cfg.unconfined_project_servers:
                return found.kind, found.command, Path(found.command[0]).parent
            self._project_server_refused = self._sandbox_problem
            found = find_server(kinds, checkout.root, project=False)
        return found.kind, found.command, None

    def _navigator_for(self, path: str, keep: bool = False) -> NavigatorIndex | None:
        """Give the index on the language server of a file's language, in the file's checkout.

        A session keeps one server per checkout and language (requirement 109, rule 8).
        The server runs in the checkout's root and names files relative to it
        (`_checkout_path` gives a file's name there). It starts with the first question,
        confined as `calu.refindex.launch.confined` decides. One that runs with another
        command line is stopped.

        Side effects: stops the servers of checkouts git no longer lists. When more than
        `LANGUAGE_SERVERS` would be kept, stops the ones not asked for longest. A stopped
        server is retired: an index of it that a task still holds answers "does not know".

        Args:
            path: The file, absolute or relative to the session directory. A bare name
                counts as a file of the main checkout.
            keep: What happens when the settings ask for no server of that language: True
                leaves a running one as it is and returns it, False stops it.

        Returns:
            The index; None if the language has no server here.
        """
        kind, command, own_bin = self._server_for(path)
        if kind is None:
            return None
        root = self._checkout_path(path)[0].root
        key = (root, kind.language)
        current = self._navigators.pop(key, None)
        if not command:
            if current is not None and not keep:
                current.retire()
                return None
            if current is not None:
                self._navigators[key] = current
            return current
        running = current.navigator if current is not None else None
        if current is None or not isinstance(running, LspNavigator) or running.command != command:
            if current is not None:
                current.retire()
            current = kind_index(
                root,
                kind,
                command,
                launcher=functools.partial(confined, own_bin=own_bin),
                other_roots=lambda: tuple(one.root for one in self.checkouts.all()),
            )
            self._navigators_warned.discard(key)
        # The dictionary keeps the order of use: the entry asked for last is the last one.
        self._navigators[key] = current
        known = {checkout.root for checkout in self.checkouts.all()}
        gone = [other for other in self._navigators if other[0] not in known]
        spare = [other for other in self._navigators if other not in gone and other != key]
        for other in [*gone, *spare[: max(len(spare) + 1 - LANGUAGE_SERVERS, 0)]]:
            self._navigators.pop(other).retire()
            self._navigators_warned.discard(other)
        return current

    async def _warn_unconfined(self) -> None:
        """Say once per language server that it runs without a sandbox, if it does.

        Side effects: writes one info line into calu's log file, not into the chat, after the
        server started outside bubblewrap (`Launch.note` says why). Nothing while it has not
        started, runs sandboxed, or the line was written. Also says once, with a `log` event
        of level "warning" that the clients show, that the language server of the project's
        own environment was not used because no sandbox can be started
        (`_project_server_refused`).
        """
        if self._project_server_refused:
            why, self._project_server_refused = self._project_server_refused, ""
            await self._emit_safely(
                Log(
                    level="warning",
                    message=PROJECT_SERVER_REFUSED.format(why=why, remedy=sandbox_remedy(why)),
                )
            )
        for key, index in list(self._navigators.items()):
            if key in self._navigators_warned:
                continue
            navigator = index.navigator
            launched = navigator.launched if isinstance(navigator, LspNavigator) else None
            if launched is None:
                continue
            self._navigators_warned.add(key)
            if not launched.sandboxed and launched.note:
                # Only into calu's log file, not into the chat: the default
                # `honesty.unconfined_project_servers` makes this the usual case where no
                # sandbox can start (the owner, 2026-12-10).
                log.info(
                    NAVIGATOR_UNCONFINED.format(
                        language=key[1],
                        why=launched.note,
                        remedy=sandbox_remedy(launched.note),
                    )
                )

    def _close_navigator(self) -> None:
        """Stop the language servers that `_dependents_index` or `honesty_graph` started.

        Does nothing if none runs. Never raises.
        """
        for index in self._navigators.values():
            index.close()
        self._navigators.clear()
        self._navigators_warmed.clear()

    async def _warm_servers(self) -> None:
        """Start the language servers of the main checkout and ask their first questions.

        A language server reads the project with its first questions, which takes seconds.
        This asks them in the background, so that the first honesty review does not wait
        (`NavigatorIndex.warm`). It does nothing unless `honesty.warm_language_servers` is
        on and changed files are judged unit by unit (`_judges_units`). It also does
        nothing once a server of the main checkout was warmed or is being warmed, until the
        servers are stopped (`_close_navigator`). The language servers of other worktrees
        start with their first review.

        Side effects: lists the main checkout's files with git, in a worker thread
        (`calu.refindex.servers.largest_files`). It takes the `WARMED_LANGUAGES` languages
        with the most files. For each of them that has a server to start (`_navigator_for`)
        and was not warmed in this session, it starts the server and asks it about the
        language's largest file, then says once if the server runs without a sandbox
        (`_warn_unconfined`). Writes one line per language to the debug log at level INFO,
        with the duration. Never raises: a failure is logged.
        """
        cfg = self.config.honesty
        if not cfg.warm_language_servers or not self._judges_units():
            return
        try:
            root = self.checkouts.main.root
            if any(key[0] == root for key in self._navigators_warmed):
                return  # done or under way; a reload of the settings does not list again
            files = await anyio.to_thread.run_sync(largest_files, root)
            for language, path in list(files.items())[:WARMED_LANGUAGES]:
                key = (root, language)
                if key in self._navigators_warmed:
                    continue
                index = self._navigator_for(str(root / path), keep=True)
                if index is None:
                    continue
                self._navigators_warmed.add(key)
                started = time.monotonic()
                warmed = await index.warm(path)
                self._debug.info(
                    f"honesty: language server for {language} "
                    + (f"warmed with {path}" if warmed else f"could not be warmed with {path}"),
                    time.monotonic() - started,
                )
                await self._warn_unconfined()
        except Exception:
            log.exception("warming the language servers failed")

    async def _judge_dependents(
        self,
        changes: Sequence[ContractChange],
        deadline: float | None = None,
        judged: Collection[str] = (),
        *,
        judged_units: Collection[tuple[str, str]] = (),
        extra: Sequence[tuple[str, str]] = (),
        search: bool = True,
    ) -> bool:
        """Record the code that uses each changed unit as to judge again.

        The users of a unit are looked for in the unit's own checkout and nowhere else
        (requirement 109, rule 4): the main checkout, a worktree inside the session
        directory or one outside it. Each git worktree has its own copy of every file. So
        code in the main checkout uses the main checkout's unit, not the one a subagent
        changed in its worktree.

        For each change: the combined index of the checkout (`_dependents_index`) finds the
        places that use the unit, within `honesty.dependents_timeout_s`, and not beyond
        `deadline` if one is given. If that runs out or fails, the checkout's word search
        alone is asked, and every hit counts. The units around the places are recorded in
        the checkout's honesty state (`HonestyState.add_recheck`), except those in a file
        of `judged`.

        Side effects: reads the project's files, may ask a language server and make model
        calls, changes the honesty state, emits `log` events and `honesty.update`. The agent
        waits meanwhile. Never raises: a failure is logged, and an honesty review is then
        required, so that the state is not cleaner than it is.

        Args:
            changes: The definitions whose signature or doc comment changed, and the modules
                whose code that runs at import changed.
            deadline: The time (`anyio.current_time`) after which no language server and no
                model is asked any more, for all changes together; None for no such limit.
            judged: Files, relative to the session directory, whose units are not recorded:
                the same review judged them honest with the changed units in its context.
            judged_units: (file, unit) of single units that are not recorded, for the
                same reason.
            extra: (file, unit) of units to record for every change besides the ones the
                index finds: the unit around the changed one, and the units inside it
                that use what its changed lines bind (`calu.unit_ledger.UnitChange`).
            search: False records `extra` alone and asks no index.

        Returns:
            True if the users of every change were looked up and recorded; False after a
            failure, when an honesty review is required.
        """
        cfg = self.config.honesty
        worked = True
        try:
            for change in changes:
                checkout, local = self._checkout_path(change.path)
                root = checkout.root
                # The index names files relative to the checkout's root.
                inside = replace(change, path=local)
                if not search:
                    found = Dependents(units=())
                else:
                    index = self._dependents_index(checkout, local)
                    limit = cfg.dependents_timeout_s
                    if deadline is not None:
                        limit = min(limit, deadline - anyio.current_time())
                    try:
                        # No time left: `fail_after` with a tiny limit times out at the
                        # first wait of the search.
                        with anyio.fail_after(max(limit, 0.001)):
                            found = await find_dependents(index, root, inside)
                    except Exception as exc:
                        why = "timeout" if isinstance(exc, TimeoutError) else type(exc).__name__
                        await self._emit_safely(
                            Log(
                                level="warning",
                                message=DEPENDENTS_FALLBACK.format(cause=change.cause, why=why),
                            )
                        )
                        found = await find_dependents(self._search_index(checkout), root, inside)
                await self._warn_unconfined()
                async with self._honesty_lock:
                    state = await anyio.to_thread.run_sync(
                        self._state_for_path, self.workspace / change.path
                    )
                    # The state names files as the session does.
                    named = [(state.key(root / path), symbol) for path, symbol in found.units]
                    units = [
                        unit
                        for unit in dict.fromkeys([*named, *extra])
                        if unit[0] not in judged and unit not in judged_units
                    ]
                    added = await anyio.to_thread.run_sync(
                        state.add_recheck, change.cause, change.before, change.after, units
                    )
                message = (
                    f"honesty: {change.cause} {change.what}; {len(added)} unit(s) to judge again"
                )
                if found.problem:
                    message += f" ({found.problem})"
                await self._emit_safely(Log(level="info", message=message))
        except Exception as exc:
            worked = False
            log.exception("finding the code that uses a changed unit failed")
            for state in list(self._states.values()):
                state.review_required = True
            await self._emit_safely(
                Log(
                    level="warning",
                    message=(
                        "honesty: the code that uses a changed unit could not be found "
                        f"({type(exc).__name__}: {exc}); an honesty review is required"
                    ),
                )
            )
        await self.announce_honesty()
        return worked

    async def _git_head(self) -> str | None:
        """Return the commit id of the workspace's git HEAD, cached for `GIT_HEAD_TTL_S`.

        Returns:
            The full commit id, or None if the workspace is not a git repository (or git fails).
        """
        now = anyio.current_time()
        if now - self._git_head_time < GIT_HEAD_TTL_S:
            return self._git_head_value
        value: str | None = None
        try:
            with anyio.fail_after(5):
                done = await anyio.run_process(
                    ["git", "rev-parse", "--verify", "--quiet", "HEAD"],
                    cwd=self.workspace,
                    check=False,
                    **asuser.child(),
                )
            if done.returncode == 0:
                value = done.stdout.decode().strip() or None
        except OSError, TimeoutError:
            value = None
        self._git_head_value, self._git_head_time = value, now
        return value

    def _require_running(self) -> ClaudeRunner:
        """Return the active runner.

        Returns:
            The runner of the running session.

        Raises:
            SessionError: If no session accepts messages (stopped or still starting).
        """
        if self.state in ("stopped", "failed", "starting") or self.runner is None:
            raise SessionError("no Claude session is running (send session.start first)")
        return self.runner

    def _own_agent(self, step: Step) -> bool:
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
            step: The tool call; its `tool_input` is expected to carry `to`.

        Returns:
            True if `to` is the protocol id, the SDK id or the description of a subagent of
            this session; False for anything else, including when no session runs.
        """
        target = str(step.tool_input.get("to", "")).strip()
        if not target or self.runner is None:
            return False
        known: set[str] = set()
        for agent in self.runner.agents.values():
            known.update(
                value for value in (agent.agent_id, agent.sdk_agent_id, agent.description) if value
            )
        return target in known

    def _find_agent(self, agent_id: str) -> AgentInfo:
        """Return the running background subagent `agent_id`.

        Args:
            agent_id: Protocol agent id (id of the Agent tool call).

        Returns:
            The subagent's record.

        Raises:
            SessionError: If no session runs, the subagent is unknown, or it is not a running
                background subagent.
        """
        agent = self._require_running().agents.get(agent_id)
        if agent is None:
            raise SessionError(f"unknown subagent {agent_id!r}")
        if not agent.background or agent.status != "running":
            raise SessionError(
                "messages can only be sent to running background subagents; "
                "a foreground subagent blocks the main agent until it finishes"
            )
        return agent


def _add_changes(total: MarkChanges, part: MarkChanges) -> None:
    """Add what one checkout's honesty state changed to the changes of a whole step (D251).

    Args:
        total: The changes so far; changed in place: opened, closed, ignored and withdrawn
            are extended (each withdrawn content once). `dropped` and `review_required` are
            left to the caller.
        part: What one state's call changed.
    """
    total.opened += part.opened
    total.closed += part.closed
    total.ignored += part.ignored
    for one in part.withdrawn:
        if one not in total.withdrawn:
            total.withdrawn.append(one)


def _named(own: Mapping[str, str]) -> str:
    """Name a conversation's own settings for a log line.

    Args:
        own: Key -> value.

    Returns:
        E.g. "claude.effort = high, honesty.mode = track" (sorted by key).
    """
    return ", ".join(f"{key} = {value}" for key, value in sorted(own.items()))


def _some(items: Sequence[str]) -> str:
    """Join the first five of a list of names for a sentence a person reads.

    Args:
        items: The names, each cut to `NOTE_PATH_CHARS` characters.

    Returns:
        E.g. "a.py; b.py; c.py; d.py; e.py; and 3 more" for eight names.
    """
    rest = f"; and {len(items) - 5} more" if len(items) > 5 else ""
    return "; ".join(shown(one, NOTE_PATH_CHARS) for one in items[:5]) + rest


def _unix_line_ends(text: str) -> str:
    """Replace Windows and old Mac line ends by Unix ones.

    The VSCode extension does the same before it reports a save (`normaliseLineEnds`).

    Args:
        text: Any text.

    Returns:
        The text with no carriage return left.
    """
    return text.replace("\r\n", "\n").replace("\r", "\n")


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


def _mark_info(mark: HonestyMark) -> HonestyMarkInfo:
    """Return an honesty mark as the protocol carries it.

    Args:
        mark: The mark as the honesty state holds it.

    Returns:
        The same spot and reason and who opened it.
    """
    return HonestyMarkInfo(
        id=mark.id,
        path=mark.path,
        symbol=mark.symbol,
        reason=mark.reason,
        opened_by=mark.opened_by,
    )


async def _first_of(*events: anyio.Event) -> None:
    """Return as soon as one of `events` is set.

    Args:
        *events: The events to wait for.
    """
    async with anyio.create_task_group() as tg:

        async def wait(event: anyio.Event) -> None:
            """Wait for `event`, then cancel the waits for the other events.

            Args:
                event: The event to wait for.
            """
            await event.wait()
            tg.cancel_scope.cancel()

        for event in events:
            tg.start_soon(wait, event)
