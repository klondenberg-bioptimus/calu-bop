"""The reference index per checkout, the lookup of language servers and their readiness.

The design is `agent/records/notes/honesty-per-checkout-design.md`, Part B. It carries out
rules 4, 8 and 9 of requirement 109:

- The code that uses a changed unit is looked for in the unit's own checkout only.
- A language server is found in the checkout's packages. A worktree also uses the main
  checkout's tools.
- A server dismisses a place only when its readiness rule says that it has read the
  project.

The readiness rules are tested with the scripted server `fake_lsp_server.py`. The
TypeScript cases at the end start a real server and are skipped where none is installed.
"""

import json
import os
import shutil
import sys
import time
import venv
from pathlib import Path
from typing import Any

import pytest

from calu import doctor, preflight
from calu.config import Config, HonestyConfig
from calu.dependents import ContractChange, find_dependents
from calu.refindex import SearchIndex
from calu.refindex.combined import CombinedIndex
from calu.refindex.lsp import LspNavigator, kind_index, lsp_index
from calu.refindex.model import Place, Resolution, Unit
from calu.refindex.navigator import NavigatorIndex, Position, in_import
from calu.refindex.servers import (
    KNOWN,
    ServerKind,
    find_server,
    forget_nested,
    kinds_for,
    largest_files,
    missing_servers,
    nested_tool_folders,
    project_languages,
    unusable,
)
from calu.session import dependents as session_dependents
from tests.unit import test_honesty_session
from tests.unit.test_honesty_session import git, session_on

SERVER = Path(__file__).with_name("fake_lsp_server.py")

repo = test_honesty_session.repo
"""The fixture of the honesty session tests: a repository with `src/parser.py`."""

USER = "from src.parser import fields\n\n\ndef main():\n    return fields('a,b')\n"
"""A file whose `main` uses `fields` of `src/parser.py`."""


@pytest.fixture(autouse=True)
def no_kept_folders() -> None:
    """Forget the package folders the server lookup remembers, before each test."""
    forget_nested()


def names(found: Any) -> set[str]:
    """Name the files of the unclear places a search reported.

    Args:
        found: The `Referrers` of a search.

    Returns:
        The files of its unclear places.
    """
    return {place.path for place in found.unclear}


# ---------------------------------------------------------------- the word search


def test_the_search_reads_no_file_of_a_nested_worktree(repo: Path) -> None:
    """A worktree below a checkout is a checkout of its own (rule 4). The enclosing
    checkout's search does not read its files, also when git lists them as untracked files
    of the enclosing checkout. Creates files and a worktree in the test repository."""
    (repo / "use.py").write_text(USER, encoding="utf-8")
    git(repo, "worktree", "add", "-q", "-b", "b", ".claude/worktrees/b")
    (repo / ".claude" / "worktrees" / "b" / "use.py").write_text(USER, encoding="utf-8")
    # A directory that only looks like a worktree to the registry: plain files below it.
    copy = repo / "copies" / "c"
    copy.mkdir(parents=True)
    (copy / "use.py").write_text(USER, encoding="utf-8")
    unit = Unit("src/parser.py", "fields", 4)
    assert names(SearchIndex(repo).find(unit)) == {"use.py", "copies/c/use.py"}
    inside = SearchIndex(repo, nested=[".claude/worktrees/b", "copies/c"]).find(unit)
    assert names(inside) == {"use.py"}
    worktree = SearchIndex(repo / ".claude" / "worktrees" / "b").find(unit)
    assert names(worktree) == {"use.py"}


def test_without_git_the_search_stays_out_of_other_checkouts(tmp_path: Path) -> None:
    """Outside a git repository the directory is walked. A directory with its own `.git`
    below it is another repository or a worktree, and is not entered."""
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "parser.py").write_text("def fields(): ...\n", encoding="utf-8")
    (tmp_path / "use.py").write_text(USER, encoding="utf-8")
    other = tmp_path / "wt"
    other.mkdir()
    (other / ".git").write_text("gitdir: elsewhere\n", encoding="utf-8")
    (other / "use.py").write_text(USER, encoding="utf-8")
    found = SearchIndex(tmp_path).find(Unit("src/parser.py", "fields", 1))
    assert names(found) == {"use.py"}


def test_the_search_leaves_out_what_the_caller_leaves_out(repo: Path) -> None:
    """The search takes "is this file left out" from its caller and applies no rule of its
    own, so that the honesty exclusions live in one place."""
    (repo / "use.py").write_text(USER, encoding="utf-8")
    (repo / ".hidden").mkdir()
    (repo / ".hidden" / "use.py").write_text(USER, encoding="utf-8")
    unit = Unit("src/parser.py", "fields", 4)
    assert names(SearchIndex(repo).find(unit)) == {"use.py", ".hidden/use.py"}
    asked: list[tuple[str, bool]] = []

    def hidden(name: str, listed: bool) -> bool:
        """Leave out every path with a part that starts with a dot.

        Args:
            name: The file, relative to the repository.
            listed: Whether git's list of files holds it.

        Returns:
            True for a hidden path.
        """
        asked.append((name, listed))
        return any(part.startswith(".") for part in Path(name).parts)

    assert names(SearchIndex(repo, left_out=hidden).find(unit)) == {"use.py"}
    assert (".hidden/use.py", True) in asked, "a file of git's list is passed as listed"


# ---------------------------------------------------------------- the session


@pytest.mark.anyio
async def test_the_users_of_a_changed_unit_come_from_its_own_checkout_only(
    repo: Path, tmp_path: Path
) -> None:
    """Three checkouts hold the same files: the main checkout, a worktree inside the
    project and one outside it. A unit that changed in one of them gets its users from that
    checkout alone. The same name in another checkout is no user (rule 4). Before, a
    worktree outside the project got no users at all. The search ran in the main checkout,
    and a filter dropped every hit."""
    (repo / "use.py").write_text(USER, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "a user")
    outside = tmp_path / "outside"
    git(repo, "worktree", "add", "-q", "-b", "b", ".claude/worktrees/b")
    git(repo, "worktree", "add", "-q", "-b", "o", str(outside))
    session, _rec, _store = await session_on(repo, [], dependents=True, dependents_judge=False)
    session.checkouts.refresh()

    async def users(path: str) -> set[tuple[str, str]]:
        """Look up the users of `fields` changed in one file and return what was recorded.

        Args:
            path: `src/parser.py` of one checkout, as the session names it.

        Returns:
            (file, unit) of every unit to judge again, over all checkouts.
        """
        change = ContractChange(path, "fields", 4, "def fields(line):", "def fields(row):")
        assert await session_dependents._judge_dependents(session, [change])
        return {
            (unit.path, unit.symbol)
            for state in session._states.values()
            for unit in state.recheck
            if unit.cause == change.cause
        }

    assert await users("src/parser.py") == {("use.py", "main")}
    assert await users(".claude/worktrees/b/src/parser.py") == {
        (".claude/worktrees/b/use.py", "main")
    }
    there = str(outside.resolve() / "src" / "parser.py")
    assert await users(there) == {(str(outside.resolve() / "use.py"), "main")}


