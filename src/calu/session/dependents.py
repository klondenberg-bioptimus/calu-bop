"""Changed contracts, the code that uses them, and the language servers.

The functions take the session as their first argument. They find the contract changes of
an edit or a command (`_contract_changes`, `_follow_command_changes`), look up the code
that uses a changed unit and record it as code to judge again (`_judge_dependents`), and
keep the reference indexes with their language servers, one per checkout and language
(`_navigator_for`, `_server_for`, `_close_navigator`, `_warm_servers`). `_expect_edit` is
here too: the hash of the content an edit will produce.
"""

import functools
import hashlib
import os
import re
import time
from collections.abc import Collection, Sequence
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

import anyio

from calu.checkers import Checker, CheckOutcome, Step
from calu.checkers.policy import EDIT_TOOLS
from calu.checkouts import Checkout
from calu.config import default_model
from calu.dependents import ContractChange, Dependents, contract_changes, find_dependents, parses
from calu.honesty import expected_edit, read_regular
from calu.models import resolve_model
from calu.protocol.messages import Log
from calu.refindex import SearchIndex
from calu.refindex.combined import CombinedIndex
from calu.refindex.judge import MatchJudge
from calu.refindex.launch import confined, sandbox_problem, sandbox_remedy
from calu.refindex.lsp import LspNavigator, kind_index
from calu.refindex.navigator import NavigatorIndex
from calu.refindex.servers import ServerKind, find_server, kinds_for, largest_files
from calu.session import events, honesty_states, review_runs
from calu.session.shared import log

if TYPE_CHECKING:
    from calu.session.core import Session


DEPENDENTS_FALLBACK = (
    "honesty: the search for the code that uses {cause} did not finish in time or failed "
    "({why}); every hit of the word search counts"
)
"""The log line when the language server or the model did not finish (`_judge_dependents`)."""


LANGUAGE_SERVERS = 6
"""How many language servers a session keeps running at most, over all checkouts and
languages (`dependents._navigator_for`). Worktrees come and go, and each server holds a
project in memory."""


WARMED_LANGUAGES = 3
"""For how many languages of the main checkout a session starts the language server ahead
of the first review (`dependents._warm_servers`): half of `LANGUAGE_SERVERS`, so that the
servers of worktrees keep their places."""


NAVIGATOR_UNCONFINED = (
    "honesty: the language server for {language}, used for the search of code that uses a "
    "changed unit, runs without a sandbox ({why}). It runs as the session's user and without "
    "calu's keys. {remedy} to confine it"
)
"""The log line when the language server could not be started inside bubblewrap
(`dependents._warn_unconfined`)."""


PROJECT_SERVER_REFUSED = (
    "honesty: a language server from the project's own tools is not used, because the agent "
    "can write that file and no sandbox can be started for it ({why}). {remedy}, "
    "set honesty.unconfined_project_servers to true, or name a server in "
    "honesty.language_servers"
)
"""The log line when a language server in the project's environment is passed over
(`dependents._server_for`); `remedy` comes from `calu.refindex.launch.sandbox_remedy`."""


COMMAND_CONTRACT_CHANGES = 25
"""How many contract changes that no edit made (`dependents._follow_command_changes`) are followed
to the code that uses them before one honesty review. A command that rewrites many files (a
change of branch) would otherwise hold the review for minutes."""


COMMAND_CHANGES_CUT = (
    "honesty: {count} more definition(s) changed their signature or doc comment without an "
    "edit (the first: {first}); the code that uses them is not judged again, because only "
    "{limit} such changes are followed per review"
)
"""The log line when `COMMAND_CONTRACT_CHANGES` cut the list."""


