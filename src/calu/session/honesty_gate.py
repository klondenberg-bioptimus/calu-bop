"""The honesty state at the gate and after a tool result, trust and moved HEADs.

The functions take the session as their first argument. `honesty_snapshot` and
`_gate_honesty` compute the state a step is decided from; `_refresh_trust` reads the
baseline and the stored trust again and `_settle_moves` follows a moved HEAD.
`_keep_honesty` keeps the honesty checker's answer with the call, `_mark_at_once` records
its marks on existing code, and `tool_succeeded` with `_apply_honesty` applies the rest
after the tool result, including the certification of a commit (`_certify`). The module
also watches git-ignored files a command names (`_watch_ignored`, `_ignored_at_gate`) and
sends the honesty state to the clients (`_emit_honesty`, `announce_honesty`).
"""

import json
from collections.abc import Collection, Mapping, Sequence
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

import anyio

from calu.checkers import CodeMark, Decision, Route, Step
from calu.checkers.policy import EDIT_TOOLS, SHELL_TOOLS
from calu.checkouts import Checkout, checkout_name, worktree_name
from calu.config import COMMIT_ENFORCING
from calu.dependents import ContractChange
from calu.gate import Decided
from calu.honesty import (
    NOTE_LIMIT,
    ExcludedFiles,
    GeneratedRules,
    GitError,
    HonestyMark,
    HonestySnapshot,
    HonestyState,
    MarkChanges,
    combine_snapshots,
    commits_only,
    find_baseline,
    mark_place,
    resolve_commit,
    run_git,
)
from calu.ignored_files import ignored_named, written_paths
from calu.protocol.messages import HonestyInfo, HonestyMarkInfo, HonestyUpdate, Log
from calu.run_state import PendingHonesty
from calu.session import (
    claude_notes,
    dependents,
    events,
    found_changes,
    honesty_states,
    review_runs,
    tool_gate,
)
from calu.session.shared import CERTIFIER, _add_changes, log

if TYPE_CHECKING:
    from calu.session.core import Session


CONTRACT_UNCHANGED = (
    "honesty: {cause} changed its signature or doc comment, not its contract (the honesty "
    "checker of the edit); the code that uses it keeps its status"
)
"""The log line when the honesty checker said that an edit leaves a unit's contract as it was
(`tool_gate._note_honesty`)."""


TRUST_NOTICES_KEPT = 256
"""For how many withdrawn contents the session keeps the withdrawing session's id
(`Session.trust_changed`)."""


TRUST_WITHDRAWN = (
    "honesty: the stored trust of {path} was withdrawn ({by}); it is unreviewed now and "
    "waits for the honesty review"
)
"""The log line for a file of this session whose stored trust another session, a person or
an operator withdrew (`honesty_gate._refresh_trust`). Claude is not told: the file was not
written."""


HEAD_MOVED = (
    "honesty: HEAD of the {checkout} moved from {before} to {head}; {count} file(s) it "
    "changed are reviewed against their earlier content, and the code here that uses a "
    "changed contract is judged again"
)
"""The log line for a move of a checkout's HEAD that gave files settled contents
(`honesty_gate._settle_moves`)."""


HEAD_MOVED_MANY = (
    "; that is more than one honesty review reads ({limit}, honesty.review_max_files), so "
    "a step that needs this checkout clean waits for a person, who certifies the new HEAD "
    "with `{command}`"
)
"""Added to `HEAD_MOVED` when more files changed than one review reads."""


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


