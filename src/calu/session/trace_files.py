"""The trace files of a session and the final redaction before a commit.

The functions take the session as their first argument. `_start_traces`, `_end_traces` and
`_switch_traces` open and close the trace writer of `calu.traces` as the settings say.
`_known_secrets` and `add_trace_secret` name the values the redaction replaces, and
`_finalize_for_commit` runs the final redaction over what a commit adds.
"""

import json
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Literal

import anyio
from anyio.abc import TaskGroup

from calu import __version__
from calu.checkers import Step
from calu.checkers.changeset import CommitKind, classify_commit
from calu.config import PROVIDER_KEYS, PROVIDER_KEYS_BY_PREFIX, default_model
from calu.context.narrator import ClaudeOutput
from calu.defaults.instructions import final_redaction_instructions, redaction_instructions
from calu.models import resolve_model
from calu.protocol.messages import Log
from calu.recorder import model_name
from calu.session import events, honesty_states
from calu.session.shared import NARRATOR_DEADLINE_S, log, session_os_user
from calu.traces import Header, Redactor, Secrets, TraceRenderer, TraceWriter, session_directory
from calu.traces.finalize import final_redactor, finalize, plans, repository_of
from calu.traces.redact import redact_deterministic

if TYPE_CHECKING:
    from calu.session.core import Session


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


def add_trace_secret(session: Session, value: str, kind: str) -> None:
    """Name a value that a session trace must never hold (agent/records/PLAN.md D232).

    Args:
        session: The session.
        value: The secret, e.g. the client token of this session.
        kind: The type its placeholder names, e.g. "client token". A value the trace
            already holds keeps its first type, so this type is not used then.
    """
    session._trace_secrets.add(value, kind)