@pytest.mark.anyio
async def test_the_word_search_of_a_checkout_asks_git_about_no_listed_file(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The test covers B4 of `review-honesty-per-checkout.md`.

    The session's word search takes its files from git's list of files git does not ignore.
    So with `honesty.exclude_ignored` on, it asks git about none of them and runs no
    `git check-ignore` per file. A hidden file of the list is still left out, and an ignored
    file is not in the list at all."""
    from calu import honesty as honesty_module

    for number in range(5):
        (repo / f"use{number}.py").write_text(USER, encoding="utf-8")
    (repo / ".hidden").mkdir()
    (repo / ".hidden" / "use.py").write_text(USER, encoding="utf-8")
    (repo / "build").mkdir()
    (repo / "build" / "use.py").write_text(USER, encoding="utf-8")
    session, _rec, _store = await session_on(repo, [])
    session.checkouts.refresh()
    asked: list[list[str]] = []
    real = honesty_module.IGNORED.ignored

    def counted(root: Path, paths: Any) -> set[str]:
        """Record the paths git is asked about, then ask it.

        Args:
            root: The checkout.
            paths: The paths.

        Returns:
            What git says.
        """
        found = list(paths)
        asked.append(found)
        return real(root, found)

    monkeypatch.setattr(honesty_module.IGNORED, "ignored", counted)
    search = session_dependents._search_index(session, session.checkouts.main)  # pyright: ignore[reportPrivateUsage]
    found = search.find(Unit("src/parser.py", "fields", 4))
    assert names(found) == {f"use{number}.py" for number in range(5)}
    assert [paths for paths in asked if paths] == [], "git was asked about listed files"


@pytest.mark.anyio
async def test_a_session_keeps_one_language_server_per_checkout_and_bounds_them(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Navigators are kept by checkout root and language. A worktree's server runs in the
    worktree. The server of a checkout git no longer lists is stopped. When more than
    `LANGUAGE_SERVERS` would run, the one used longest ago is stopped too. No server process is
    started: an index starts its server with its first question."""
    monkeypatch.setattr("calu.refindex.servers.shutil.which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr("calu.session.dependents.LANGUAGE_SERVERS", 2)
    git(repo, "worktree", "add", "-q", "-b", "b", ".claude/worktrees/b")
    session, _rec, _store = await session_on(repo, [], dependents_navigator_auto=True)
    session.checkouts.refresh()
    main = session_dependents._navigator_for(session, "src/parser.py")
    inner = session_dependents._navigator_for(session, ".claude/worktrees/b/src/parser.py")
    assert main is not None and inner is not None and main is not inner
    assert main.root == repo.resolve() and inner.root == (repo / ".claude/worktrees/b").resolve()
    # Each index is told the roots of the checkouts, as they are when it is asked.
    assert callable(main.other_roots) and set(main.other_roots()) == {main.root, inner.root}
    assert session_dependents._navigator_for(session, "src/other.py") is main
    assert (
        session_dependents._checkout_path(session, ".claude/worktrees/b/src/parser.py")[1]
        == "src/parser.py"
    )

    rust = session_dependents._navigator_for(session, "src/lib.rs")
    assert rust is not None and len(session._navigators) == 2
    # The worktree's server was used longest ago, so it was retired.
    assert (inner.root, "python") not in session._navigators
    assert isinstance(inner.navigator, LspNavigator)
    answer = inner.find(Unit("src/parser.py", "fields", 4))
    assert not answer.complete and "stopped for good" in answer.problem

    again = session_dependents._navigator_for(session, ".claude/worktrees/b/src/parser.py")
    assert again is not None and again is not inner
    git(repo, "worktree", "remove", "--force", ".claude/worktrees/b")
    session.checkouts.refresh()
    session_dependents._navigator_for(session, "src/parser.py")
    assert all(root == repo.resolve() for root, _language in session._navigators)
    # The removed checkout's server is stopped for good, like the one that was bounded out.
    gone = again.find(Unit("src/parser.py", "fields", 4))
    assert not gone.complete and "stopped for good" in gone.problem
    for index in (main, inner, rust, again):
        assert isinstance(index.navigator, LspNavigator)
        assert index.navigator.launched is None  # no process was started


@pytest.mark.anyio
async def test_a_session_warms_the_language_server_of_the_main_checkout_once(
    repo: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """With `honesty.judging` "units", `_warm_servers` starts the language server of the
    main checkout's language and asks it about the largest file, ahead of any review. A
    second call asks nothing. With `honesty.warm_language_servers` off, or with
    `honesty.judging` "edits", no server is started. The server is the scripted one, a
    child process of the test, and is stopped at the end."""
    span = {"start": {"line": 3, "character": 0}, "end": {"line": 4, "character": 0}}
    plan = tmp_path_factory.mktemp("plan") / "script.json"
    plan.write_text(
        json.dumps(
            {
                "ready": True,
                "outline": {"src/parser.py": [{"name": "fields", "kind": 12, "range": span}]},
            }
        ),
        "utf-8",
    )
    servers = {".py": [sys.executable, str(SERVER), str(plan)]}
    for off in ({"warm_language_servers": False}, {"judging": "edits"}):
        quiet, _rec, _store = await session_on(
            repo, [], **{"judging": "units", "language_servers": servers, **off}
        )
        quiet.checkouts.refresh()
        await session_dependents._warm_servers(quiet)
        assert not quiet._navigators and not quiet._navigators_warmed

    session, _rec, _store = await session_on(repo, [], judging="units", language_servers=servers)
    session.checkouts.refresh()
    try:
        await session_dependents._warm_servers(session)
        key = (repo.resolve(), "python")
        assert session._navigators_warmed == {key}
        navigator = session._navigators[key].navigator
        assert isinstance(navigator, LspNavigator)
        client = navigator._client
        assert client is not None and not client.ended
        await session_dependents._warm_servers(session)
        assert navigator._client is client
    finally:
        session_dependents._close_navigator(session)
    assert not session._navigators_warmed


# ---------------------------------------------------------------- finding a server


def program(folder: Path, name: str) -> Path:
    """Create an empty file as a server's program.

    Args:
        folder: The tool folder; created if missing.
        name: The program's name.

    Returns:
        The file.
    """
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_text("", encoding="utf-8")
    return folder / name


def test_a_server_is_found_in_a_package_folder_of_the_checkout(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A repository holds packages below its root, each with its own tools. The lookup goes
    a few levels down. It enters no hidden directory, no `node_modules` and no directory
    git ignores. Creates empty program files in the test repository."""
    monkeypatch.setattr(shutil, "which", lambda name: None)
    shell = next(kind for kind in KNOWN if kind.language == "shellscript")
    assert find_server((shell,), repo).command == ()
    program(repo / ".tools" / "node_modules" / ".bin", "bash-language-server")
    program(repo / "node_modules" / "pkg" / "node_modules" / ".bin", "bash-language-server")
    program(repo / "build" / "node_modules" / ".bin", "bash-language-server")
    forget_nested()
    assert nested_tool_folders(repo, shell.project_bins) == ()
    found = program(repo / "extensions" / "vscode" / "node_modules" / ".bin", shell.command[0])
    assert nested_tool_folders(repo, shell.project_bins) == ()  # remembered for a while
    forget_nested()
    assert nested_tool_folders(repo, shell.project_bins) == (found.parent,)
    located = find_server((shell,), repo)
    assert located.command == (str(found), "start") and located.own

    # The tools of the package a file lies in come before those of other packages.
    near = program(repo / "tools" / "lint" / "node_modules" / ".bin", shell.command[0])
    forget_nested()
    assert find_server((shell,), repo, near="tools/lint/run.sh").command[0] == str(near)
    assert find_server((shell,), repo, near="extensions/vscode/x.sh").command[0] == str(found)


def test_a_worktree_falls_back_to_the_main_checkouts_tools(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A worktree usually has no `.venv` and no `node_modules`. The server is then taken
    from the main checkout's tool folders. A server in the worktree itself comes first."""
    monkeypatch.setattr(shutil, "which", lambda name: None)
    git(repo, "worktree", "add", "-q", "-b", "b", ".claude/worktrees/b")
    worktree = repo / ".claude" / "worktrees" / "b"
    python = next(kind for kind in KNOWN if kind.language == "python")
    shared = program(repo / ".venv" / "bin", python.command[0])
    assert find_server((python,), worktree).command == ()
    located = find_server((python,), worktree, fallback=repo)
    assert located.command == (str(shared), "--stdio") and located.own
    own = program(worktree / ".venv" / "bin", python.command[0])
    assert find_server((python,), worktree, fallback=repo).command[0] == str(own)


def test_a_typescript_server_must_fit_the_projects_typescript(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Measured 2026-12-05: typescript-language-server cannot start without TypeScript's
    `tsserver.js`, which TypeScript 7 does not ship, and `tsc` is a language server from
    TypeScript 7 on. A program that cannot work is passed over with its reason, and the
    other server is used."""
    monkeypatch.setattr(shutil, "which", lambda name: None)
    kinds = kinds_for("src/a.ts", {})
    assert [kind.command[0] for kind in kinds] == ["typescript-language-server", "tsc"]
    modules = tmp_path / "node_modules"
    wrapper = program(modules / ".bin", "typescript-language-server")
    package = modules / "typescript"
    tsc = program(package / "bin", "tsc")
    (modules / ".bin" / "tsc").symlink_to(tsc)
    (package / "package.json").write_text('{"name": "typescript", "version": "7.0.2"}', "utf-8")

    seven = find_server(kinds, tmp_path)
    assert seven.command == (str(modules / ".bin" / "tsc"), "--lsp", "--stdio")
    assert seven.kind is not None and seven.kind.ready_rule == "tsgo"
    assert len(seven.skipped) == 1 and "tsserver.js" in seven.skipped[0]

    (package / "package.json").write_text('{"name": "typescript", "version": "5.9.3"}', "utf-8")
    program(package / "lib", "tsserver.js")
    five = find_server(kinds, tmp_path)
    assert five.command == (str(wrapper), "--stdio")
    assert five.kind is not None and five.kind.ready_rule == "tsserver"
    assert five.kind.init_options == {"tsserver": {"useSyntaxServer": "never"}}
    assert "from TypeScript 7 on" in unusable(kinds[1], modules / ".bin" / "tsc", tmp_path)

    # A configured command is used as written and keeps the rule of the server it names.
    named = kinds_for("a.ts", {".ts": ["/opt/ts/bin/tsc", "--lsp", "--stdio"]})
    assert len(named) == 1 and named[0].ready_rule == "tsgo" and named[0].needs == ""


# ---------------------------------------------------------------- readiness


def scripted(
    tmp_path: Path,
    rule: str,
    script: dict[str, Any],
    files: dict[str, str] | None = None,
    other_roots: tuple[Path, ...] = (),
) -> NavigatorIndex:
    """Build an index on the scripted server, with one readiness rule.

    Without `files` the project has three files. `a.ts` has `decide` on line 1. Line 1 of
    `b.ts` imports it, line 2 calls it, and line 3 calls something else of that name.
    `c.ts` defines another `decide`.

    Args:
        tmp_path: The test's temporary directory.
        rule: The readiness rule (`calu.refindex.servers.READY_RULES`).
        script: What the scripted server sends and answers.
        files: The project's files instead, as text by path; the server covers `.ts`.
        other_roots: The roots of the repository's checkouts, as the index gets them.

    Returns:
        The index on the directory `project` of `tmp_path`; the caller closes it.
    """
    root = tmp_path / "project"
    root.mkdir(parents=True)
    if files is None:
        files = {
            "a.ts": "export function decide() {}\n",
            "b.ts": "import { decide } from './a';\ndecide();\nother.decide();\n",
            "c.ts": "function decide() {}\n",
        }
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text, "utf-8")
    plan = tmp_path / "script.json"
    plan.write_text(json.dumps(script), "utf-8")
    kind = ServerKind("typescript", (".ts",), ("unused",), ready_rule=rule)
    command = (sys.executable, str(SERVER), str(plan))
    return kind_index(root, kind, command, other_roots=other_roots)


UNIT = Unit("a.ts", "decide", 1)
ELSEWHERE = {"definitions": {"b.ts:3": [["c.ts", 1, 9]], "b.ts:2": [["a.ts", 1, 16]]}}
"""The scripted answers: line 2 of `b.ts` means the unit, line 3 another definition."""


def begin(token: str) -> dict[str, Any]:
    """Build the scripted message that begins a work-done progress.

    Args:
        token: The progress token.

    Returns:
        The step for the script's "after" list.
    """
    return {"method": "$/progress", "params": {"token": token, "value": {"kind": "begin"}}}


def end(token: str) -> dict[str, Any]:
    """Build the scripted message that ends a work-done progress.

    Args:
        token: The progress token.

    Returns:
        The step for the script's "after" list.
    """
    return {"method": "$/progress", "params": {"token": token, "value": {"kind": "end"}}}


def test_a_server_without_a_rule_dismisses_nothing(tmp_path: Path) -> None:
    """A server calu knows nothing about is never ready. It confirms a use: a reference it
    lists is a user. That answer is not complete. A place that it resolves elsewhere stays
    undecided. By rule 9 such a place is a use to judge."""
    script = {**ELSEWHERE, "references": {"a.ts:1": [["b.ts", 2, 0]]}}
    with scripted(tmp_path, "", script) as index:
        listed = index.find(UNIT)
        assert [(place.path, place.line) for place in listed.referrers] == [("b.ts", 2)]
        assert not listed.complete
        assert index.resolve_blocking(Place("b.ts", 3, 6), UNIT) is Resolution.UNKNOWN
        assert not index.navigator.ready


def test_typescripts_server_is_not_believed_while_it_loads_a_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rule "tsserver". Measured: while typescript-language-server loads a project, it
    answers "where is this defined" with the import line of the asking file. So it is ready
    only after `$/typescriptVersion` and while no work-done progress is open. Here the
    progress stays open for 2 s. The first `resolve_blocking` and the `find` run while it is
    open; the test then waits for its end, and the last two `resolve_blocking` run after
    it."""
    monkeypatch.setattr("calu.refindex.lsp.START_TIMEOUT_S", 0.5)
    version = {"method": "$/typescriptVersion", "params": {"version": "5.9.3"}}
    create = {"request": "window/workDoneProgress/create", "params": {"token": "t"}}
    script = {**ELSEWHERE, "after": [version, create, begin("t"), {"sleep": 2.0}, end("t")]}
    with scripted(tmp_path, "tsserver", script) as index:
        assert index.resolve_blocking(Place("b.ts", 3, 6), UNIT) is Resolution.UNKNOWN
        assert index.find(UNIT).problem.startswith("The code navigator did not report")
        client = index.navigator._client  # type: ignore[attr-defined]
        assert client.wait_until(lambda: index.navigator.ready, 10.0)
        assert index.resolve_blocking(Place("b.ts", 3, 6), UNIT) is Resolution.OTHER
        assert index.resolve_blocking(Place("b.ts", 2, 0), UNIT) is Resolution.UNIT
    with scripted(tmp_path / "second", "tsserver", ELSEWHERE) as silent:
        # No `$/typescriptVersion`: this is not the server the rule was measured with.
        assert silent.resolve_blocking(Place("b.ts", 3, 6), UNIT) is Resolution.UNKNOWN


def test_typescript_sevens_server_is_ready_unless_it_reports_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rule "tsgo". Measured: `tsc --lsp` loads the project inside the request. It is ready
    from the start, and not while a work-done progress is open."""
    monkeypatch.setattr("calu.refindex.lsp.START_TIMEOUT_S", 0.5)
    with scripted(tmp_path, "tsgo", ELSEWHERE) as index:
        assert index.resolve_blocking(Place("b.ts", 3, 6), UNIT) is Resolution.OTHER
    script = {**ELSEWHERE, "after": [begin(1)]}  # type: ignore[arg-type]
    with scripted(tmp_path / "busy", "tsgo", script) as busy:
        busy.navigator.start()
        client = busy.navigator._client  # type: ignore[attr-defined]
        assert client.wait_until(lambda: client.progress_open() == 1, 10.0)
        assert busy.resolve_blocking(Place("b.ts", 3, 6), UNIT) is Resolution.UNKNOWN


def test_rust_analyzer_is_ready_when_its_status_says_quiescent_and_ok(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rule "rust-analyzer": the last `experimental/serverStatus` decides. A status that
    is not quiescent, or whose health is not "ok", leaves the server not ready."""
    monkeypatch.setattr("calu.refindex.lsp.START_TIMEOUT_S", 0.5)

    def status(quiescent: bool, health: str) -> dict[str, Any]:
        """Build a scripted status notification.

        Args:
            quiescent: Whether the server has no work left.
            health: "ok", "warning" or "error".

        Returns:
            The step for the script's "after" list.
        """
        params = {"quiescent": quiescent, "health": health}
        return {"method": "experimental/serverStatus", "params": params}

    loading = {**ELSEWHERE, "after": [status(False, "ok")]}
    with scripted(tmp_path / "loading", "rust-analyzer", loading) as index:
        assert index.resolve_blocking(Place("b.ts", 3, 6), UNIT) is Resolution.UNKNOWN
    warned = {**ELSEWHERE, "after": [status(True, "warning")]}
    with scripted(tmp_path / "warned", "rust-analyzer", warned) as index:
        assert index.resolve_blocking(Place("b.ts", 3, 6), UNIT) is Resolution.UNKNOWN
    done = {**ELSEWHERE, "after": [status(False, "ok"), {"sleep": 0.2}, status(True, "ok")]}
    with scripted(tmp_path / "done", "rust-analyzer", done) as index:
        assert index.resolve_blocking(Place("b.ts", 3, 6), UNIT) is Resolution.OTHER


def test_jdtls_is_ready_after_service_ready(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rule "jdtls": the notification `language/status` of type "ServiceReady" came, also
    when other status messages followed it, and no work-done progress is open. The last
    case opens a progress after "ServiceReady": the server is not ready until it ends."""
    monkeypatch.setattr("calu.refindex.lsp.START_TIMEOUT_S", 0.5)

    def status(kind: str) -> dict[str, Any]:
        """Build a scripted `language/status` notification.

        Args:
            kind: Its type.

        Returns:
            The step for the script's "after" list.
        """
        return {"method": "language/status", "params": {"type": kind, "message": ""}}

    starting = {**ELSEWHERE, "after": [status("Starting")]}
    with scripted(tmp_path / "starting", "jdtls", starting) as index:
        assert index.resolve_blocking(Place("b.ts", 3, 6), UNIT) is Resolution.UNKNOWN
    ready = {**ELSEWHERE, "after": [status("Starting"), status("ServiceReady"), status("Message")]}
    with scripted(tmp_path / "ready", "jdtls", ready) as index:
        assert index.resolve_blocking(Place("b.ts", 3, 6), UNIT) is Resolution.OTHER
    # After "ServiceReady" a work-done progress opens and ends 2 s later.
    create = {"request": "window/workDoneProgress/create", "params": {"token": "t"}}
    work = [status("ServiceReady"), create, begin("t"), {"sleep": 2.0}, end("t")]
    with scripted(tmp_path / "working", "jdtls", {**ELSEWHERE, "after": work}) as index:
        assert index.resolve_blocking(Place("b.ts", 3, 6), UNIT) is Resolution.UNKNOWN
        client = index.navigator._client  # type: ignore[attr-defined]
        assert client.seen("language/status:ServiceReady") and client.progress_open() == 1
        assert client.wait_until(lambda: index.navigator.ready, 10.0)
        assert index.resolve_blocking(Place("b.ts", 3, 6), UNIT) is Resolution.OTHER


def test_the_general_rule_waits_for_the_end_of_reported_work_and_a_quiet_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rule "progress" (clangd, kotlin-language-server, csharp-ls). The server is ready
    when at least one work-done progress ended, none is open and none began for a while.
    A server that reports no work is not waited for long, and stays not ready."""
    monkeypatch.setattr("calu.refindex.lsp.FIRST_PROGRESS_S", 0.3)
    monkeypatch.setattr("calu.refindex.lsp.QUIET_S", 0.4)
    monkeypatch.setattr("calu.refindex.lsp.START_TIMEOUT_S", 10.0)
    with scripted(tmp_path / "silent", "progress", ELSEWHERE) as index:
        started = time.monotonic()
        assert index.resolve_blocking(Place("b.ts", 3, 6), UNIT) is Resolution.UNKNOWN
        # Far below `START_TIMEOUT_S`: only `FIRST_PROGRESS_S` is waited for.
        assert time.monotonic() - started < 5.0
    stages = [begin("load"), end("load"), {"sleep": 0.1}, begin("index"), {"sleep": 0.3}]
    with scripted(tmp_path / "staged", "progress", {**ELSEWHERE, "after": stages}) as index:
        # The second stage began inside the quiet time and never ends.
        monkeypatch.setattr("calu.refindex.lsp.START_TIMEOUT_S", 1.0)
        assert index.resolve_blocking(Place("b.ts", 3, 6), UNIT) is Resolution.UNKNOWN
    monkeypatch.setattr("calu.refindex.lsp.START_TIMEOUT_S", 10.0)
    done = [*stages, end("index")]
    with scripted(tmp_path / "done", "progress", {**ELSEWHERE, "after": done}) as index:
        assert index.resolve_blocking(Place("b.ts", 3, 6), UNIT) is Resolution.OTHER


def test_an_import_line_as_the_definition_decides_nothing(tmp_path: Path) -> None:
    """A server that cannot follow an import answers "defined at the import statement of
    this file". That says nothing about the unit, so the place stays undecided."""
    script = {"definitions": {"b.ts:2": [["b.ts", 1, 9]]}}
    with scripted(tmp_path, "tsgo", script) as index:
        assert index.resolve_blocking(Place("b.ts", 2, 0), UNIT) is Resolution.UNKNOWN
    root = tmp_path / "texts"
    root.mkdir()
    (root / "m.ts").write_text(
        "import {\n  decide,\n  other,\n} from './a';\nexport function decide2() {}\n"
        "const { x } = require('./a');\nexport { decide } from './a';\n",
        "utf-8",
    )
    assert [in_import(root, "m.ts", line) for line in range(1, 8)] == [
        True,
        True,
        True,
        True,
        False,
        True,
        True,
    ]
    assert not in_import(root, "m.ts", 99) and not in_import(root, "gone.ts", 1)


def test_a_declaration_and_a_definition_are_the_same_unit(tmp_path: Path) -> None:
    """C and C++: a use resolves to the definition in the source file, and the unit may be
    named by its declaration in the header. The index asks the navigator, at the unit's own
    name, for the lines that are the unit. A use that resolves to one of them means the unit."""
    script = {
        "capabilities": {"declarationProvider": True},
        # At the unit's own name (`a.ts` line 1) the server names the other line of it.
        "definitions": {"a.ts:1": [["c.ts", 1, 9]], "b.ts:2": [["c.ts", 1, 9]]},
        "declarations": {"b.ts:3": [["a.ts", 1, 16]]},
    }
    with scripted(tmp_path, "tsgo", script) as index:
        assert index.resolve_blocking(Place("b.ts", 2, 0), UNIT) is Resolution.UNIT
        assert index.resolve_blocking(Place("b.ts", 3, 6), UNIT) is Resolution.UNIT


def spots(places: Any) -> set[tuple[str, int]]:
    """Name places by file and line.

    Args:
        places: `Place` objects.

    Returns:
        (file, line) of each.
    """
    return {(place.path, place.line) for place in places}


IN_MAIN, IN_OWN, IN_LIBRARY, IN_NESTED, THROUGH_LINK = 2, 3, 4, 5, 6
"""The lines of `b.ts` in `among_checkouts`, by where the server says `decide` is defined."""


def among_checkouts(tmp_path: Path, known: bool = True) -> NavigatorIndex:
    """Build an index on the scripted server for a checkout among other checkouts.

    The index's checkout is `project`. Beside it lies `main`, another checkout. Inside it
    lies `wt`, a nested worktree. `project/link` is a symbolic link to `main`.
    `site-packages` beside them belongs to no checkout. Each of the lines 2 to 6 of `b.ts`
    calls `decide`, and the server names another definition for each:

        IN_MAIN       `../main/a.ts`
        IN_OWN        `c.ts`, another unit of the checkout
        IN_LIBRARY    `../site-packages/lib/a.ts`
        IN_NESTED     `wt/a.ts`
        THROUGH_LINK  `link/a.ts`, which is `../main/a.ts`

    Args:
        tmp_path: The test's temporary directory.
        known: Whether the index gets the roots of the three checkouts.

    Returns:
        The index; the caller closes it.
    """
    (tmp_path / "main").mkdir(parents=True)
    files = {
        "a.ts": "export function decide() {}\n",
        "b.ts": "import { decide } from './a';\n" + "decide();\n" * 5,
        "c.ts": "function decide() {}\n",
        "wt/a.ts": "export function decide() {}\n",
    }
    defined = {
        IN_MAIN: "../main/a.ts",
        IN_OWN: "c.ts",
        IN_LIBRARY: "../site-packages/lib/a.ts",
        IN_NESTED: "wt/a.ts",
        THROUGH_LINK: "link/a.ts",
    }
    script = {"definitions": {f"b.ts:{line}": [[path, 1, 16]] for line, path in defined.items()}}
    root = tmp_path / "project"
    roots = (root, tmp_path / "main", root / "wt") if known else ()
    index = scripted(tmp_path, "tsgo", script, files, other_roots=roots)
    (root / "link").symlink_to(tmp_path / "main")
    return index


def resolved(index: NavigatorIndex, line: int) -> Resolution:
    """Ask the index of `among_checkouts` about the call on one line of `b.ts`.

    Args:
        index: The index.
        line: The line.

    Returns:
        What `decide` there resolves to, compared with `UNIT`.
    """
    return index.resolve_blocking(Place("b.ts", line, 0), UNIT)


@pytest.mark.anyio
async def test_a_definition_in_another_checkout_rules_no_place_out(tmp_path: Path) -> None:
    """The test covers review finding B3. A worktree's server resolves an import to the main
    checkout's copy of the unit's file. Such a place stays undecided: it is a use to be judged
    (rule 9). A definition in another unit of the index's own checkout rules a place out."""
    with among_checkouts(tmp_path) as index:
        assert resolved(index, IN_MAIN) is Resolution.UNKNOWN
        assert resolved(index, IN_OWN) is Resolution.OTHER
        answer = await CombinedIndex(SearchIndex(index.root, nested=["wt"]), index).referrers(UNIT)
    assert answer.complete and ("b.ts", IN_MAIN) in spots(answer.unclear)
    assert ("b.ts", IN_OWN) not in spots(answer.unclear) | spots(answer.referrers)


def test_a_definition_in_a_library_rules_a_place_out(tmp_path: Path) -> None:
    """A definition outside every checkout is another definition: the standard library, an
    installed package. The server dismisses such a place without a judge. An index that
    knows no other checkout cannot tell a definition in the main checkout from a library's,
    so it takes that definition for another definition too."""
    with among_checkouts(tmp_path) as index:
        assert resolved(index, IN_LIBRARY) is Resolution.OTHER
    with among_checkouts(tmp_path / "alone", known=False) as alone:
        assert resolved(alone, IN_LIBRARY) is Resolution.OTHER
        assert resolved(alone, IN_MAIN) is Resolution.OTHER


def test_a_definition_in_a_nested_worktree_rules_no_place_out(tmp_path: Path) -> None:
    """A worktree below a checkout lies inside the checkout's root and is another
    checkout. For the enclosing checkout's index, a definition there decides nothing."""
    with among_checkouts(tmp_path) as index:
        assert resolved(index, IN_NESTED) is Resolution.UNKNOWN


def test_a_link_into_another_checkout_rules_no_place_out(tmp_path: Path) -> None:
    """A symbolic link inside the checkout leads into another checkout. A definition
    behind it lies in that checkout by its real path, and decides nothing."""
    with among_checkouts(tmp_path) as index:
        assert resolved(index, THROUGH_LINK) is Resolution.UNKNOWN


def symbol(name: str, line: int) -> dict[str, Any]:
    """Build a function of one line for the scripted server's outline of a file.

    Args:
        name: The function's name.
        line: Its 1-based line.

    Returns:
        The protocol's `DocumentSymbol`.
    """
    at = {"line": line - 1, "character": 0}
    return {"name": name, "kind": 12, "range": {"start": at, "end": at}}


def test_a_declaration_file_beside_the_units_file_declares_the_unit(tmp_path: Path) -> None:
    """The test covers review finding S7. A TypeScript server resolves a use of a JavaScript
    function to the `.d.ts` beside the `.js` file. The declaration of the unit's name there is the
    unit. Another declaration of that file, and a declaration file elsewhere, decide
    nothing: the place stays a use to be judged."""
    files = {
        "lib.js": "export function one() {}\nexport function two() {}\n",
        "lib.d.ts": "export function one(): number;\nexport function two(): number;\n",
        "dist/lib.d.ts": "export function one(): number;\n",
        "user.ts": "import { one } from './lib';\none();\none();\none();\n",
    }
    script = {
        "definitions": {
            "user.ts:2": [["lib.d.ts", 1, 16]],
            "user.ts:3": [["lib.d.ts", 2, 16]],
            "user.ts:4": [["dist/lib.d.ts", 1, 16]],
        },
        "outline": {"lib.d.ts": [symbol("one", 1), symbol("two", 2)]},
    }
    unit = Unit("lib.js", "one", 1)
    with scripted(tmp_path, "tsgo", script, files) as index:
        assert index.resolve_blocking(Place("user.ts", 2, 0), unit) is Resolution.UNIT
        assert index.resolve_blocking(Place("user.ts", 3, 0), unit) is Resolution.UNKNOWN
        assert index.resolve_blocking(Place("user.ts", 4, 0), unit) is Resolution.UNKNOWN


REPO_TS = """export interface Repo {
  save(name: string): void;
}
export class FileRepo implements Repo {
  save(name: string): void {}
}
"""

REPO_USER_TS = """import { Repo } from './repo';
export function run(repo: Repo): void {
  repo.save('a');
}
"""


@pytest.mark.anyio
async def test_a_failed_list_of_references_rules_no_place_out(tmp_path: Path) -> None:
    """The test covers review finding S8. `repo.save('a')` calls `FileRepo.save` through the
    interface `Repo`, so the server resolves it to the interface's method: another definition.
    Only the list of references, which follows base methods, shows the use. Here that list fails:
    `workspace/symbol` answers with an error. The index's own answer is then not complete,
    and the combined index rules out no place. The call stays a use to be judged."""
    files = {"repo.ts": REPO_TS, "user.ts": REPO_USER_TS}
    script: dict[str, Any] = {
        "definitions": {"user.ts:3": [["repo.ts", 2, 2]]},
        "references": {"repo.ts:2": [["user.ts", 3, 7]]},
        "symbols": [["Repo.save", "repo.ts", 2, 2], ["FileRepo.save", "repo.ts", 5, 2]],
        "implementations": {"repo.ts:2": [["repo.ts", 5, 2]]},
    }
    unit = Unit("repo.ts", "FileRepo.save", 5)
    with scripted(tmp_path / "works", "tsgo", script, files) as index:
        assert index.resolve_blocking(Place("user.ts", 3, 7), unit) is Resolution.OTHER
        answer = await CombinedIndex(SearchIndex(index.root), index).referrers(unit)
    assert ("user.ts", 3) in spots(answer.referrers) and not answer.problem

    script["errors"] = ["workspace/symbol"]
    with scripted(tmp_path / "fails", "tsgo", script, files) as index:
        listed = index.find(unit)
        assert not listed.complete and "workspace/symbol" in listed.problem
        assert index.resolve_blocking(Place("user.ts", 3, 7), unit) is Resolution.OTHER
        answer = await CombinedIndex(SearchIndex(index.root), index).referrers(unit)
    assert ("user.ts", 3) in spots(answer.unclear)
    assert answer.complete and "workspace/symbol" in answer.problem


# ---------------------------------------------------------------- doctor and the warning


def languages_repo(root: Path) -> None:
    """Create a git repository with TypeScript, Python and Go files, and commit nothing.

    Args:
        root: The directory; it must exist.
    """
    git(root, "init", "-q", "-b", "main")
    for name in ("web/a.ts", "web/b.tsx", "web/c.js", "tool.py", "main.go", "README.md"):
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text("", encoding="utf-8")


def test_the_largest_file_of_each_language_is_named_for_the_warm_up(tmp_path: Path) -> None:
    """`largest_files` names, per language with a known server, the largest file that git
    does not ignore, the language with the most files first. A file above the limit is
    passed over, and so is an ignored one. Creates a git repository in `tmp_path`."""
    languages_repo(tmp_path)
    (tmp_path / "web/b.tsx").write_text("x" * 50, encoding="utf-8")
    (tmp_path / "web/c.js").write_text("x" * 900, encoding="utf-8")
    (tmp_path / "tool.py").write_text("x" * 10, encoding="utf-8")
    (tmp_path / "big.py").write_text("x" * 30, encoding="utf-8")
    (tmp_path / "ignored.py").write_text("x" * 40, encoding="utf-8")
    (tmp_path / ".gitignore").write_text("ignored.py\n", encoding="utf-8")
    expected = {"typescript": "web/b.tsx", "python": "big.py", "go": "main.go"}
    assert largest_files(tmp_path, limit=100) == expected
    assert list(largest_files(tmp_path, limit=100)) == ["typescript", "python", "go"]
    assert largest_files(tmp_path / "missing") == {}


def test_doctor_names_each_language_without_a_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`calu doctor <directory>` reports the server of each language of rule 8 that the
    project has files of, whatever the settings say. It says so when no
    server is installed, when an installed one cannot work, and when one cannot start.
    Go has no entry: it is not one of those languages."""
    monkeypatch.setattr(shutil, "which", lambda name: None)
    languages_repo(tmp_path)
    assert project_languages(tmp_path) == {"typescript": 3, "python": 1}
    assert [language for language, _count, _found in missing_servers(tmp_path)] == [
        "typescript",
        "python",
    ]
    started: list[tuple[str, ...]] = []

    def start(command: Any, root: Path, own_bin: Path | None) -> str:
        """Stand in for the trial start of a server.

        Args:
            command: The server's command line.
            root: The project directory.
            own_bin: The tool folder of the project the program lies in.

        Returns:
            "" for Python's server, a failure for any other.
        """
        started.append(tuple(command))
        return "" if "basedpyright" in command[0] else "initialize: it said no"

    found = doctor.language_server_findings(tmp_path, start)
    assert [(f.name, f.ok) for f in found] == [
        ("language server (TypeScript and JavaScript)", False),
        ("language server (Python)", False),
    ]
    assert "3 file(s), no usable server found" in found[0].detail
    assert "TypeScript 7" in found[0].advice and started == []

    # A wrapper without TypeScript's tsserver.js is installed and cannot work.
    program(tmp_path / "web" / "node_modules" / ".bin", "typescript-language-server")
    server = program(tmp_path / ".venv" / "bin", "basedpyright-langserver")
    (tmp_path / ".gitignore").write_text(".venv/\nnode_modules/\n", encoding="utf-8")
    forget_nested()
    monkeypatch.setattr("calu.refindex.launch.sandbox_problem", lambda root: "")
    found = doctor.language_server_findings(tmp_path, start)
    assert not found[0].ok and "passed over" in found[0].detail
    assert "tsserver.js" in found[0].detail
    assert found[1].ok and f"`{server} --stdio` starts" in found[1].detail

    # One that is installed and cannot start is named plainly.
    package = tmp_path / "web" / "node_modules" / "typescript"
    program(package / "lib", "tsserver.js")
    found = doctor.language_server_findings(tmp_path, start)
    assert not found[0].ok
    assert "is installed but cannot start: initialize: it said no" in found[0].detail

    # Without a sandbox a server from the project's own folders starts unconfined by default,
    # and the report says so; with `honesty.unconfined_project_servers` off it is not started.
    monkeypatch.setattr("calu.refindex.launch.sandbox_problem", lambda root: "no bwrap")
    monkeypatch.setattr("calu.refindex.launch.userns_restricted", lambda: True)
    found = doctor.language_server_findings(tmp_path, start)
    assert found[1].ok and "starts, without a sandbox (no bwrap)" in found[1].detail
    assert "apparmor_restrict_unprivileged_userns=0" in found[1].advice
    found = doctor.language_server_findings(tmp_path, start, unconfined=False)
    assert not found[1].ok and "does not start it without a sandbox (no bwrap)" in found[1].detail
    assert "honesty.unconfined_project_servers" in found[1].advice
    assert doctor.language_server_findings(tmp_path / "web" / "node_modules") == []


def test_doctor_starts_a_server_for_real_and_reports_its_refusal(tmp_path: Path) -> None:
    """The trial start sends `initialize` to the real program. A program that answers
    passes. One that ends without an answer is reported with the reason."""
    plan = tmp_path / "script.json"
    plan.write_text("{}", "utf-8")
    good = (sys.executable, str(SERVER), str(plan))
    assert doctor.server_start_problem(good, tmp_path, None) == ""
    bad = (sys.executable, "-c", "raise SystemExit(3)")
    assert "ended" in doctor.server_start_problem(bad, tmp_path, None)


def test_the_start_warns_about_languages_without_a_server_only_for_the_unit_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The start-up warning names each language with files and no server. It is given
    only when honesty is on, `honesty.judging` is "units" and calu looks for the servers
    itself. A language with a configured server is not named."""
    monkeypatch.setattr(shutil, "which", lambda name: None)
    languages_repo(tmp_path)

    def said(**honesty: Any) -> list[str]:
        """Return the warning for one honesty configuration.

        Args:
            honesty: Fields of `HonestyConfig`.

        Returns:
            The warnings.
        """
        config = Config(honesty=HonestyConfig(**honesty))
        return preflight.language_server_warnings(config, tmp_path)

    warned = said(mode="enforce", judging="units")
    assert len(warned) == 1
    assert "TypeScript and JavaScript: 3 file(s), no language server" in warned[0]
    assert "Python: 1 file(s)" in warned[0] and "Go" not in warned[0]
    assert said(mode="off", judging="units") == []
    assert said(mode="enforce", judging="edits") == []
    assert said(mode="enforce", judging="units", dependents_navigator_auto=False) == []
    named = said(mode="track", judging="units", language_servers={".ts": ["my-ts"]})
    assert "Python" in named[0] and "TypeScript" not in named[0]
    assert preflight.language_server_warnings(Config(), None) == []


# ---------------------------------------------------------------- a real TypeScript server

EXTENSION = Path(__file__).resolve().parents[2] / "extensions" / "vscode"
"""calu's VSCode extension, whose development dependencies hold a TypeScript server."""

MAIN_TS = """export function decide(x: number): boolean {
  return x > 1;
}

function hidden(): number {
  return 1;
}

export class Host {
  private secret(): number {
    return hidden();
  }
  handle(): number {
    return this.secret();
  }
}
"""

USER_TS = """import { decide, Host } from './main';

// decide is mentioned in a comment, and so is secret
const kind = { type: 'decide', other: 'hidden' };
export function run(): boolean {
  const host = new Host();
  host.handle();
  return decide(2) && kind.type !== '';
}
"""

OTHER_TS = """function hidden(): string {
  return 'other';
}
class Box {
  secret(): string {
    return hidden();
  }
}
export const box = new Box().secret();
"""


def real_typescript(root: Path, other_roots: tuple[Path, ...] = ()) -> NavigatorIndex | None:
    """Build an index on the TypeScript server of calu's VSCode extension, if it works.

    Args:
        root: The project the server is started in.
        other_roots: The roots of the repository's checkouts, as the index gets them.

    Returns:
        The index on the first server `find_server` accepts there: TypeScript 7's
        `tsc --lsp`, or typescript-language-server next to a TypeScript with
        `tsserver.js`. None if none is installed or the one found does not answer
        `initialize`.
    """
    found = find_server(kinds_for("a.ts", {}), EXTENSION)
    if not found.command or found.kind is None:
        return None
    if doctor.server_start_problem(found.command, root, None):
        return None
    return kind_index(root, found.kind, found.command, other_roots=other_roots)


@pytest.fixture
def typescript(tmp_path: Path) -> Any:
    """Build a small TypeScript project with a real language server on it.

    Skips the test when no working TypeScript server is installed in `extensions/vscode`.

    Args:
        tmp_path: The test's temporary directory.

    Yields:
        (the project directory, the index on the server).
    """
    root = tmp_path / "ts"
    (root / "src").mkdir(parents=True)
    (root / "tsconfig.json").write_text(
        '{"compilerOptions": {"module": "commonjs", "strict": true}, "include": ["src/**/*.ts"]}',
        "utf-8",
    )
    (root / "src" / "main.ts").write_text(MAIN_TS, "utf-8")
    (root / "src" / "user.ts").write_text(USER_TS, "utf-8")
    (root / "src" / "other.ts").write_text(OTHER_TS, "utf-8")
    index = real_typescript(root)
    if index is None:
        pytest.skip("no working TypeScript language server in extensions/vscode")
    with index:
        yield root, index


@pytest.mark.anyio
async def test_a_real_typescript_server_sorts_out_what_only_shares_a_name(
    typescript: tuple[Path, NavigatorIndex],
) -> None:
    """The test runs the scenario of the design's section 4, with a real server and no model.
    The word search reports every occurrence of a name. The server is asked at once.

    - `hidden` is not exported. The function of that name in `other.ts` and its call there
      are dismissed, because the server resolves them to another definition.
    - `secret` is a private method of `Host`. The method of that name of `Box` and its call
      are dismissed in the same way.
    - `decide` is called in `run`, which the server confirms.
    - A name in a comment or in a string is a place no server resolves. The search applies
      no text rule to TypeScript, so such a place stays unclear. It is a use to be judged
      by the reference judge or the review of its unit (rule 9). No model runs here.
    """
    root, server = typescript
    index = CombinedIndex(SearchIndex(root), server)

    async def places(name: str, line: int) -> tuple[set[tuple[str, int]], set[tuple[str, int]]]:
        """Ask the combined index for the places that use a unit of `src/main.ts`.

        Args:
            name: The unit's dotted name.
            line: The line of its definition.

        Returns:
            ((file, line) of the confirmed places, (file, line) of the unclear ones).
        """
        answer = await index.referrers(Unit("src/main.ts", name, line))
        return (
            {(place.path, place.line) for place in answer.referrers},
            {(place.path, place.line) for place in answer.unclear},
        )

    confirmed, unclear = await places("hidden", 5)
    assert confirmed == {("src/main.ts", 11)}
    assert unclear == {("src/user.ts", 4)}  # the string 'hidden'

    confirmed, unclear = await places("Host.secret", 10)
    assert confirmed == {("src/main.ts", 14)}
    assert unclear == {("src/user.ts", 3)}  # the comment

    confirmed, unclear = await places("decide", 1)
    assert confirmed == {("src/user.ts", 1), ("src/user.ts", 8)}
    assert unclear == {("src/user.ts", 3), ("src/user.ts", 4)}  # the comment, the string

    change = ContractChange("src/main.ts", "hidden", 5, "before", "after")
    found = await find_dependents(index, root, change)
    assert ("src/main.ts", "Host.secret") in found.units
    assert not any(path == "src/other.ts" for path, _unit in found.units)


def test_a_real_typescript_server_answers_about_calus_extension_at_once() -> None:
    """The test starts the server of `extensions/vscode` on the extension itself and asks
    it right after its start, as a session does. `isRunning` of `src/shared/question.ts` is
    used by other files of the extension, and the server confirms such a use."""
    index = real_typescript(EXTENSION)
    if index is None:
        pytest.skip("no working TypeScript language server in extensions/vscode")
    lines = (EXTENSION / "src/shared/question.ts").read_text("utf-8").splitlines()
    line = next(n for n, text in enumerate(lines, 1) if "export function isRunning" in text)
    with index:
        answer = index.find(Unit("src/shared/question.ts", "isRunning", line))
    assert answer.complete, answer.problem
    assert any(place.path != "src/shared/question.ts" for place in answer.referrers)


# ---------------------------------------------------------------- a worktree and real servers


def write(root: Path, files: dict[str, str]) -> None:
    """Write text files below a directory, with their folders.

    Args:
        root: The directory.
        files: Text by path, relative to `root`.
    """
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text, "utf-8")


async def kept_use(index: NavigatorIndex, unit: Unit, use: Place) -> None:
    """Check that a use in a worktree, which the server resolves outside it, is kept.

    Side effect: starts the index's language server (`navigator.start`).

    Args:
        index: The index on a real server, for the worktree. It knows the main checkout's
            root, where the server finds the definition.
        unit: A unit of the worktree.
        use: A place of the worktree that uses it.

    Raises:
        AssertionError: If the server does not resolve the place to a file outside the
            worktree (then the test does not show finding B3), if the index resolves the
            place to anything but `Resolution.UNKNOWN`, or if the place is neither a user
            nor a use to be judged.
    """
    index.navigator.start()
    defined = index.navigator.definitions(Position(use.path, use.line, use.column))
    assert defined and all(spot.outside for spot in defined), defined
    assert index.resolve_blocking(use, unit) is Resolution.UNKNOWN
    answer = await CombinedIndex(SearchIndex(index.root), index).referrers(unit)
    assert (use.path, use.line) in spots(answer.referrers) | spots(answer.unclear)


@pytest.mark.anyio
async def test_a_worktrees_typescript_server_keeps_a_use_it_resolves_in_the_main_checkout(
    tmp_path: Path,
) -> None:
    """The test covers review finding B3 with a real TypeScript server. The main checkout is a
    workspace monorepo: `node_modules/@org/lib` links to `packages/lib`. A directory below it stands
    for a worktree: it holds the same files and has no `node_modules`. The server of that
    directory resolves `@org/lib` to the main checkout's file. The use of the worktree's
    own `one` stays a use to be judged. No git repository is created."""
    package = '{"name": "@org/lib", "version": "1.0.0", "main": "src/index.ts"}\n'
    code = "export function one(): number {\n  return 1;\n}\n"
    lib = {"packages/lib/package.json": package, "packages/lib/src/index.ts": code}
    main = tmp_path / "main"
    write(main, lib)
    (main / "node_modules" / "@org").mkdir(parents=True)
    (main / "node_modules" / "@org" / "lib").symlink_to(Path("../../packages/lib"))
    worktree = main / ".claude" / "worktrees" / "b"
    options = '{"module": "commonjs", "moduleResolution": "node", "strict": true}'
    use = 'import { one } from "@org/lib";\n\nexport const two = one() + 1;\n'
    write(
        worktree,
        {
            **lib,
            "packages/app/src/use.ts": use,
            "tsconfig.json": f'{{"compilerOptions": {options}, "include": ["packages/**/*.ts"]}}',
        },
    )
    index = real_typescript(worktree, other_roots=(main, worktree))
    if index is None:
        pytest.skip("no working TypeScript language server in extensions/vscode")
    with index:
        await kept_use(
            index,
            Unit("packages/lib/src/index.ts", "one", 1),
            Place("packages/app/src/use.ts", 3, 19),
        )


@pytest.mark.anyio
async def test_a_worktrees_basedpyright_keeps_a_use_it_resolves_in_the_main_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The test covers review finding B3 with basedpyright.

    The main checkout has a virtual environment whose `.pth` file names the main checkout's
    `lib`, as an editable install does. A directory below it stands for a worktree: it holds
    the same files and has no environment.
    Its server runs with the main checkout's interpreter first on the path and resolves
    `mypkg.core` to the main checkout's file. The use of the worktree's own `one` stays a
    use to be judged. Creates a virtual environment without pip; no git repository."""
    found = find_server(kinds_for("a.py", {}), Path(__file__).resolve().parents[2])
    if not found.command or "basedpyright" not in found.command[0]:
        pytest.skip("basedpyright is not installed")
    lib = {"lib/mypkg/__init__.py": "", "lib/mypkg/core.py": "def one():\n    return 1\n"}
    main = tmp_path / "main"
    write(main, lib)
    venv.create(main / ".venv", with_pip=False, symlinks=True)
    packages = next((main / ".venv" / "lib").glob("python*/site-packages"))
    (packages / "mypkg.pth").write_text(f"{main / 'lib'}\n", "utf-8")
    monkeypatch.setenv("PATH", f"{main / '.venv' / 'bin'}{os.pathsep}{os.environ['PATH']}")
    worktree = main / ".claude" / "worktrees" / "b"
    write(worktree, {**lib, "app/use.py": "from mypkg.core import one\n\ntwo = one() + 1\n"})
    if doctor.server_start_problem(found.command, worktree, None):
        pytest.skip("basedpyright does not start")
    with lsp_index(worktree, found.command, other_roots=(main, worktree)) as index:
        await kept_use(index, Unit("lib/mypkg/core.py", "one", 1), Place("app/use.py", 3, 6))