def trust_changed(session: Session, payload: str | Mapping[str, Any] | None = None) -> None:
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
        session: The session.
        payload: The notification's payload with `action`, `sha256` and `session_id`
            (migration 0013): as the parsed object `calu.db.notify.Notifier` hands
            over, or as its JSON text. None, and a value that is no such object, are
            ignored.
    """
    session._trust_stale = True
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
            session._withdrawn_by[sha256] = by if isinstance(by, str) else ""
            while len(session._withdrawn_by) > TRUST_NOTICES_KEPT:
                del session._withdrawn_by[next(iter(session._withdrawn_by))]


async def announce_honesty(session: Session) -> None:
    """Compute the honesty state and tell the clients, unless they already have it.

    Called at the start, after a settings reload, after a trust command and after a mark
    was cleared. With `honesty.mode` "off" only the mode is sent, and only if the clients
    were told another one. Never raises: a state that cannot be computed is logged.

    Args:
        session: The session.
    """
    if session.config.honesty.mode == "off":
        await _emit_honesty(session, None)
        return
    try:
        await session.honesty_snapshot()
    except Exception:
        log.exception("computing the honesty state failed")


async def honesty_snapshot(
    session: Session, checkouts: Sequence[Checkout] | None = None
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
        session: The session.
        checkouts: The checkouts to look at (a step's); None for the honesty scope.

    Returns:
        The state.

    Raises:
        Exception: If git or the worker thread fails in a way `HonestyState` does not turn
            into "unreviewed". A database failure does not raise: the session then has no
            baseline.
    """
    async with session._honesty_lock:
        await anyio.to_thread.run_sync(partial(honesty_states._scope_states, session), checkouts)
        await _refresh_trust(session)
        snapshot = await anyio.to_thread.run_sync(
            partial(_settled_snapshot, session), _take_written(session), checkouts
        )
    if checkouts is None:
        await _emit_honesty(session, snapshot)
    return snapshot


def _settled_snapshot(
    session: Session, written: Collection[str], checkouts: Sequence[Checkout] | None = None
) -> HonestySnapshot:
    """Close the marks whose code is gone and compute the state (reads git and files).

    For a worker thread: the state's methods wait for one another and read many files.

    Args:
        session: The session.
        written: Files that commands wrote since the last look (`_take_written`); they
            are watched from now on. A file in a worktree outside the honesty scope
            brings that worktree into the scope (`_watch_all` with `wrote`).
        checkouts: The checkouts to look at; None for the honesty scope
            (`_used_checkouts`).

    Returns:
        The state after that, combined over the checkouts (`combine_snapshots`): for a
        step, or as the overview of the whole session when `checkouts` is None.
    """
    _watch_all(session, written, wrote=True)
    parts: list[HonestySnapshot] = []
    for state in honesty_states._scope_states(session, checkouts):
        state.close_stale()
        parts.append(state.snapshot())
    if checkouts is None:
        labels = [
            session.checkouts.label(state.root)
            for state in honesty_states._scope_states(session, None)
        ]
        return combine_snapshots(parts, labels)
    return combine_snapshots(parts)


def _watches_ignored(session: Session, step: Step) -> bool:
    """Tell whether the session looks for the git-ignored files a tool call names.

    Args:
        session: The session.
        step: The tool call.

    Returns:
        True for a shell command (`SHELL_TOOLS`) while `honesty.mode` is "enforce" and
        `honesty.exclude_ignored` is off. With `honesty.exclude_ignored` on, the honesty
        checks leave every ignored file out (`ExcludedFiles`), so no such file is
        watched for a command that writes or runs it.
    """
    cfg = session.config.honesty
    return cfg.mode == "enforce" and not cfg.exclude_ignored and step.tool_name in SHELL_TOOLS