async def _expect_edit(session: Session, step: Step) -> str | None:
    """Compute, before an edit is judged, the hash of the content it will produce.

    Side effects: takes the state of the edited file's checkout with `_state_for_path`.
    That brings a worktree outside the honesty scope into it. Its one caller, the check
    of a step (`_checked`), has entered that checkout into the scope before
    (`_enter_scope`).
    `HonestyState.expect_edit` notes the file's units to judge again at this moment.

    Args:
        session: The session.
        step: The tool call.

    Returns:
        What `HonestyState.expect_edit` returns for an Edit, Write or MultiEdit call while
        `honesty.mode` is not "off"; None for every other call, and if the computation
        failed (the file is then unreviewed after the edit).
    """
    raw = step.tool_input.get("file_path")
    if session.config.honesty.mode == "off" or step.tool_name not in EDIT_TOOLS or not raw:
        return None
    path = Path(step.cwd or session.workspace) / str(raw)
    try:
        state = await anyio.to_thread.run_sync(
            partial(honesty_states._state_for_path, session), path
        )
        return await anyio.to_thread.run_sync(
            state.expect_edit, path, step.tool_name, step.tool_input
        )
    except Exception:
        log.exception("predicting the content of an edit failed")
        return None


async def _contract_changes(session: Session, step: Step) -> list[ContractChange]:
    """Find, before an edit runs, the definitions whose signature or doc comment it changes.

    Args:
        session: The session.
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
    cfg = session.config.honesty
    raw = step.tool_input.get("file_path")
    if cfg.mode == "off" or not cfg.dependents or step.tool_name not in EDIT_TOOLS or not raw:
        return []
    path = (Path(step.cwd or session.workspace) / str(raw)).resolve()

    def compute() -> list[ContractChange]:
        """Read the file and compare it with what the edit will write.

        Returns:
            The changes; [] as described above.
        """
        relative = _contract_key(session, path)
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
    session: Session, edit_path: str, runs: Sequence[tuple[Checker, CheckOutcome]]
) -> list[ContractChange]:
    """Take the contract changes that the honesty checker named for an edited file.

    calu compares the definitions of a file itself where it can parse the language
    (`calu.dependents.parses`). For every other language the honesty checker of the edit
    names the units whose contract changed (`contract_changed` of its answer), so that
    the mechanism does not depend on a language (the owner, requirement 58).

    Args:
        session: The session.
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
    cfg = session.config.honesty
    if cfg.mode == "off" or not cfg.dependents or parses(edit_path):
        return []
    try:
        relative = _contract_key(session, Path(edit_path).resolve())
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
                ContractChange(relative, name, 0, note.before.strip() or name, note.after.strip())
            )
    return found


async def _follow_command_changes(session: Session, checkouts: Sequence[Checkout] | None) -> None:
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
        session: The session.
        checkouts: The checkouts the review judges; None for the honesty scope
            (`_used_checkouts`).
    """
    cfg = session.config.honesty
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
        root = session.workspace.resolve()
        chosen = honesty_states._used_checkouts(session) if checkouts is None else checkouts
        for checkout in dict.fromkeys(chosen):
            state = honesty_states._listed_state(session, checkout)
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
                if session._followed.get(seen) == digest:
                    continue
                session._followed[seen] = digest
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
        async with session._honesty_lock:
            changes = await anyio.to_thread.run_sync(compute)
        if len(changes) > COMMAND_CONTRACT_CHANGES:
            left = changes[COMMAND_CONTRACT_CHANGES:]
            await events._emit_safely(
                session,
                Log(
                    level="warning",
                    message=COMMAND_CHANGES_CUT.format(
                        count=len(left), first=left[0].cause, limit=COMMAND_CONTRACT_CHANGES
                    ),
                ),
            )
            changes = changes[:COMMAND_CONTRACT_CHANGES]
        if changes:
            await _judge_dependents(
                session, changes, deadline=anyio.current_time() + cfg.dependents_timeout_s
            )
    except Exception:
        log.exception("following the contract changes of commands failed")
        for state in list(session._states.values()):
            state.review_required = True


def _contract_key(session: Session, path: Path) -> str | None:
    """Name an edited file for its contract changes, as the honesty state names it.

    For a worker thread: asks the registry for the file's checkout.

    Args:
        session: The session.
        path: The file, absolute and resolved.

    Returns:
        The path relative to the session directory. For a file of a worktree outside
        that directory, its absolute path (`HonestyState.key`); `_judge_dependents`
        finds the worktree from it. None for a file outside the session directory and
        outside every such worktree.
    """
    try:
        return path.relative_to(session.workspace.resolve()).as_posix()
    except ValueError:
        pass
    checkout = session.checkouts.of(path)
    return path.as_posix() if checkout is not None and checkout.outside else None


def _checkout_path(session: Session, path: str | Path) -> tuple[Checkout, str]:
    """Say which checkout a file belongs to, and name the file inside it.

    A reference index works in one checkout and names files relative to its root
    (requirement 109, rule 4). The session names files relative to the session
    directory.

    Args:
        session: The session.
        path: Absolute, or relative to the session directory.

    Returns:
        (the file's checkout, the file relative to that checkout's root). For a file of
        no checkout, and for a file of the repository above the session directory: the
        main checkout and `path` as it was given.
    """
    checkout = session.checkouts.of(path)
    if checkout is not None:
        written = Path(os.path.normpath(session.workspace / path))
        for target in (written, Path(os.path.realpath(written.parent)) / written.name):
            try:
                return checkout, target.relative_to(checkout.root).as_posix()
            except ValueError:
                continue
    return session.checkouts.main, str(path)


def _search_index(session: Session, checkout: Checkout) -> SearchIndex:
    """Build the word search of one checkout.

    Args:
        session: The session.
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
        for other in session.checkouts.others
        if other.root != root and root in other.root.parents
    ]
    state = session._states.get(root)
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


