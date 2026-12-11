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

The package holds the lifecycle, the handling of the runner's events, the bookkeeping of
turns and narration, the requests of the clients, and the wiring of the components above.
The state of one run is in `calu.run_state`. `Session` (`core.py`) holds the state and its
public methods. The work is in functions that take the session as their first argument:

    lifecycle       start, run, stop, interrupt, resume
    events          the runner's events, turns, the state, `emit`
    tool_gate       a tool call from the hook to the recorded decision
    requests        the requests of the clients
    configuration   the checker agents, a reload of the settings
    subagents       a subagent's task and its result
    found_changes   changes found after a tool call, the remarks for Claude
    human_edits     the user's saves and the edits of commands, checked after the write
    honesty_states  the honesty state of each checkout, marks set by hand
    honesty_gate    the honesty state at the gate and after a tool result, trust
    review_runs     the honesty review
    dependents      changed contracts, the code that uses them, language servers
    claude_notes    the notes for Claude: markers, appeals, settings, marks
    decoy_watch     the decoy files
    trace_files     the trace files
    arc_link        ARC and messages from other sessions
    shared          constants and small types several modules use

A name in backticks below that begins with an underscore is a function of one of these
modules. This module imports `Session`, `SessionError` and `session_os_user` and exports
nothing else.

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

from calu.session.core import Session
from calu.session.shared import SessionError, session_os_user

__all__ = ["Session", "SessionError", "session_os_user"]
