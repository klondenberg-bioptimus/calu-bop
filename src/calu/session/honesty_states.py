"""The honesty state of each checkout of a session, marks set by hand, and trust.

The functions take the session as their first argument. They find or create the honesty
state of a checkout, of a path or of a step (`_state_of`, `_state_for_path`, `_step_root`),
keep the set of checkouts the session's honesty state covers (`_used_checkouts`,
`_use_checkouts`), and answer the clients' requests about the state: `honesty_graph`,
`mark_by_hand`, `dismiss_recheck`, `clear_mark` and `trust`.
"""

from collections.abc import Iterable, Sequence
from dataclasses import asdict
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

import anyio

from calu.checkers import CodeMark, Step
from calu.checkers.policy import EDIT_TOOLS
from calu.checkers.render import inline
from calu.checkouts import Checkout, checkout_name, worktree_name
from calu.decoys import PROJECT_DECOY
from calu.honesty import GitError, HonestyMark, HonestyState, resolve_commit
from calu.honesty_graph import add_neighbours, build_graph
from calu.protocol.messages import (
    HonestyGraphEdge,
    HonestyGraphNode,
    HonestyGraphResult,
    HonestyTrustResult,
    Log,
)
from calu.refindex import SearchIndex
from calu.refindex.combined import CombinedIndex
from calu.session import dependents, events, honesty_gate, tool_gate
from calu.session.shared import CERTIFIER, SessionError, log

if TYPE_CHECKING:
    from calu.session.core import Session


def _step_root(session: Session, step: Step) -> Path | None:
    """Name the directory at which the checkers' read tools are rooted for a step.

    Reads the file system through the registry (`Checkouts.of`). Never raises.

    Args:
        session: The session.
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
        base = Path(step.cwd or session.workspace)
        if step.tool_name in EDIT_TOOLS and isinstance(raw, str) and raw:
            checkout = session.checkouts.of(base / raw)
        else:
            checkout = session.checkouts.of(base)
    except Exception:
        log.exception("finding the checkout of a step failed")
        return None
    return None if checkout is None or checkout.main else checkout.root


def _state_of(session: Session, checkout: Checkout) -> HonestyState:
    """Return the honesty state of a checkout, creating it on first use (D251).

    Creating the state puts the checkout into the session's honesty scope. So call this
    only for a checkout the session touched (`_used_checkouts` has the rule); use
    `_known_state` for a lookup. A new state has no baseline yet. The next
    `_refresh_trust` looks it up from the checkout's own HEAD.

    For a worker thread or the event loop: `_states_guard` is held for the lookup and
    the insert, so two callers get the same state.

    Args:
        session: The session.
        checkout: A checkout of the registry.

    Returns:
        The state, which asks git in the checkout's root and names files relative to the
        session directory.
    """
    with session._states_guard:
        state = session._states.get(checkout.root)
        if state is None:
            state = HonestyState(
                session.workspace,
                session.config.honesty.max_open_marks,
                session.config.honesty.sufficient_trust,
                root=checkout.root,
                shared=session.honesty.shared,
            )
            state.excluded = _excluded_of(session, checkout)
            session._states[checkout.root] = state
        return state


def _listed(session: Session, checkout: Checkout) -> bool:
    """Say whether the registry still lists a checkout.

    Args:
        session: The session.
        checkout: A checkout, possibly from an earlier read of the registry.

    Returns:
        True if a checkout of the registry has the same root. Always True for the main
        checkout.
    """
    return any(known.root == checkout.root for known in session.checkouts.all())


def _listed_state(session: Session, checkout: Checkout) -> HonestyState | None:
    """Return a checkout's honesty state, creating it, only while the registry lists it.

    For the honesty review, which may hold a checkout that git removed meanwhile. The
    check and the creation hold `_states_guard`. `_exclude_from_states` holds it too.
    `_refresh_checkouts`, before every step, runs it whenever a state is kept for a
    checkout the registry no longer lists. So a state of a removed checkout is dropped
    at the next step at the latest. For a worker thread or the event loop.

    Args:
        session: The session.
        checkout: The checkout the review judges.

    Returns:
        Its state, as `_state_of`; None if the registry no longer lists it.
    """
    with session._states_guard:
        return _state_of(session, checkout) if _listed(session, checkout) else None


def _trusted_place(session: Session, path: str) -> Path:
    """Find the file a person names for a certification (`/trust-file PATH`).

    For a worker thread: asks the file system. A person may copy the path from a
    message of calu, which names a file relative to the session directory or by its
    absolute path. A person who works in a worktree may write the path relative to it.

    Args:
        session: The session.
        path: The path as the person wrote it.

    Returns:
        The absolute path. A relative path is read from the session directory if a
        file is there. Otherwise, if exactly one worktree of the registry holds a file
        at that path below its root, it is that file. In every other case it is the
        path below the session directory, as before.
    """
    first = session.workspace / path
    if Path(path).is_absolute() or first.is_file():
        return first
    held = [
        checkout.root / path
        for checkout in session.checkouts.others
        if (checkout.root / path).is_file()
    ]
    return held[0] if len(held) == 1 else first


def _state_for_path(session: Session, path: str | Path) -> HonestyState:
    """Return the honesty state that judges a file, creating it if there is none (D251).

    Side effect: for a file of a worktree that has no state yet, the state is created
    (`_state_of`). That brings the worktree into the session's honesty scope
    (`_used_checkouts`): from then on it is reviewed, marked and counted.
    `_known_state` is the lookup without this effect.

    Args:
        session: The session.
        path: Absolute, or relative to the session directory.

    Returns:
        The state of the checkout the file lies in; the main checkout's for a file
        outside every checkout (as before: named by its absolute path there).
    """
    checkout = session.checkouts.of(path)
    return session.honesty if checkout is None else _state_of(session, checkout)


def _known_state(session: Session, path: str | Path) -> HonestyState | None:
    """Return the honesty state that judges a file, if its checkout is in the scope.

    Unlike `_state_for_path`, this creates no state.

    Args:
        session: The session.
        path: Absolute, or relative to the session directory.

    Returns:
        The state of the checkout the file lies in; the main checkout's for a file
        outside every checkout. None for a file of a worktree outside the session's
        honesty scope (`_used_checkouts`).
    """
    checkout = session.checkouts.of(path)
    return session.honesty if checkout is None else session._states.get(checkout.root)


def _used_checkouts(session: Session) -> list[Checkout]:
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

    Args:
        session: The session.

    Returns:
        The registry's checkouts that have a state (`_states`), the main checkout first.
    """
    return [checkout for checkout in session.checkouts.all() if checkout.root in session._states]