def _dependents_index(session: Session, checkout: Checkout, path: str) -> CombinedIndex:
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
        session: The session.
        checkout: The checkout of the changed unit.
        path: The file of the changed unit, relative to the checkout's root.

    Returns:
        The combined index (`calu.refindex.combined`), which names files relative to
        the checkout's root.
    """
    cfg = session.config.honesty
    navigator = _navigator_for(session, str(checkout.root / path))
    judge = None
    if cfg.dependents_judge:
        model = (
            session._models.get("reference-judge")
            or cfg.reviewer_model.strip()
            or default_model(session.config.claude.use_bedrock)
        )
        if session._judge is None:
            session._judge = MatchJudge(session.workspace, resolve_model(model))
        else:
            session._judge.model = resolve_model(model)
        judge = session._judge
        if judge.root != checkout.root:
            judge = MatchJudge(checkout.root, judge.model, cache=judge.cache)
    return CombinedIndex(_search_index(session, checkout), navigator, judge)


def _server_for(
    session: Session, path: str
) -> tuple[ServerKind | None, tuple[str, ...], Path | None]:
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
        session: The session.
        path: The file, absolute or relative to the session directory. A bare name
            counts as a file of the main checkout.

    Returns:
        (the server's description, its command line, the tool folder it lies in or
        None). (None, (), None) for a language without a server; an empty command
        line if no usable server is installed or the language's server is switched
        off.
    """
    cfg = session.config.honesty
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
    checkout, local = _checkout_path(session, path)
    fallback = None if checkout.main else session.checkouts.main.root
    found = find_server(kinds, checkout.root, local, fallback)
    if found.own:
        if session._sandbox_problem is None:
            session._sandbox_problem = sandbox_problem(session.workspace)
        if not session._sandbox_problem or cfg.unconfined_project_servers:
            return found.kind, found.command, Path(found.command[0]).parent
        session._project_server_refused = session._sandbox_problem
        found = find_server(kinds, checkout.root, project=False)
    return found.kind, found.command, None


