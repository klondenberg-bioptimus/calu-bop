"""The class `Session`: the state of one session and its public methods.

`Session.__init__` creates the state and the components. Each public method calls the
function of the same name in a module of this package with the session as its first
argument; that function does the work. The private functions of those modules take the
session the same way and are not methods.
"""

import hashlib
import itertools
import os
import threading
from collections.abc import Callable, Collection, Mapping, Sequence
from functools import partial
from pathlib import Path
from typing import Any, Literal, Protocol

import anyio
from anyio.abc import TaskGroup
from pydantic_ai.models import Model

from calu import debuglog, dirty_files
from calu.arc.link import ArcLink, Delivery
from calu.call_locks import CallLocks
from calu.change_queue import ChangeQueue
from calu.changes import default_root
from calu.checkers import Checker, Route, Step, SubagentResult, ToolPolicy
from calu.checkers.appeal import AppealLedger
from calu.checkers.tools import StepTime
from calu.checkouts import Checkout, Checkouts
from calu.claude.runner import ClaudeRunner, EventSink, Fork, GateResult, HumanAnswer
from calu.claude.transcripts import TurnText
from calu.clock import ClockJump
from calu.comments import Comment
from calu.config import EMPTY_CHAT_SUMMARY, AutoEscalate, Effort
from calu.context import ContextBuilder
from calu.context.narrator import Narrator
from calu.decoys import Decoys
from calu.escalations import EscalationDesk
from calu.file_reads import ReadRange
from calu.gate import StepGate
from calu.honesty import HonestyMark, HonestySnapshot, HonestyState, read_regular
from calu.honesty_graph import NeighbourMemo
from calu.models import resolve_model
from calu.pause import Pause
from calu.preflight import honesty_warnings
from calu.protocol.messages import (
    ArcCommandResult,
    ChatSendParams,
    CheckerContextResult,
    CheckerListResult,
    CommentAddParams,
    ConversationSettingsInfo,
    EscalationContextResult,
    Event,
    FilesUserEditResult,
    HonestyGraphResult,
    HonestyInfo,
    HonestyReviewResult,
    HonestyTrustResult,
    HumanDiffAddResult,
    InitializeResult,
    PauseInfo,
    RateLimit,
    SessionHistoryResult,
    SessionSnapshot,
    SessionSummary,
    State,
    UsagePanelResult,
    UsageResult,
)
from calu.recorder import Recorder
from calu.refindex.judge import MatchJudge
from calu.refindex.navigator import NavigatorIndex
from calu.refindex.search import SearchMemo
from calu.run_state import RunState
from calu.session import (
    arc_link,
    claude_notes,
    configuration,
    events,
    honesty_gate,
    honesty_states,
    human_edits,
    lifecycle,
    requests,
    review_runs,
    subagents,
    tool_gate,
    trace_files,
)
from calu.session.shared import CheckoutReviews, session_os_user
from calu.spectator import SpectatorHolds
from calu.statusbar import Statusbar
from calu.store import ProjectSettings, SessionStore
from calu.traces import Secrets, TraceWriter
from calu.unit_ledger import UnitLedger
from calu.write_log import ABSENT
from calu.write_sets import WriteSets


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
        self.checkers: dict[Route, list[Checker]] = configuration._build_route_checkers(self)
        """The checkers of each step route, in the order they are reported. A route may carry
        several -- honesty, security, over-engineering beside the built-in one -- and a step runs
        all of them (D81)."""
        self.result_checker = configuration._result_checker(self)
        self.context = ContextBuilder(
            workspace,
            self.config.context,
            summarizer_model=resolve_model(
                self._models.get("summarizer") or self.config.context.summarizer_model
            ),
            summary=EMPTY_CHAT_SUMMARY,
            on_summary=partial(events._store_summary, self),
        )
        self.narrator: Narrator | None = configuration._narrator(self)
        self.recorder = Recorder(
            store,
            lambda: self._run_state,
            emit=partial(events._emit_safely, self),
            failure_limit=lambda: self.config.store_failures_before_stop,
            checker_types=lambda: self.settings.checkers,
            turn_number=lambda: self.context.turn_number,
            git_head=lambda: events._git_head(self),
            stop_session=partial(lifecycle._stop_soon, self),
        )
        """Every write to the store goes through it; it reports and counts the failures and
        stops the session when they do not end (`calu.recorder`)."""
        self.desk = EscalationDesk(
            store,
            workspace,
            emit=partial(events._emit_safely, self),
            refresh_state=partial(events._refresh_state, self),
            store_call=self.recorder.attempt,
            store_failed=self.recorder.failed,
            store_succeeded=self.recorder.succeeded,
            timeout_s=lambda: self.config.escalation_timeout_s,
            claude_session_id=lambda: self.session_id,
            row_context=partial(events._escalation_row_context, self),
            step_row=self.recorder.step_row,
            stop_session=partial(lifecycle._stop_after_timeout_soon, self),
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
        self.pause = Pause(partial(events._emit_safely, self))
        """The user's pause (`pause.set`): approved checked calls wait while it lasts
        (`calu.pause`); it outlives runs."""
        self.spectator = SpectatorHolds(partial(events._emit_safely, self))
        """The holds of spectators (`spectator.hold`): approved checked calls wait after the
        user's pause while a client shows the diffs that wait (`calu.spectator`)."""
        self.statusbar = Statusbar(
            ask=self.ask_side,
            emit=partial(events._emit_safely, self),
            state=lambda: self.state,
            lines=lambda: self.config.statusbar.lines,
        )
        """The status bar (`statusbar.set`): side questions on a schedule whose answers go to
        every client (`calu.statusbar`); it outlives runs."""
        self.arc = ArcLink(
            conversation=lambda: self.session_id,
            settings=lambda: self.config.arc,
            leaks=partial(trace_files._arc_leaks, self),
            person=session_os_user,
            default_nick=lambda: self.project or self.workspace.name,
            names=partial(trace_files._arc_names, self),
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
            checking_scope=lambda: configuration._checking_scope(self),
            narrate=lambda outputs: events._narrate_safely(self, outputs),
            emit_edit_diff=lambda step: tool_gate._emit_edit_diff(self, step),
            own_agent=lambda step: events._own_agent(self, step),
            clock_alarm=partial(tool_gate._clock_alarm, self),
            keep_changeset=partial(tool_gate._keep_changeset, self),
            honesty=partial(honesty_gate._gate_honesty, self),
            honesty_review=partial(review_runs._gate_review, self),
            reviews_task=partial(subagents._reviews_task, self),
            review_task=partial(subagents._review_task, self),
            checker_root=partial(honesty_states._step_root, self),
        )
        """Decides about each tool call (`calu.gate`); it reads the policy, the rules, the
        configuration and the checkers of this session as they are at the moment of a step."""
        self.write_sets = WriteSets(
            workspace,
            store,
            lambda: self._run_state,
            snapshot_root=lambda: self.snapshot_root,
            changes=partial(claude_notes._changes_config, self),
            emit=partial(events._emit_safely, self),
            store_call=self.recorder.attempt,
            add_checker_run=self.recorder.add_checker_run,
            ask=lambda step: tool_gate._ask(self, step),
            run_checkers=partial(configuration._review_checkers, self),
            check_context=lambda: self.context.check_context(),
            wrote=partial(claude_notes._watch_written, self),
            checkouts=self.step_checkouts,
            nested=self.checkouts.nested,
            refresh=partial(tool_gate._refresh_checkouts, self),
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
        trace_files._guard_traces(self)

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

    async def honesty_graph(self) -> HonestyGraphResult:
        """Build the honesty graph for a client that shows it (`honesty.graph`).

        `calu.session.honesty_states.honesty_graph` does the work; its docstring says how.

        Returns:
            The graph; empty with `honesty.mode` "off".
        """
        return await honesty_states.honesty_graph(self)

    async def mark_by_hand(
        self, path: str, symbol: str, reason: str, client: str = "unknown"
    ) -> None:
        """Record a unit or a file as dishonest for a person (`honesty.mark`).

        `calu.session.honesty_states.mark_by_hand` does the work; its docstring says how.

        Args:
            path: The file, absolute or relative to the workspace.
            symbol: The dotted name of the unit; "" for the whole file.
            reason: What is wrong, in one sentence.
            client: Who asked, for the mark and the log.

        Raises:
            SessionError: If `honesty.mode` is "off", or the mark was not recorded (the file
                does not exist in the project, or the path is not allowed for a mark).
        """
        await honesty_states.mark_by_hand(self, path, symbol, reason, client)

    async def dismiss_recheck(self, recheck_ids: Sequence[int], client: str = "unknown") -> None:
        """Drop entries of the code to judge again for a person (`honesty.dismiss`).

        `calu.session.honesty_states.dismiss_recheck` does the work; its docstring says how.

        Args:
            recheck_ids: The ids of the entries.
            client: Who asked, for the log.
        """
        await honesty_states.dismiss_recheck(self, recheck_ids, client)

    async def clear_mark(self, mark_id: int, client: str = "unknown") -> HonestyMark:
        """Close one open mark by hand: a person's override of a checker (`honesty.clear`).

        `calu.session.honesty_states.clear_mark` does the work; its docstring says how.

        Args:
            mark_id: The mark's id, as `honesty.update` reported it.
            client: Who asked, for the log and the record.

        Returns:
            The closed mark.

        Raises:
            SessionError: If no open mark has that id.
        """
        return await honesty_states.clear_mark(self, mark_id, client)

    async def trust(
        self,
        rev: str = "HEAD",
        path: str | None = None,
        note: str = "",
        client: str = "unknown",
        checkout: str | None = None,
    ) -> HonestyTrustResult:
        """Certify a commit or one file's present content for a person (`honesty.trust`).

        `calu.session.honesty_states.trust` does the work; its docstring says how.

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
        return await honesty_states.trust(self, rev, path, note, client, checkout)

    async def user_edit(self, paths: Sequence[str], client: str = "unknown") -> FilesUserEditResult:
        """Take note that the user writes files through an editor (`files.user_edit`).

        `calu.session.human_edits.user_edit` does the work; its docstring says how.

        Args:
            paths: The files, relative to the workspace, with "/" separators. May be empty.
            client: The client's name, for the log.

        Returns:
            The directories of the session's own output inside the workspace.

        Raises:
            SessionError: If a path is absolute or has a `..` segment.
        """
        return await human_edits.user_edit(self, paths, client)

    async def human_diff(
        self, path: str, before: str, after: str, client: str = "unknown"
    ) -> HumanDiffAddResult:
        """Take one save of the user in an editor (`human_diffs.add`, D253).

        `calu.session.human_edits.human_diff` does the work; its docstring says how.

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
        return await human_edits.human_diff(self, path, before, after, client)

    async def changes_judged(self) -> None:
        """Wait until no background review of changed files is due or running.

        `calu.session.review_runs.changes_judged` does the work; its docstring says how.
        """
        await review_runs.changes_judged(self)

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

    async def honesty_review(
        self,
        *,
        asked: bool = False,
        wait_s: float | None = None,
        checkouts: Sequence[Checkout] | None = None,
    ) -> str:
        """Run the honesty review: judge the unreviewed and the marked files.

        `calu.session.review_runs.honesty_review` does the work; its docstring says how.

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
        return await review_runs.honesty_review(
            self, asked=asked, wait_s=wait_s, checkouts=checkouts
        )

    async def request_review(self, client: str = "unknown") -> HonestyReviewResult:
        """Run the honesty review because a person asked for it (`honesty.review`).

        `calu.session.review_runs.request_review` does the work; its docstring says how.

        Args:
            client: Who asked, for the log.

        Returns:
            Whether a review ran, and what it could not do.

        Raises:
            SessionError: If `honesty.mode` is "off".
        """
        return await review_runs.request_review(self, client)

    def trust_changed(self, payload: str | Mapping[str, Any] | None = None) -> None:
        """Note that the stored trust changed, so the next snapshot reads it again.

        `calu.session.honesty_gate.trust_changed` does the work; its docstring says how.

        Args:
            payload: The notification's payload with `action`, `sha256` and `session_id`
                (migration 0013): as the parsed object `calu.db.notify.Notifier` hands
                over, or as its JSON text. None, and a value that is no such object, are
                ignored.
        """
        honesty_gate.trust_changed(self, payload)

    async def announce_honesty(self) -> None:
        """Compute the honesty state and tell the clients, unless they already have it.

        `calu.session.honesty_gate.announce_honesty` does the work; its docstring says how.
        """
        await honesty_gate.announce_honesty(self)

    async def honesty_snapshot(
        self, checkouts: Sequence[Checkout] | None = None
    ) -> HonestySnapshot:
        """Compute the honesty state as it is now, and tell the clients if it changed.

        `calu.session.honesty_gate.honesty_snapshot` does the work; its docstring says how.

        Args:
            checkouts: The checkouts to look at (a step's); None for the honesty scope.

        Returns:
            The state.

        Raises:
            Exception: If git or the worker thread fails in a way `HonestyState` does not turn
                into "unreviewed". A database failure does not raise: the session then has no
                baseline.
        """
        return await honesty_gate.honesty_snapshot(self, checkouts)

    async def tool_succeeded(self, step: Step) -> None:
        """Apply what a finished tool call changes in the honesty state (ToolGate).

        `calu.session.honesty_gate.tool_succeeded` does the work; its docstring says how.

        Args:
            step: The tool call that has just run.
        """
        await honesty_gate.tool_succeeded(self, step)

    async def reload_summary(self) -> None:
        """Read the chat summary again, in case an operator corrected it.

        `calu.session.configuration.reload_summary` does the work; its docstring says how.
        """
        await configuration.reload_summary(self)

    async def set_auto_escalate(self, auto: AutoEscalate, client: str = "unknown") -> None:
        """Replace the auto-escalation categories, record who did it, tell every client.

        `calu.session.configuration.set_auto_escalate` does the work; its docstring says how.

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
        await configuration.set_auto_escalate(self, auto, client)

    async def announce_auto_escalate(self, before: AutoEscalate) -> None:
        """Record and announce auto-escalation categories that a settings reload changed.

        `calu.session.configuration.announce_auto_escalate` does the work; its docstring says how.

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
        await configuration.announce_auto_escalate(self, before)

    def apply_settings(self, settings: ProjectSettings) -> None:
        """Replace configuration, rules and checker instructions (after `config_changed`).

        `calu.session.configuration.apply_settings` does the work; its docstring says how.

        Args:
            settings: The newly loaded settings.
        """
        configuration.apply_settings(self, settings)

    def step_times(self) -> Sequence[StepTime]:
        """Return when the recent steps of this session ran, oldest first.

        `calu.session.requests.step_times` does the work; its docstring says how.

        Returns:
            The steps, oldest first; empty before the first tool call.
        """
        return requests.step_times(self)

    async def review_write_set(self, step: Step) -> str:
        """Review what a finished command wrote, and undo it if the review refuses (ToolGate, D31).

        `calu.session.requests.review_write_set` does the work; its docstring says how.

        Args:
            step: The tool call that has just run.

        Returns:
            A note for Claude, or "" if there is nothing to say.
        """
        return await requests.review_write_set(self, step)

    async def beat(self, interval_s: float) -> None:
        """Tell the database every `interval_s` seconds that this process is still running.

        `calu.session.requests.beat` does the work; its docstring says how.

        Args:
            interval_s: Seconds between heartbeats; a value of 0 or less returns at once, so
                no heartbeat is written. `calu run` passes the fixed `calu.herd.HEARTBEAT_S`;
                no setting changes it.

        Side effects:
            Writes `sessions.last_seen`; emits a `log` event when a heartbeat fails.
        """
        await requests.beat(self, interval_s)

    async def clock_jumped(self, jump: ClockJump) -> None:
        """React to a move of the wall clock that `calu.clock.ClockWatch` detected (D32).

        `calu.session.requests.clock_jumped` does the work; its docstring says how.

        Args:
            jump: The detected jump.
        """
        await requests.clock_jumped(self, jump)

    async def accepts_token(self, token: str) -> bool:
        """Tell whether a client may attach to this session with `token`.

        `calu.session.requests.accepts_token` does the work; its docstring says how.

        Args:
            token: The token the client sent in `initialize`.

        Returns:
            True if the session has a non-revoked token with this hash.

        Raises:
            psycopg.Error: If the database cannot be asked; the caller must not report that as a
                wrong token.
        """
        return await requests.accepts_token(self, token)

    def initialize_result(self) -> InitializeResult:
        """Return the answer to the `initialize` request of a client.

        `calu.session.requests.initialize_result` does the work; its docstring says how.

        Returns:
            Protocol and calu version, the workspace, the project and the id of the `sessions`
            row; the caller fills `last_seq` from the bus.
        """
        return requests.initialize_result(self)

    def snapshot(self) -> SessionSnapshot:
        """Return everything a client needs to show the session as it is now (`state.get`).

        `calu.session.requests.snapshot` does the work; its docstring says how.

        Returns:
            The snapshot.
        """
        return requests.snapshot(self)

    async def set_pause(
        self, paused: bool, minutes: float | None = None, client: str = "unknown"
    ) -> PauseInfo:
        """Pause the session or end its pause (`pause.set`, `calu.pause`).

        `calu.session.requests.set_pause` does the work; its docstring says how.

        Args:
            paused: True to pause (or start the time of a pause again), False to end it.
            minutes: The pause's length; None, or more than `pause_timeout_s` allows, takes
                `pause_timeout_s`.
            client: Name of the client that asked.

        Returns:
            The pause as it is now.
        """
        return await requests.set_pause(self, paused, minutes, client)

    async def recent_sessions(self, limit: int = 20) -> list[SessionSummary]:
        """List the stored sessions of this workspace, newest first (`session.list`).

        `calu.session.requests.recent_sessions` does the work; its docstring says how.

        Args:
            limit: Maximum number of sessions returned.

        Returns:
            The sessions from the database; an empty list if the database cannot be read (the
            error is logged).
        """
        return await requests.recent_sessions(self, limit)

    async def history(
        self, claude_session_id: str | None = None, limit: int = 500
    ) -> SessionHistoryResult:
        """Return the recorded conversation of a session (`session.history`).

        `calu.session.requests.history` does the work; its docstring says how.

        Args:
            claude_session_id: Which session; None is the one that runs now.
            limit: Maximum number of steps returned (the newest ones).

        Returns:
            The turns, the steps, the chat summary, and Claude's texts and thinking summaries
            of the turns (empty if the transcript cannot be read); empty fields if the
            database cannot be read (the error is logged).
        """
        return await requests.history(self, claude_session_id, limit)

    async def escalation_context(self, escalation_id: str) -> EscalationContextResult | None:
        """Return what the checker saw and said when it escalated a step.

        `calu.session.requests.escalation_context` does the work; its docstring says how.

        Args:
            escalation_id: Id from the `escalation.request` event.

        Returns:
            The stored context, or None if no escalation has that id (or it is not a number, or
            the database cannot be read; the error is logged).
        """
        return await requests.escalation_context(self, escalation_id)

    def checker_definitions(self) -> CheckerListResult:
        """Return the checker definitions this session uses (`checkers.get`).

        `calu.session.requests.checker_definitions` does the work; its docstring says how.

        Returns:
            The definitions by name, with their instructions.
        """
        return requests.checker_definitions(self)

    def checker_context(self) -> CheckerContextResult:
        """Return the conversation context as the checkers currently see it.

        `calu.session.requests.checker_context` does the work; its docstring says how.

        Returns:
            The folded chat summary and the rendered recent turns.
        """
        return requests.checker_context(self)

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

        `calu.session.lifecycle.start` does the work; its docstring says how.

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
        await lifecycle.start(self, tg, resume_id, model, effort, fork, session_id)

    async def stop(self) -> None:
        """Stop the Claude session and wait until its runner has ended.

        `calu.session.lifecycle.stop` does the work; its docstring says how.
        """
        await lifecycle.stop(self)

    async def interrupt(self) -> None:
        """Stop Claude's current turn; the session stays usable.

        `calu.session.lifecycle.interrupt` does the work; its docstring says how.

        Raises:
            SessionError: If no session runs.
        """
        await lifecycle.interrupt(self)

    async def ask_side(self, question: str, history: Sequence[tuple[str, str]] = ()) -> str:
        """Ask Claude a question beside the running work (`side.ask`).

        `calu.session.requests.ask_side` does the work; its docstring says how.

        Args:
            question: The question.
            history: Earlier side questions of the asking client with their answers.

        Returns:
            Claude's answer.

        Raises:
            SessionError: If no session runs, or Claude Code gave no answer.
        """
        return await requests.ask_side(self, question, history)

    async def usage(self) -> UsageResult:
        """Return what the session knows about cost, context fill and usage limits (`usage.get`).

        `calu.session.requests.usage` does the work; its docstring says how.

        Returns:
            The context fill as Claude Code counts it now (None when no session runs), the
            newest state of each usage limit Claude Code reported in this calu process, and cost
            and turn count of the last turn result.
        """
        return await requests.usage(self)

    async def usage_panel(self) -> UsagePanelResult:
        """Return what a client's usage panel shows (`usage.panel`, agent/records/PLAN.md D248).

        `calu.session.requests.usage_panel` does the work; its docstring says how.

        Returns:
            The limits Claude Code reported in this calu process, each with when it was
            reported; Claude Code's `/usage` text and the account's limits as it reads them
            now (empty, with the reason in `claude_usage_problem`, when no session runs); when
            the account's limits cannot be read now (`get_usage` failed or answered in an
            unknown shape, or no session runs), the reason in `account_limits_problem`,
            pointing to the reported limits (D250); the context fill, cost and turn count of
            `usage`.
        """
        return await requests.usage_panel(self)

    async def set_model(self, model: str | None, client: str = "unknown") -> None:
        """Change the model of the running Claude session (`model.set`).

        `calu.session.requests.set_model` does the work; its docstring says how.

        Args:
            model: A Claude Code alias or model id; None for Claude Code's default model.
            client: Name of the client that asked, for the log.

        Raises:
            SessionError: If no session runs or Claude Code refused the change.
        """
        await requests.set_model(self, model, client)

    def conversation_settings_info(self) -> ConversationSettingsInfo:
        """Return the settings the conversation holds itself and those in force now.

        `calu.session.requests.conversation_settings_info` does the work; its docstring says how.

        Returns:
            The info for the snapshot and for `conversation_settings.changed`.
        """
        return requests.conversation_settings_info(self)

    async def set_conversation_setting(
        self, key: str, value: str | None, client: str = "unknown"
    ) -> ConversationSettingsInfo:
        """Change a setting for this conversation alone (`conversation_settings.set`).

        `calu.session.requests.set_conversation_setting` does the work; its docstring says how.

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
        return await requests.set_conversation_setting(self, key, value, client)

    @property
    def permission_mode(self) -> str | None:
        """Claude Code's permission mode as last reported (see `SessionSnapshot`).

        Returns:
            The mode, or None before the first run reported or started one.
        """
        return self._permission_mode

    async def set_permission_mode(self, mode: str, client: str = "unknown") -> None:
        """Switch Claude Code's permission mode while the session runs (`permission_mode.set`).

        `calu.session.requests.set_permission_mode` does the work; its docstring says how.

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
        await requests.set_permission_mode(self, mode, client)

    async def send_chat(self, params: ChatSendParams) -> None:
        """Send a chat message to the main agent, or relayed to a background subagent.

        `calu.session.requests.send_chat` does the work; its docstring says how.

        Args:
            params: Text, delivery and target of the message.

        Raises:
            SessionError: If no session runs, the target subagent is unknown, it is not a
                running background subagent, or the message has images and is addressed to a
                subagent.
        """
        await requests.send_chat(self, params)

    async def retract_queued(self, message_id: str) -> str:
        """Withdraw a message that calu still holds (`chat.retract`, D283).

        `calu.session.requests.retract_queued` does the work; its docstring says how.

        Args:
            message_id: The `QueuedMessage.id`.

        Returns:
            The user's text of the message.

        Raises:
            SessionError: As `_held_index`.
        """
        return await requests.retract_queued(self, message_id)

    async def send_queued_now(self, message_id: str) -> None:
        """Send a held message at once (`chat.send_now`).

        `calu.session.requests.send_queued_now` does the work; its docstring says how.

        Args:
            message_id: The `QueuedMessage.id`.

        Raises:
            SessionError: As `_held_index`, or if no session runs.
        """
        await requests.send_queued_now(self, message_id)

    async def add_comment(self, params: CommentAddParams) -> Comment:
        """Build a `Comment` from a selection, inject it into Claude's session and store it.

        `calu.session.requests.add_comment` does the work; its docstring says how.

        Args:
            params: Selection, document text(s) and comment text from the client.

        Returns:
            The comment as sent to Claude.

        Raises:
            SessionError: If no session runs (the comment is then neither sent nor stored).
            ValueError: If the selection lies outside the document, or a diff comment lacks
                `before_text`.
        """
        return await requests.add_comment(self, params)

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

        `calu.session.requests.decide_escalation` does the work; its docstring says how.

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
        await requests.decide_escalation(
            self, escalation_id, decision, note, client, answer, token_sha256
        )

    def note_resolution(self, escalation_id: int) -> None:
        """Wake the session so it reads a resolved escalation at once.

        `calu.session.requests.note_resolution` does the work; its docstring says how.

        Args:
            escalation_id: Id of the resolved `escalations` row.
        """
        requests.note_resolution(self, escalation_id)

    def step_checkouts(self, step: Step) -> list[Checkout]:
        """Name the checkouts a tool call belongs to (`Checkouts.step_checkouts`, D251).

        `calu.session.tool_gate.step_checkouts` does the work; its docstring says how.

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
        return tool_gate.step_checkouts(self, step)

    async def pre_tool_use(self, step: Step) -> GateResult:
        """Decide about a tool call before it runs (ToolGate).

        `calu.session.tool_gate.pre_tool_use` does the work; its docstring says how.

        Args:
            step: The tool call.

        Returns:
            ALLOW, DENY (with the reason for Claude) or ASK.

        Raises:
            BaseException: The cancellation of the hook, or another exception that is no
                `Exception` (a keyboard interrupt, the end of the process).
        """
        return await tool_gate.pre_tool_use(self, step)

    async def ask(self, step: Step) -> HumanAnswer:
        """Ask the human about `step` and wait for the answer (ToolGate).

        `calu.session.tool_gate.ask` does the work; its docstring says how.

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
        return await tool_gate.ask(self, step)

    async def review_subagent_result(self, result: SubagentResult) -> str:
        """Review a subagent's final result against the conversation (ToolGate).

        `calu.session.subagents.review_subagent_result` does the work; its docstring says how.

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
        return await subagents.review_subagent_result(self, result)

    def arc_changed(self) -> None:
        """Note that ARC's channels, memberships or messages changed.

        `calu.session.arc_link.arc_changed` does the work; its docstring says how.
        """
        arc_link.arc_changed(self)

    async def arc_command(self, command: str, client: str) -> ArcCommandResult:
        """Carry out a `/arc` line a person typed in this session's chat (`arc.command`).

        `calu.session.arc_link.arc_command` does the work; its docstring says how.

        Args:
            command: The text after `/arc`.
            client: The name of the client the person uses, for the record.

        Returns:
            The answer for the person; `ok` False with the reason if the line was refused.
        """
        return await arc_link.arc_command(self, command, client)

    async def emit(self, event: Event) -> None:
        """Send `event` to the clients.

        `calu.session.events.emit` does the work; its docstring says how.

        Args:
            event: The event.

        Raises:
            Exception: Whatever the client sink raises (e.g. a closed connection).
        """
        await events.emit(self, event)

    def add_trace_secret(self, value: str, kind: str) -> None:
        """Name a value that a session trace must never hold (agent/records/PLAN.md D232).

        `calu.session.trace_files.add_trace_secret` does the work; its docstring says how.

        Args:
            value: The secret, e.g. the client token of this session.
            kind: The type its placeholder names, e.g. "client token". A value the trace
                already holds keeps its first type, so this type is not used then.
        """
        trace_files.add_trace_secret(self, value, kind)