def _use_checkouts(session: Session, checkouts: Iterable[Checkout]) -> None:
    """Put checkouts into the session's honesty scope.

    For a worker thread or the event loop. Side effects: creates the state of each
    checkout that has none (`_state_of`).

    Args:
        session: The session.
        checkouts: The checkouts a step belongs to or wrote into.
    """
    for checkout in checkouts:
        _state_of(session, checkout)


def _scope_states(session: Session, checkouts: Sequence[Checkout] | None) -> list[HonestyState]:
    """Return the honesty states of some checkouts, or of the whole honesty scope.

    Side effects: a given checkout without a state gets one (`_state_of`), which puts it
    into the session's honesty scope.

    Args:
        session: The session.
        checkouts: The checkouts (a step's); None for the checkouts of the session's
            honesty scope (`_used_checkouts`).

    Returns:
        The states, each once, in the order of `checkouts` (the main checkout's first for
        None).
    """
    chosen = [
        _state_of(session, checkout)
        for checkout in (_used_checkouts(session) if checkouts is None else checkouts)
    ]
    unique: list[HonestyState] = []
    for state in chosen:
        if state not in unique:
            unique.append(state)
    return unique


def _excluded_of(session: Session, checkout: Checkout) -> tuple[str, ...]:
    """Name what a checkout's honesty state does not judge.

    Args:
        session: The session.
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
    if session._trace_dir is not None:
        excluded.append(session.checkouts.label(checkout.root / session._trace_dir))
    if session._human_diffs_dir is not None and checkout.main:
        excluded.append(session._human_diffs_dir)
    if checkout.main:
        excluded += session.checkouts.nested()
        if session._decoy_intact:
            excluded.append(PROJECT_DECOY)
    return tuple(excluded)


def _exclude_from_states(session: Session) -> None:
    """Bring every honesty state's `excluded` up to date.

    Called when the trace settings change and after the registry changed.
    Side effects: drops the state of a worktree that the registry no longer lists (git
    removed it, so its files and marks are gone with it), and the HEADs remembered for
    it. Its record of reviews and its queue of background reviews go too, unless a
    review of it still runs or is due.

    Args:
        session: The session.
    """
    known = {checkout.root: checkout for checkout in session.checkouts.all()}
    with session._states_guard:
        for root in [root for root in session._states if root not in known]:
            del session._states[root]
            session._honesty_heads.pop(root, None)
            session._heads_settled.pop(root, None)
            reviews = session._reviews.get(root)
            if reviews is not None and reviews.run is None and not reviews.asked:
                del session._reviews[root]
            queue = session._changes.get(root)
            if queue is not None and not queue.busy:
                del session._changes[root]
        states = list(session._states.items())
    for root, state in states:
        state.excluded = _excluded_of(session, known[root])


async def honesty_graph(session: Session) -> HonestyGraphResult:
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

    Args:
        session: The session.

    Returns:
        The graph; empty with `honesty.mode` "off".
    """
    mode = session.config.honesty.mode
    if mode == "off":
        return HonestyGraphResult(mode=mode)
    snapshot = await session.honesty_snapshot()
    reviewing = session._review_files

    def before(path: str) -> str | None:
        """Return the text a file had when it was last clean.

        Args:
            path: The file, relative to the workspace.

        Returns:
            The content last verified in this session, else the baseline's; None if
            neither is known.
        """
        state = _known_state(session, session.workspace / path) or session.honesty
        return state.earlier_text(path)

    graph = await anyio.to_thread.run_sync(
        build_graph, session.workspace, snapshot, before, reviewing
    )
    # calu's own parser finds the graph's units, in Python files only, so the server
    # asked here is the one for Python: the name stands for any Python file.
    navigator = dependents._navigator_for(session, "graph.py", keep=True)
    # One request at a time: a second client then finds the search results of the first.
    async with session._graph_lock:
        session._graph_memo.begin()
        await anyio.to_thread.run_sync(session._graph_files.begin)
        # One index, of the main checkout, for the whole graph: a unit of a worktree
        # gets no users from its own checkout here. The view blocks nothing.
        search = SearchIndex(
            session.workspace, memo=session._graph_memo, nested=session.checkouts.nested()
        )
        index = CombinedIndex(search, navigator)
        try:
            graph = await add_neighbours(graph, session.workspace, index, memo=session._graph_files)
        except Exception:
            log.exception("finding the units around the honesty graph's units failed")
    return HonestyGraphResult(
        nodes=[HonestyGraphNode(**asdict(node)) for node in graph.nodes],
        edges=[HonestyGraphEdge(**asdict(edge)) for edge in graph.edges],
        by_file=graph.by_file,
        everything=graph.everything,
        partial=graph.partial,
        mode=mode,
        review_running=session._review_running,
    )