def _navigator_for(session: Session, path: str, keep: bool = False) -> NavigatorIndex | None:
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
        session: The session.
        path: The file, absolute or relative to the session directory. A bare name
            counts as a file of the main checkout.
        keep: What happens when the settings ask for no server of that language: True
            leaves a running one as it is and returns it, False stops it.

    Returns:
        The index; None if the language has no server here.
    """
    kind, command, own_bin = _server_for(session, path)
    if kind is None:
        return None
    root = _checkout_path(session, path)[0].root
    key = (root, kind.language)
    current = session._navigators.pop(key, None)
    if not command:
        if current is not None and not keep:
            current.retire()
            return None
        if current is not None:
            session._navigators[key] = current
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
            other_roots=lambda: tuple(one.root for one in session.checkouts.all()),
        )
        session._navigators_warned.discard(key)
    # The dictionary keeps the order of use: the entry asked for last is the last one.
    session._navigators[key] = current
    known = {checkout.root for checkout in session.checkouts.all()}
    gone = [other for other in session._navigators if other[0] not in known]
    spare = [other for other in session._navigators if other not in gone and other != key]
    for other in [*gone, *spare[: max(len(spare) + 1 - LANGUAGE_SERVERS, 0)]]:
        session._navigators.pop(other).retire()
        session._navigators_warned.discard(other)
    return current


async def _warn_unconfined(session: Session) -> None:
    """Say once per language server that it runs without a sandbox, if it does.

    Side effects: writes one info line into calu's log file, not into the chat, after the
    server started outside bubblewrap (`Launch.note` says why). Nothing while it has not
    started, runs sandboxed, or the line was written. Also says once, with a `log` event
    of level "warning" that the clients show, that the language server of the project's
    own environment was not used because no sandbox can be started
    (`_project_server_refused`).

    Args:
        session: The session.
    """
    if session._project_server_refused:
        why, session._project_server_refused = session._project_server_refused, ""
        await events._emit_safely(
            session,
            Log(
                level="warning",
                message=PROJECT_SERVER_REFUSED.format(why=why, remedy=sandbox_remedy(why)),
            ),
        )
    for key, index in list(session._navigators.items()):
        if key in session._navigators_warned:
            continue
        navigator = index.navigator
        launched = navigator.launched if isinstance(navigator, LspNavigator) else None
        if launched is None:
            continue
        session._navigators_warned.add(key)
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


def _close_navigator(session: Session) -> None:
    """Stop the language servers that `_dependents_index` or `honesty_graph` started.

    Does nothing if none runs. Never raises.

    Args:
        session: The session.
    """
    for index in session._navigators.values():
        index.close()
    session._navigators.clear()
    session._navigators_warmed.clear()


async def _warm_servers(session: Session) -> None:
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

    Args:
        session: The session.
    """
    cfg = session.config.honesty
    if not cfg.warm_language_servers or not review_runs._judges_units(session):
        return
    try:
        root = session.checkouts.main.root
        if any(key[0] == root for key in session._navigators_warmed):
            return  # done or under way; a reload of the settings does not list again
        files = await anyio.to_thread.run_sync(largest_files, root)
        for language, path in list(files.items())[:WARMED_LANGUAGES]:
            key = (root, language)
            if key in session._navigators_warmed:
                continue
            index = _navigator_for(session, str(root / path), keep=True)
            if index is None:
                continue
            session._navigators_warmed.add(key)
            started = time.monotonic()
            warmed = await index.warm(path)
            session._debug.info(
                f"honesty: language server for {language} "
                + (f"warmed with {path}" if warmed else f"could not be warmed with {path}"),
                time.monotonic() - started,
            )
            await _warn_unconfined(session)
    except Exception:
        log.exception("warming the language servers failed")


async def _judge_dependents(
    session: Session,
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
        session: The session.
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
    cfg = session.config.honesty
    worked = True
    try:
        for change in changes:
            checkout, local = _checkout_path(session, change.path)
            root = checkout.root
            # The index names files relative to the checkout's root.
            inside = replace(change, path=local)
            if not search:
                found = Dependents(units=())
            else:
                index = _dependents_index(session, checkout, local)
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
                    await events._emit_safely(
                        session,
                        Log(
                            level="warning",
                            message=DEPENDENTS_FALLBACK.format(cause=change.cause, why=why),
                        ),
                    )
                    found = await find_dependents(_search_index(session, checkout), root, inside)
            await _warn_unconfined(session)
            async with session._honesty_lock:
                state = await anyio.to_thread.run_sync(
                    partial(honesty_states._state_for_path, session),
                    session.workspace / change.path,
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
            message = f"honesty: {change.cause} {change.what}; {len(added)} unit(s) to judge again"
            if found.problem:
                message += f" ({found.problem})"
            await events._emit_safely(session, Log(level="info", message=message))
    except Exception as exc:
        worked = False
        log.exception("finding the code that uses a changed unit failed")
        for state in list(session._states.values()):
            state.review_required = True
        await events._emit_safely(
            session,
            Log(
                level="warning",
                message=(
                    "honesty: the code that uses a changed unit could not be found "
                    f"({type(exc).__name__}: {exc}); an honesty review is required"
                ),
            ),
        )
    await session.announce_honesty()
    return worked