def _guard_traces(session: Session) -> None:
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

    Args:
        session: The session.
    """
    cfg = session.config.traces
    directory = cfg.directory if cfg.enabled else None
    session.rules.trace_directory = None if directory is None else session.workspace / directory
    session.rules.checkouts = session.checkouts  # worktrees are judged as checkouts (D251)
    session.rules.built_in = session.config.built_in_rules
    session._trace_dir = directory
    # The human diffs (D253) are calu's own output too, while they are recorded.
    diffs = session.config.human_diffs
    session._human_diffs_dir = diffs.directory if diffs.enabled else None
    session.rules.human_diffs_directory = (
        None if session._human_diffs_dir is None else session.workspace / session._human_diffs_dir
    )
    honesty_states._exclude_from_states(session)
    own = [path for path in (directory, session._human_diffs_dir) if path is not None]
    session.write_sets.excluded = tuple(own)


def _trace_settings(session: Session) -> tuple[object, ...]:
    """Return what decides which trace file is written and how.

    Args:
        session: The session.

    Returns:
        A tuple that is equal for two moments exactly if a trace started at either would
        hold the same text in the same place: the settings of the `traces` section that
        decide where the file is and what a block holds (empty while tracing is off)
        and whether a narrator exists.
    """
    cfg = session.config.traces
    if not cfg.enabled:
        return ("", session.narrator is not None)
    # `redactor_timeout_s` and `queue_blocks` bound the writer's work; `final_redaction`
    # and `final_timeout_s` govern the pass before a commit (`_finalize_for_commit`).
    # None of them changes what a block holds: a new value counts from the next trace
    # file on.
    shown = cfg.model_dump(
        exclude={"redactor_timeout_s", "queue_blocks", "final_redaction", "final_timeout_s"}
    )
    return (json.dumps(shown, sort_keys=True), session.narrator is not None)


def _start_traces(
    session: Session,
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
        session: The session.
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
    session._trace_as = _trace_settings(session)
    session._trace_stale = False
    left, session.traces = session.traces, None
    if left is not None:
        # A run that ended while this one started did not get to close its trace.
        tg.start_soon(left.close, "The session ended.")
    cfg = session.config.traces
    if not cfg.enabled:
        return
    try:
        names = {
            *PROVIDER_KEYS,
            *(name for names in PROVIDER_KEYS_BY_PREFIX.values() for name in names),
            *session._secret_env,
            *session.config.hidden_env,
        }
        session._trace_secrets.update(Secrets.from_environment(names))
        narrated = cfg.content == "narrated" and session.narrator is not None
        redactor: Redactor | None = None
        redactor_name: str | None = None
        if cfg.redact:
            model = session._models.get("trace-redactor") or (
                cfg.redactor_model.strip() or default_model(session.config.claude.use_bedrock)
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
            calu_session=session.store.session_id,
            claude_session=claude_session,
            project=session.project or session.workspace.name,
            started=started if cfg.header_times else None,
            user=user if cfg.header_user else None,
            claude_model=session.config.claude.model or "",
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
            session.workspace,
            session_directory(session.workspace, cfg.directory, started, user, cfg.layout),
            header,
            TraceRenderer(narrated, claude_session, turn_numbers=cfg.turn_numbers),
            session._trace_secrets,
            redactor=redactor,
            narrate=partial(_trace_narrate, session),
            report=partial(_trace_report, session),
            continues=None if resume_id is None else (resume_id, "forked" if forked else "resumed"),
            queue_blocks=cfg.queue_blocks,
            after=after,
            trace_root=session.workspace / cfg.directory,
            random_name=cfg.file_names == "random",
        )
        writer.start(tg)
        session.traces = writer
        session._trace_closed = anyio.Event()
    except Exception:
        log.exception("starting the session trace failed; the session runs without one")


async def _trace_narrate(session: Session, outputs: list[ClaudeOutput]) -> str:
    """Narrate text for the trace that the session did not narrate for a checker.

    Args:
        session: The session.
        outputs: The blocks of one trace block: Claude's thinking and text, and the
            messages, notices and channel messages the session passes in.

    Returns:
        The narration, or "" without a narrator.

    Raises:
        Exception: Whatever the narrator raises, and `TimeoutError` after
            `NARRATOR_DEADLINE_S`; the trace writer catches both.
    """
    narrator = session.narrator
    if narrator is None:
        return ""
    with anyio.fail_after(NARRATOR_DEADLINE_S):
        return await narrator.narrate(outputs)


def _known_secrets(session: Session) -> Secrets:
    """Collect the values a trace never holds, from the environment and the session.

    Side effects: adds the environment's secret values to `_trace_secrets`.

    Args:
        session: The session.

    Returns:
        `_trace_secrets`.
    """
    names = {
        *PROVIDER_KEYS,
        *(name for names in PROVIDER_KEYS_BY_PREFIX.values() for name in names),
        *session._secret_env,
        *session.config.hidden_env,
    }
    session._trace_secrets.update(Secrets.from_environment(names))
    return session._trace_secrets


def _arc_leaks(session: Session, text: str) -> bool:
    """Tell whether a channel message would carry a secret out (`calu.arc.link`).

    The test is the first stage of the trace redaction (`redact_deterministic`): the
    secret values calu knows (`_known_secrets`) and the shapes of keys and tokens. No
    model is asked.

    Side effects: as `_known_secrets`.

    Args:
        session: The session.
        text: The message an agent wants to post.

    Returns:
        True if that stage would replace anything in the text.
    """
    return redact_deterministic(text, _known_secrets(session)) != text


def _arc_names(session: Session) -> list[str]:
    """Give the names under which a channel message can address this session with "@".

    Args:
        session: The session.

    Returns:
        Claude's session id of the conversation and its first eight characters; empty
        while the session has no conversation.
    """
    conversation = session.session_id
    return [conversation, conversation[:8]] if conversation else []


async def _finalize_for_commit(session: Session, step: Step) -> tuple[str, str]:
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
        session: The session.
        step: The approved tool call.

    Returns:
        (refusal, note). `refusal` is "" if the commit may run; otherwise the reason for
        Claude why it is refused: the pass failed for a file, and committing it
        unfinalized is not allowed. `note` is `TRACES_STAGED_NOTE` naming the files when
        the pass staged trace files for the commit, else "": a note for Claude, so that it
        does not take those files for a mistake.
    """
    cfg = session.config.traces
    if not cfg.final_redaction or step.tool_name != "Bash":
        return "", ""
    cwd = Path(step.cwd or session.workspace)
    try:
        line = classify_commit(str(step.tool_input.get("command") or ""), cwd)
        if line.kind is not CommitKind.PLAIN:
            return "", ""
        repo = await anyio.to_thread.run_sync(repository_of, cwd)
        if repo is None:
            return "", ""
        directory = (session.workspace / cfg.directory).resolve()
        relative = directory.relative_to(repo.resolve()).as_posix()
    except Exception:
        return "", ""
    writer = session.traces
    if writer is not None and step.tool_use_id:
        # The blocks queued before the commit (its own tool call's block among them) may
        # still be in the per-block redaction; the pass reads the file on disk (D262).
        # No `await` between `settle` and `hold`, so that no block is appended in between.
        await writer.settle(cfg.redactor_timeout_s)
        writer.hold(cfg.final_timeout_s + COMMIT_HOLD_S)
        session._commit_hold = step.tool_use_id
    try:
        found = await anyio.to_thread.run_sync(plans, repo, "worktree", relative)
        if not found:
            return "", ""
        redactor: Redactor | None = None
        if cfg.redact:
            model = session._models.get("trace-redactor") or (
                cfg.redactor_model.strip() or default_model(session.config.claude.use_bedrock)
            )
            redactor = final_redactor(
                final_redaction_instructions(cfg.redactor_instructions),
                resolve_model(model),
                cfg.final_timeout_s,
            )
        outcome = await finalize(
            repo, "worktree", redactor, _known_secrets(session), staging=True, found=found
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
            await events._emit_safely(
                session,
                Log(level="info", message=f"session traces finalized for the commit: {summary}"),
            )
            staged = [f"`{result.path}`" for result in outcome.results if result.staged]
            if staged:
                note = TRACES_STAGED_NOTE.format(paths=", ".join(staged))
        return "", note
    _release_commit_hold(session, step.tool_use_id)
    await events._emit_safely(
        session,
        Log(
            level="warning",
            message=(
                f"the final redaction of the session traces failed ({problem}); the commit "
                "was refused"
            ),
        ),
    )
    return FINAL_PASS_FAILED.format(problem=problem), ""


def _release_commit_hold(session: Session, tool_use_id: str | None) -> None:
    """Let the trace writer append again once the commit it was held for is over.

    Args:
        session: The session.
        tool_use_id: The call that ended (its tool result) or was refused.
    """
    if tool_use_id and tool_use_id == session._commit_hold:
        session._commit_hold = None
        if session.traces is not None:
            session.traces.release()


async def _trace_report(session: Session, level: Literal["info", "warning"], message: str) -> None:
    """Pass a message of the trace writer to the clients' log; never raises.

    Args:
        session: The session.
        level: "info" for the file's path, "warning" for a problem.
        message: The sentence.
    """
    await events._emit_safely(session, Log(level=level, message=message))


async def _end_traces(session: Session, note: str) -> None:
    """Write what the trace still holds and end it; never raises.

    Args:
        session: The session.
        note: The last line of the file.
    """
    writer, session.traces = session.traces, None
    try:
        if writer is not None:
            await writer.close(note)
    except Exception:
        log.exception("ending the session trace failed")
    finally:
        session._trace_closed.set()


def _follow_traces(session: Session, before: tuple[object, ...]) -> None:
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
        session: The session.
        before: `_trace_settings` of the configuration that was replaced; used only if
            no trace was started in this session object yet.
    """
    _guard_traces(session)
    written_with = before if session._trace_as is None else session._trace_as
    session._trace_stale = _trace_settings(session) != written_with
    if not session._trace_stale:
        return
    if session.config.traces.enabled and not session._run_state.busy:
        return
    _switch_traces(session)


def _switch_traces(session: Session) -> None:
    """End the running trace file and, if tracing is on, start a new one.

    Side effects: the old file gets a last line and is closed in the background (and
    removed if no event added a block to it); a new writer is started in the run's task
    group, whose header says that it starts in the middle of a session and names the
    old file.

    Args:
        session: The session.
    """
    session._trace_stale = False
    old, session.traces = session.traces, None
    tg = session._run_state.tg
    note = (
        "this trace starts in the middle of a session, because the `traces` settings "
        "were switched on or changed while it ran"
    )
    if old is not None:
        events._spawn(session, old.close, "The trace ends here: the `traces` settings changed.")
        session._trace_closed.set()
    if tg is not None and not session._run_state.run_done.is_set():
        _start_traces(session, tg, claude_session=session.session_id, note=note, after=old)
    else:
        session._trace_as = _trace_settings(session)