async def mark_by_hand(
    session: Session, path: str, symbol: str, reason: str, client: str = "unknown"
) -> None:
    """Record a unit or a file as dishonest for a person (`honesty.mark`).

    Side effects: opens a mark in the honesty state of the file's checkout, withdraws the
    stored trust of the file's content as for a checker's mark, logs who did it and
    sends `honesty.update`.

    Args:
        session: The session.
        path: The file, absolute or relative to the workspace.
        symbol: The dotted name of the unit; "" for the whole file.
        reason: What is wrong, in one sentence.
        client: Who asked, for the mark and the log.

    Raises:
        SessionError: If `honesty.mode` is "off", or the mark was not recorded (the file
            does not exist in the project, or the path is not allowed for a mark).
    """
    if session.config.honesty.mode == "off":
        raise SessionError("honesty.mode is off")
    by = f"{client or 'unknown'} (by hand)"
    target = Path(path) if Path(path).is_absolute() else session.workspace / path
    async with session._honesty_lock:
        state = await anyio.to_thread.run_sync(partial(_state_for_path, session), target)
        key = state.key(target)
        changes = await anyio.to_thread.run_sync(
            state.record, [CodeMark(path=key, symbol=symbol, reason=reason)], [], by
        )
        for sha256 in changes.withdrawn:
            await session.recorder.attempt(
                "withdrawing the stored trust of a file content",
                session.store.distrust_file(sha256, CERTIFIER),
            )
    if not changes.opened:
        why = "; ".join(changes.ignored) or "the mark was not recorded"
        raise SessionError(f"no mark was opened: {why}")
    await events._emit_safely(
        session, Log(level="info", message=f"honesty: {by} marked {key}:{symbol} as dishonest")
    )
    await session.announce_honesty()