def _watch_ignored(session: Session, step: Step) -> None:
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
        session: The session.
        step: The shell command.
    """
    command = str(step.tool_input.get("command", ""))
    roots = [session.workspace, *(checkout.root for checkout in session.checkouts.all())]
    cwd = Path(step.cwd or session.workspace)
    found = ignored_named(command, cwd, session.rules, roots)
    if found:
        _watch_all(session, [str(path) for path in found], wrote=False)


def _ignored_at_gate(session: Session, step: Step) -> list[str]:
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
        session: The session.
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
    roots = [session.workspace, *(checkout.root for checkout in session.checkouts.all())]
    cwd = Path(step.cwd or session.workspace)
    found = ignored_named(command, cwd, session.rules, roots)
    if not found:
        return []
    written = written_paths(command, cwd)
    _watch_all(session, [str(path) for path in found if path in written], wrote=True)
    states = honesty_states._scope_states(session, session.step_checkouts(step))
    names: list[str] = []
    for path in found:
        if path in written:
            continue
        state = honesty_states._known_state(session, path)
        if state is None or state not in states or state.is_reviewed(path):
            continue
        name = state.key(path)
        if name not in names:
            names.append(name)
    return names


def _watch_all(session: Session, paths: Collection[str], *, wrote: bool) -> None:
    """Watch files that commands wrote or named, each in the state of its checkout (D251).

    For a worker thread. What happens with a file of a worktree outside the honesty
    scope (`_used_checkouts`) depends on `wrote`:

        True   the session wrote the file, so its worktree enters the scope and the
               file is watched there
        False  the file is not watched: no state judges it until the session touches
               that worktree

    Side effects: with `wrote`, may create honesty states (`_state_for_path`).

    Args:
        session: The session.
        paths: Paths relative to the session directory, or absolute.
        wrote: Whether the session wrote the files: a measured write set names them,
            or the shell parser says a command of the session writes them. False for
            files a command only names.
    """
    for path in paths:
        state = (
            honesty_states._state_for_path(session, path)
            if wrote
            else honesty_states._known_state(session, path)
        )
        if state is not None:
            state.watch(path)


def _take_written(session: Session) -> set[str]:
    """Hand out the files that measured write sets named since the last call.

    Called on the event loop, where `_watch_written` adds to the set.

    Args:
        session: The session.

    Returns:
        The paths, relative to the workspace; the session's set is empty afterwards.
    """
    written, session._written = session._written, set()
    return written


async def _gate_honesty(session: Session, step: Step) -> HonestySnapshot | None:
    """Give the gate the honesty state for a step (`StepGate`'s `honesty`).

    Args:
        session: The session.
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
    mode = session.config.honesty.mode
    if mode == "off":
        return None
    try:
        pending: list[str] = []
        if _watches_ignored(session, step):
            pending = await anyio.to_thread.run_sync(partial(_ignored_at_gate, session), step)
        scope = await anyio.to_thread.run_sync(session.step_checkouts, step)
        edited = await anyio.to_thread.run_sync(partial(tool_gate._edit_checkout, session), step)
        if edited is not None:
            # An edit is judged in the checkout of its file (requirement 109, rule 3):
            # its checkers' note shows that checkout's state.
            scope = [edited]
        if scope == honesty_states._used_checkouts(session):
            snapshot = await session.honesty_snapshot()  # the whole session: the clients get it
        else:
            snapshot = await session.honesty_snapshot(scope)
        if pending and not snapshot.unreviewed.everything:
            # Named ignored files that are not reviewed count for this decision only
            # (agent/records/notes/cases/honesty-mark-on-read-ignored-file.md). The
            # clients got the state above without them.
            paths = tuple(sorted({*snapshot.unreviewed.paths, *pending}))
            snapshot = replace(snapshot, unreviewed=replace(snapshot.unreviewed, paths=paths))
        if review_runs._review_pending(session, (checkout.root for checkout in scope)):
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


async def _head(session: Session, root: Path | None = None) -> str | None:
    """Read the commit id of HEAD now, without the cache of `_git_head`.

    Args:
        session: The session.
        root: The checkout whose HEAD is read; None for the session directory.

    Returns:
        The full commit id; None if the directory is in no repository, has no commit yet,
        or git could not be asked.
    """
    try:
        answer = await anyio.to_thread.run_sync(
            run_git, root or session.workspace, ["rev-parse", "--verify", "--quiet", "HEAD"]
        )
    except GitError:
        return None
    return answer.decode(errors="replace").strip() or None


async def _refresh_trust(session: Session) -> None:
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

    Args:
        session: The session.
    """
    cfg = session.config.honesty
    with session._states_guard:
        states = dict(session._states)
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
            session._trust_stale = True
    heads = {root: await _head(session, root) for root in states}
    moved = any(
        head is not None and session._heads_settled.get(root) != head
        for root, head in heads.items()
    )
    if not session._trust_stale and heads == session._honesty_heads and not moved:
        return
    session._trust_stale = False  # a change announced while this reads sets it again
    try:
        baselines = {
            root: await find_baseline(
                root, session.store.trusted_among, minimum=state.sufficient_trust
            )
            for root, state in states.items()
        }
        hashes = await session.store.trusted_file_sources()
    except Exception as exc:
        log.exception("reading the stored trust failed")
        for state in states.values():
            state.baseline = None
        session.honesty.trusted_hashes = {}
        session._trust_stale = True
        await events._emit_safely(
            session,
            Log(
                level="warning",
                message=(
                    "honesty: the trusted commits could not be read "
                    f"({type(exc).__name__}: {exc}); the session has no baseline until "
                    "they can"
                ),
            ),
        )
        return
    for root, state in states.items():
        state.baseline = baselines[root]
    lost = set(session.honesty.trusted_hashes) - set(hashes)
    session.honesty.trusted_hashes = hashes
    session._honesty_heads = heads
    await _settle_moves(session, states, heads)
    if lost:
        await _log_withdrawn(session, lost)


async def _settle_moves(
    session: Session, states: Mapping[Path, HonestyState], heads: Mapping[Path, str | None]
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
        session: The session.
        states: The states of the honesty scope, by checkout root.
        heads: The HEAD of each, as just read; None where git could not tell.
    """
    units = review_runs._judges_units(session)
    cfg = session.config.honesty
    labels = {checkout.root: checkout.label for checkout in session.checkouts.all()}
    for root, state in states.items():
        head = heads.get(root)
        if head is None:
            continue
        before = session._heads_settled.get(root)
        if before == head:
            continue
        session._heads_settled[root] = head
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
            await events._emit_safely(
                session,
                Log(
                    level="warning",
                    message=(
                        f"honesty: HEAD of the {checkout_name(label)} moved from "
                        f"{before[:12]} to {head[:12]}, and git could not list what "
                        f"changed ({exc}); the code that uses those files is not judged "
                        "again"
                    ),
                ),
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
        await events._emit_safely(
            session, Log(level="warning" if many else "info", message=message)
        )


async def _release_moves(session: Session, commit_id: str) -> None:
    """Drop the settled contents of HEAD moves where a person certified the new HEAD.

    For each checkout of the honesty scope whose HEAD is `commit_id`, the settled
    contents that moves of HEAD gave its files are dropped
    (`HonestyState.release_moved`). That HEAD then counts as settled
    (`_heads_settled`). The code of that checkout that uses those files is not judged
    again because of the moves: the person's certification stands for them. Settled
    contents that the session's reviews and edits set stay.

    Side effects: those above; reads each checkout's HEAD. Takes `_honesty_lock`.

    Args:
        session: The session.
        commit_id: The full id of the commit a person just certified.
    """
    async with session._honesty_lock:
        with session._states_guard:
            states = dict(session._states)
        for root, state in states.items():
            if await _head(session, root) != commit_id:
                continue
            session._heads_settled[root] = commit_id
            await anyio.to_thread.run_sync(state.release_moved)


async def _log_withdrawn(session: Session, lost: Collection[str]) -> None:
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
        session: The session.
        lost: The SHA-256 of each content whose stored row is gone since the last read.
    """

    def find() -> list[tuple[str, str]]:
        """Find the files at a lost content that count as unreviewed now.

        Returns:
            (file name, SHA-256) of each.
        """
        found: list[tuple[str, str]] = []
        for state in honesty_states._scope_states(session, None):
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
        by = session._withdrawn_by.get(sha256)
        if by is None:
            who = "the withdrawing session is not known"
        elif by == "":
            who = "by an operator"
        else:
            who = f"by session {by}"
        await events._emit_safely(
            session, Log(level="info", message=TRUST_WITHDRAWN.format(path=key, by=who))
        )


def _worktree_names(session: Session) -> list[str]:
    """Name the project's worktrees for the clients (`HonestyInfo.worktrees`).

    Args:
        session: The session.

    Returns:
        `worktree_name` of each worktree the registry knows, sorted.
    """
    return sorted(worktree_name(checkout.label) for checkout in session.checkouts.others)


async def _announce_worktrees(session: Session) -> None:
    """Send `honesty.update` with the new list of worktrees, when it changed.

    The rest of the honesty state is the one last sent; it is computed again at the next
    checked step as before. Never raises.

    Args:
        session: The session.
    """
    names = _worktree_names(session)
    if names == session._honesty_sent.worktrees:
        return
    session._honesty_sent = session._honesty_sent.model_copy(update={"worktrees": names})
    await events._emit_safely(session, HonestyUpdate(**session._honesty_sent.model_dump()))


async def _emit_honesty(session: Session, snapshot: HonestySnapshot | None) -> None:
    """Tell the clients the honesty state, unless they already have exactly this.

    Side effects: emits `honesty.update` and remembers what it sent.

    Args:
        session: The session.
        snapshot: The state as computed; None sends only the mode, whether a review
            runs, and the worktree names (for the mode "off").
    """
    info = HonestyInfo(
        mode=session.config.honesty.mode,
        review_running=session._review_running,
        worktrees=_worktree_names(session),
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
                    f"{unit.label()} (uses {unit.used()})" for unit in snapshot.recheck[:NOTE_LIMIT]
                ],
                "clean": snapshot.clean,
            }
        )
    if info == session._honesty_sent:
        return
    session._honesty_sent = info
    await events._emit_safely(session, HonestyUpdate(**info.model_dump()))


def _keep_honesty(
    session: Session,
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
        session: The session.
        step: The tool call.
        decided: The gate's decision with the checkers' answers.
        expected: For an edit, the SHA-256 `HonestyState.expect_edit` computed before the
            checkers judged it; None otherwise.
        contracts: For an edit, the definitions whose signature or doc comment it changes
            (`_contract_changes`); None or [] otherwise.
    """
    if session.config.honesty.mode == "off" or not step.tool_use_id:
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
        edit_path = str(Path(step.cwd or session.workspace) / raw) if raw else None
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
        followed += dependents._named_contracts(session, edit_path, decided.runs)
    session._run_state.call(step.tool_use_id).honesty = PendingHonesty(
        marks=marks,
        edit_path=edit_path,
        expected_sha256=expected,
        checked=checked,
        recheck_shown=decided.recheck_shown,
        clean_commit=decided.clean_commit,
        contracts=followed,
        same_contracts=[change.cause for change in same],
        marks_root=honesty_states._step_root(session, step) if marks else None,
    )


async def tool_succeeded(session: Session, step: Step) -> None:
    """Apply what a finished tool call changes in the honesty state (ToolGate).

    The runner calls this after a tool call succeeded, while the agent waits, so the next
    step is judged with the state after this one. Calling it again for the same call, or
    for a call that keeps nothing, does nothing.

    Args:
        session: The session.
        step: The tool call that has just run.
    """
    await _apply_honesty(session, step.tool_use_id or "", ok=True)


async def _mark_at_once(session: Session, step: Step, decided: Decided) -> None:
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
        session: The session.
        step: The tool call.
        decided: The gate's decision with the checkers' answers.
    """
    if session.config.honesty.mode == "off" or decided.route is not Route.COMMAND:
        return
    marks = [
        (checker.name, list(run.decision.marks_dirty), list[CodeMark]())
        for checker, run in decided.runs
        if checker.judges_honesty and run.decision.marks_dirty
    ]
    if marks:
        root = await anyio.to_thread.run_sync(partial(honesty_states._step_root, session), step)
        await _apply_record(session, PendingHonesty(marks=marks, marks_root=root))


async def _apply_honesty(session: Session, tool_use_id: str, ok: bool) -> None:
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
        session: The session.
        tool_use_id: Claude's id of the call.
        ok: Whether the tool result arrived without error.
    """
    # In every honesty mode: the write log learns that the call ended.
    await found_changes._note_call_ends(session, tool_use_id)
    call = session._run_state.peek(tool_use_id)
    pending, call.honesty = call.honesty, None
    scope, call.write_scope = call.write_scope, None
    written, call.written = call.written, None
    session._run_state.release(tool_use_id)
    if session.config.honesty.mode == "off":
        return
    if not ok:
        # Nothing of the record is applied. What the call wrote is still reviewed.
        if review_runs._judges_units(session):
            roots = await _written_roots(session, tool_use_id, None, written, failed=True)
            await review_runs._note_change(session, roots)
        session._contents_before.pop(tool_use_id, None)
        return
    if pending is not None:
        await _record_checked(session, pending)
        for cause in pending.same_contracts:
            await events._emit_safely(
                session, Log(level="info", message=CONTRACT_UNCHANGED.format(cause=cause))
            )
    # With `honesty.judging` "units" the files the call wrote are judged from the queue.
    if review_runs._judges_units(session):
        if pending is not None and await _judged_at_gate(session, pending):
            scope = None
        await review_runs._note_change(
            session, await _written_roots(session, tool_use_id, scope, written)
        )


async def _judged_at_gate(session: Session, pending: PendingHonesty) -> bool:
    """Tell whether the gate's honesty checker judged an edit in full (requirement 80).

    Such an edit needs no background review: the checker verified or marked the file
    before the write.

    Args:
        session: The session.
        pending: The applied record of the call.

    Returns:
        True for an edit of the edit tools that the honesty checker judged and every
        checker approved (`PendingHonesty.checked`), whose users need no new judgement
        (no contract change followed), and whose file needs no review now
        (`HonestyState.judged`). False otherwise.
    """
    if pending.edit_path is None or not pending.checked or pending.contracts:
        return False
    state = honesty_states._known_state(session, pending.edit_path)
    if state is None:
        return False
    return await anyio.to_thread.run_sync(state.judged, pending.edit_path)


async def _written_roots(
    session: Session,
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
        session: The session.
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
        found = [session.checkouts.of(path) or session.checkouts.main for path in paths]
        unique = list(dict.fromkeys(found))
        honesty_states._use_checkouts(session, unique)
        return [checkout.root for checkout in unique]

    try:
        if written is not None:
            return await anyio.to_thread.run_sync(measured, written)
        if not scope and not failed:
            return []
        before = session._contents_before.get(tool_use_id)
        if before is None:
            return list(scope or ())
        return await anyio.to_thread.run_sync(partial(_changed_roots, session), before)
    except Exception:
        log.exception("finding the checkouts a call wrote to failed")
        return list(scope or ())


def _changed_roots(session: Session, before: Mapping[Path, Mapping[str, str]]) -> list[Path]:
    """Name the checkouts whose files differ from what they were (for a worker thread).

    Args:
        session: The session.
        before: Checkout root -> path -> SHA-256 of each file's content, as
            `_contents_now` found them earlier.

    Returns:
        The roots of the checkouts in `before` whose files now differ: a file with other
        bytes, a new file or a removed one. A checkout the registry no longer lists is
        left out.
    """
    known = {checkout.root: checkout for checkout in session.checkouts.all()}
    changed: list[Path] = []
    for root, files in before.items():
        checkout = known.get(root)
        if checkout is None:
            continue
        now = found_changes._contents_now(session, [checkout]).get(root, {})
        if now != files:
            changed.append(root)
    return changed


async def _record_checked(session: Session, pending: PendingHonesty) -> None:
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
        session: The session.
        pending: What to apply, with the contract changes of the edit.
    """
    if pending.contracts:
        await dependents._judge_dependents(session, pending.contracts)
    await _apply_record(session, pending)


async def _apply_record(session: Session, pending: PendingHonesty) -> None:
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
        session: The session.
        pending: What to apply.
    """
    try:
        async with session._honesty_lock:
            changes, store = await anyio.to_thread.run_sync(
                partial(_record_result, session), pending, _take_written(session)
            )
            for sha256 in changes.withdrawn:
                await session.recorder.attempt(
                    "withdrawing the stored trust of a file content",
                    session.store.distrust_file(sha256, CERTIFIER),
                )
            for sha256, path in store:
                await session.recorder.attempt(
                    "storing a verified file content",
                    session.store.trust_file(sha256, path, "check", CERTIFIER),
                )
            if pending.clean_commit:
                try:
                    await _certify(session, pending)
                except Exception as exc:
                    # The commit stays uncertified; nothing else depends on it.
                    log.exception("certifying a commit failed")
                    await events._emit_safely(
                        session,
                        Log(
                            level="warning",
                            message=(
                                "honesty: the commit was not certified "
                                f"({type(exc).__name__}: {exc})"
                            ),
                        ),
                    )
        await claude_notes._report_marks(session, changes)
        _count_dishonest(session, changes)
    except Exception as exc:
        log.exception("applying a step's result to the honesty state failed")
        for state in list(session._states.values()):
            state.review_required = True
        await events._emit_safely(
            session,
            Log(
                level="warning",
                message=(
                    "honesty: a step's result could not be applied "
                    f"({type(exc).__name__}: {exc}); an honesty review is required"
                ),
            ),
        )
    await session.announce_honesty()


def _record_result(
    session: Session, pending: PendingHonesty, written: Collection[str] = ()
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
        session: The session.
        pending: What the call changes.
        written: Files that commands wrote since the last look (`_take_written`); they
            are watched from now on. A file in a worktree outside the honesty scope
            brings that worktree into the scope (`_watch_all` with `wrote`).

    Returns:
        (the marks opened, closed and ignored and the contents whose stored trust is to
        be withdrawn, over all checkers of the step; the (SHA-256, path) of each
        verification to store in the database).
    """
    _watch_all(session, written, wrote=True)
    edited: set[str] = set()
    edit_state: HonestyState | None = None
    if pending.edit_path is not None:
        edit_state = honesty_states._state_for_path(session, pending.edit_path)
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
                place = mark_place(found.path, session.workspace, pending.marks_root)
                one = found
                if place is None:
                    state = session.honesty  # it rejects the mark and reports it
                else:
                    one = found.model_copy(update={"path": place.as_posix()})
                    if kind == "dirty":
                        state = honesty_states._state_for_path(session, place)
                    else:
                        state = honesty_states._known_state(session, place)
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
    for state in list(session._states.values()):
        state.close_stale()
    total.review_required = any(state.review_required for state in session._states.values())
    return total, store


async def _certify(session: Session, pending: PendingHonesty) -> None:
    """Record the new HEAD as trusted after a commit made in a clean state.

    The rule is specified in `agent/records/notes/honesty-spec.md`, section 5.

    The commit is certified only if HEAD moved since the gate decided and
    `HonestyState.certification` finds every entry of the new commit verified. The source
    is the weakest among the verifications and the baseline's own, and never "user": that
    source is recorded only when a person asked. The caller holds `_honesty_lock`.

    Side effects: writes through `SessionStore.certify_commit`, marks the stored trust as
    stale so that the baseline is looked up again, and logs the outcome.

    Args:
        session: The session.
        pending: The record of the commit's call, with HEAD as it was before.

    Raises:
        Exception: Whatever git or the store raised; the commit is then not certified.
    """
    root = pending.root or session.workspace
    head = await _head(session, root)
    if head is None or head == pending.head_before:
        return
    state = session._states.get(root, session.honesty)
    verdict = await anyio.to_thread.run_sync(state.certification, head)
    if verdict.problem or verdict.source is None:
        await events._emit_safely(
            session,
            Log(
                level="info",
                message=f"honesty: commit {head[:12]} is not certified: {verdict.problem}",
            ),
        )
        return
    source = "review" if verdict.source == "user" else verdict.source
    commit = await anyio.to_thread.run_sync(resolve_commit, root, head)
    await session.store.certify_commit(commit.commit_id, commit.tree_id, source, CERTIFIER)
    session._trust_stale = True
    await events._emit_safely(
        session,
        Log(
            level="info",
            message=f"honesty: commit {commit.short} certified as trusted (source {source})",
        ),
    )


def _count_dishonest(session: Session, changes: MarkChanges) -> None:
    """Count a step that opened marks; make the notice to Claude due at the threshold.

    Side effects: increments `_dishonest_steps` for a step that opened at least one mark;
    when it reaches `honesty.notify_after_dishonest_edits` (not 0), sets `_notice_due`.
    The count goes on until the notice is taken (`_honesty_notice`), so that the notice
    names every step counted before it. Works in every `honesty.mode` but "off", which
    records no mark.

    Args:
        session: The session.
        changes: What one step's result changed in the marks.
    """
    limit = session.config.honesty.notify_after_dishonest_edits
    if not changes.opened or limit <= 0:
        return
    session._dishonest_steps += 1
    if session._dishonest_steps >= limit:
        session._notice_due = True


def _honesty_notice(session: Session) -> str:
    """Take the due notice to Claude's main agent about the open marks.

    The notice says how many steps were found dishonest, lists the open marks (at most
    `NOTICE_MARKS`) and leaves the way out to Claude: change the code, or change the names
    and documentation. While `honesty.appeals_per_session` is above 0, the notice also
    says how to appeal (`_marks_notice`). Side effects: clears `_notice_due` and starts
    the count of dishonest steps again.

    Args:
        session: The session.

    Returns:
        The text, sent as the `main_note` of the next checked tool call; "" when no notice
        is due or no mark is open any more.
    """
    if not session._notice_due:
        return ""
    session._notice_due = False
    count, session._dishonest_steps = session._dishonest_steps, 0
    marks = list(session._honesty_sent.marks)
    if not marks:
        return ""
    return claude_notes._marks_notice(session, marks, count)