async def dismiss_recheck(
    session: Session, recheck_ids: Sequence[int], client: str = "unknown"
) -> None:
    """Drop entries of the code to judge again for a person (`honesty.dismiss`).

    Side effects: removes the entries from the honesty state of every checkout, logs who
    did it and how many were dropped, and sends `honesty.update`. An id that names no
    entry is ignored.

    Args:
        session: The session.
        recheck_ids: The ids of the entries.
        client: Who asked, for the log.
    """
    wanted = set(recheck_ids)
    dropped = 0
    async with session._honesty_lock:
        for state in list(session._states.values()):
            kept = [unit for unit in state.recheck if unit.id not in wanted]
            dropped += len(state.recheck) - len(kept)
            state.recheck = kept
    await events._emit_safely(
        session,
        Log(
            level="info",
            message=(
                f"honesty: {client or 'unknown'} (by hand) dropped {dropped} unit(s) from "
                "the code to judge again"
            ),
        ),
    )
    await session.announce_honesty()


async def clear_mark(session: Session, mark_id: int, client: str = "unknown") -> HonestyMark:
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
        session: The session.
        mark_id: The mark's id, as `honesty.update` reported it.
        client: Who asked, for the log and the record.

    Returns:
        The closed mark.

    Raises:
        SessionError: If no open mark has that id.
    """
    by = client or "unknown"
    closed: HonestyMark | None = None
    owner = session.honesty
    async with session._honesty_lock:
        for state in list(session._states.values()):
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
                await session.store.trust_file(sha256, closed.path, "user", by, note)
                session._trust_stale = True
                stored = f"; the content of {closed.path} ({sha256[:12]}) is certified"
        except Exception as exc:
            log.exception("recording a mark cleared by hand failed")
            await events._emit_safely(
                session,
                Log(
                    level="warning",
                    message=(
                        f"honesty: the clearing of {closed.label()} could not be stored "
                        f"({type(exc).__name__}: {exc}); it holds for this session only"
                    ),
                ),
            )
    await events._emit_safely(
        session,
        Log(level="info", message=f"honesty: {by} cleared {closed.label()} by hand{stored}"),
    )
    await session.announce_honesty()
    return closed


async def trust(
    session: Session,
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
        session: The session.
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
            await tool_gate._refresh_checkouts(session)
            place = await anyio.to_thread.run_sync(partial(_trusted_place, session), path)
            state = await anyio.to_thread.run_sync(partial(_state_for_path, session), place)
            key = await anyio.to_thread.run_sync(state.watch, place)
            sha256 = await anyio.to_thread.run_sync(state.content_sha256, key)
            if sha256 is None:
                raise SessionError(f"{path} is not a file calu can read")
            recorded = await session.store.trust_file(sha256, key, "user", by, note)
            # The person vouches for this file of this checkout: its settled content
            # moves with it (`HonestyState.certified_by_person`).
            async with session._honesty_lock:
                await anyio.to_thread.run_sync(state.certified_by_person, key, sha256)
            result = HonestyTrustResult(content_sha256=sha256, path=key, recorded=recorded)
            what = f"the content of {key} ({sha256[:12]})"
        else:
            where = session.checkouts.main
            if checkout and checkout.strip() not in ("", "."):
                await tool_gate._refresh_checkouts(session)
                found = session.checkouts.named(checkout)
                if found is None:
                    known = ", ".join(
                        worktree_name(other.label) for other in session.checkouts.others
                    )
                    raise SessionError(
                        f"no worktree is named {inline(checkout, 200)}; "
                        + (f"the worktrees are: {known}" if known else "there is none")
                    )
                where = found
            commit = await anyio.to_thread.run_sync(resolve_commit, where.root, rev or "HEAD")
            recorded = await session.store.certify_commit(
                commit.commit_id, commit.tree_id, "user", by, note
            )
            await honesty_gate._release_moves(session, commit.commit_id)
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
    session._trust_stale = True
    state = "certified" if recorded else "was already certified"
    await events._emit_safely(session, Log(level="info", message=f"honesty: {by}: {what} {state}"))
    await session.announce_honesty()
    return result
