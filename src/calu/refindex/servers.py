"""Which language server reads which files, and where a session finds it.

The reference index asks a language server which places use a unit
(`calu.refindex.navigator`). Each language has its own server. A session uses the server
of the language of the unit that changed, if the project has one: calu installs none. A
language server is a development dependency of the project a session works in, like a
linter (the owner, requirements 57 and 58).

`KNOWN` lists the servers calu knows by name, so that a project needs no setting for them.
`honesty.language_servers` names a server for any other file ending, or another command for
a known one. A language can have more than one entry: TypeScript has two servers, and a
project can run only the one that fits its TypeScript version (`unusable`).

`find_server` looks for a server in these places, per checkout:

    1. the tool folders of the checkout     <root>/.venv/bin, <root>/node_modules/.bin
    2. the tool folders of its packages     <root>/extensions/vscode/node_modules/.bin
       (`nested_tool_folders`)
    3. 1 and 2 in the main checkout,        a worktree usually has no `.venv` and no
       for a worktree                       `node_modules`
    4. the path

A server's readiness rule decides how far calu believes it (`ServerKind.ready_rule`,
implemented by `calu.refindex.lsp.LspNavigator`). Only an answer of a ready server can show
that a place means another unit. A server that is not ready confirms uses and outlines
files, and dismisses nothing. Each rule and what it rests on:

- **"log"** (basedpyright). Ready when a log message matches `ready_log`. Measured on
  calu's code (`agent/records/notes/spike-results.md`).
- **"tsserver"** (typescript-language-server, started with `useSyntaxServer` "never").
  Ready when `$/typescriptVersion` came and no work-done progress is open. Measured
  2026-12-05 with 5.3.0 and TypeScript 5.9.3, see below.
- **"tsgo"** (`tsc --lsp` of TypeScript 7). Ready when no work-done progress is open.
  Measured 2026-12-05 with 7.0.2. Asked right after `initialize`, it loaded the project
  inside the request and answered with the definition in the other file.
- **"rust-analyzer"**. Ready when the last `experimental/serverStatus` says `quiescent`
  and health "ok". From rust-analyzer's `lsp-extensions.md`, "Server Status". Not run here.
- **"jdtls"**. Ready when `language/status` of type "ServiceReady" came and no work-done
  progress is open. From the server's protocol notes. Not run here.
- **"progress"** (clangd, kotlin-language-server, csharp-ls). The general rule. Ready when
  at least one work-done progress ended, none is open, and none began for `QUIET_S`.
  clangd reports its background index as the progress `backgroundIndexProgress`. None of
  the three was run here.
- **""** (every other server). Never ready: nothing is known about them.

The measurement behind "tsserver": typescript-language-server starts two tsserver
processes by default. While the project loads, it sends `textDocument/definition` to the
one that reads single files only. That process was asked right after `initialize` for the
definition of a call of an imported function. It answered with the import line of the
asking file, 0.2 s before its progress "Initializing JS/TS language features" ended. That
answer would dismiss a real use. With the initialization option `tsserver.useSyntaxServer`
"never" the same question was answered after the progress ended, with the definition in
the other file. So calu sends that option, and takes no answer that arrived while a progress was
open.

The "progress" rule has no measurement behind it. It is conservative in one direction
only: a server that reports no progress at all never becomes ready.
"""

import json
import os
import shutil
import subprocess
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

READY_RULES = ("", "log", "tsserver", "tsgo", "rust-analyzer", "jdtls", "progress")
"""The readiness rules `calu.refindex.lsp.LspNavigator` implements (the module docstring)."""

NESTED_DEPTH = 3
"""How many directory levels below a checkout's root its packages are looked for."""

NESTED_DIRECTORIES = 3000
"""Most directories one search for package folders reads."""

NESTED_TTL_S = 60.0
"""How long the package folders found in a checkout are remembered."""

GIT_TIMEOUT_S = 10.0
"""Longest wait for git's answer to which package folders it ignores, or which files it lists."""

WARM_FILE_BYTES = 1_000_000
"""The largest file `largest_files` names for the first question to a language server."""


@dataclass(frozen=True)
class ServerKind:
    """One language server of one language."""

    language: str
    """The protocol's language id, e.g. "python" or "rust"."""
    suffixes: tuple[str, ...]
    """The endings of the file names the server reads."""
    command: tuple[str, ...]
    """The program and its arguments; the server speaks the protocol on stdin and stdout."""
    project_bins: tuple[str, ...] = ()
    """Directories of the project in which the program is looked for first, relative to the
    project or to one of its packages. The project's own tools are installed there."""
    ready_log: str = ""
    """A regular expression for the log message with which the server says that it has read
    the project; "" if none is known. Used by the rule "log"."""
    ready_rule: str = ""
    """One of `READY_RULES`: how the server shows that it has read the project. "" with a
    `ready_log` means "log". A server with no rule is never taken as ready. It confirms uses
    and outlines files, but its answers are not complete, and no place is dismissed because
    of one (`NavigatorIndex.resolve_blocking`)."""
    init_options: Mapping[str, Any] = field(default_factory=dict[str, Any], hash=False)
    """The `initializationOptions` the server is started with."""
    needs: str = ""
    """The requirement of the program besides itself, which `unusable` checks: "tsserver" (a
    TypeScript installation with `lib/tsserver.js`), "typescript7" (the program is the
    `tsc` of TypeScript 7 or later), or "" for nothing."""


KNOWN: tuple[ServerKind, ...] = (
    ServerKind(
        "python",
        (".py", ".pyi"),
        ("basedpyright-langserver", "--stdio"),
        (".venv/bin",),
        r"Found \d+ source files?",
        "log",
    ),
    ServerKind(
        "typescript",
        (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"),
        ("typescript-language-server", "--stdio"),
        ("node_modules/.bin",),
        ready_rule="tsserver",
        init_options={"tsserver": {"useSyntaxServer": "never"}},
        needs="tsserver",
    ),
    ServerKind(
        "typescript",
        (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"),
        ("tsc", "--lsp", "--stdio"),
        ("node_modules/.bin",),
        ready_rule="tsgo",
        needs="typescript7",
    ),
    ServerKind("rust", (".rs",), ("rust-analyzer",), ready_rule="rust-analyzer"),
    ServerKind(
        "cpp", (".c", ".h", ".cc", ".cpp", ".cxx", ".hpp"), ("clangd",), ready_rule="progress"
    ),
    ServerKind("go", (".go",), ("gopls",)),
    ServerKind("java", (".java",), ("jdtls",), ready_rule="jdtls"),
    ServerKind("kotlin", (".kt", ".kts"), ("kotlin-language-server",), ready_rule="progress"),
    ServerKind(
        "shellscript", (".sh", ".bash"), ("bash-language-server", "start"), ("node_modules/.bin",)
    ),
    ServerKind("ruby", (".rb",), ("ruby-lsp",)),
    ServerKind("csharp", (".cs",), ("csharp-ls",), ready_rule="progress"),
    ServerKind("swift", (".swift",), ("sourcekit-lsp",)),
    ServerKind("lua", (".lua",), ("lua-language-server",)),
    ServerKind("zig", (".zig",), ("zls",)),
    ServerKind("haskell", (".hs",), ("haskell-language-server-wrapper", "--lsp")),
    ServerKind("ocaml", (".ml", ".mli"), ("ocamllsp",)),
    ServerKind("dart", (".dart",), ("dart", "language-server")),
    ServerKind("elixir", (".ex", ".exs"), ("elixir-ls",)),
    ServerKind("php", (".php",), ("phpactor", "language-server")),
)
"""The servers calu looks for by itself. A language with several entries is tried in their
order (`find_server`)."""

CHECKED_LANGUAGES: Mapping[str, str] = {
    "typescript": "TypeScript and JavaScript",
    "python": "Python",
    "rust": "Rust",
    "kotlin": "Kotlin",
    "java": "Java",
    "csharp": "C#",
    "cpp": "C and C++",
}
"""The languages whose server calu uses where it is installed (requirement 109, rule 8), by
their protocol id, with the name a person reads. `calu doctor` and the start-up warnings
name each of them that a project has files of and no server for."""


def kinds_for(path: str, configured: Mapping[str, Sequence[str]]) -> tuple[ServerKind, ...]:
    """List the language servers that can read a file, the preferred one first.

    Args:
        path: The file's name or path.
        configured: `honesty.language_servers`: file ending (".rs") -> command line. An
            entry replaces the command of a known language, or names the server of a
            language `KNOWN` does not list. An empty command switches the language's server
            off.

    Returns:
        Without an entry that fits: the known servers of the file's language, in the order
        of `KNOWN`. With one: that server alone, or nothing if its command is empty. A
        configured entry is not looked for in the project (`project_bins` is empty) and
        needs nothing (`needs` is ""): its command is used as written. For a known language
        it keeps the language's readiness rule and options. They come from the known server
        with the same program name, or else from the language's first entry.
    """
    known = tuple(kind for kind in KNOWN if path.endswith(kind.suffixes))
    for ending, command in configured.items():
        if not ending or not path.endswith(ending):
            continue
        if not command:
            return ()
        if known:
            program = Path(command[0]).name
            like = next((kind for kind in known if kind.command[0] == program), known[0])
            return (
                ServerKind(
                    like.language,
                    like.suffixes,
                    tuple(command),
                    (),
                    like.ready_log,
                    like.ready_rule,
                    like.init_options,
                ),
            )
        return (ServerKind(ending.lstrip("."), (ending,), tuple(command)),)
    return known


def kind_for(path: str, configured: Mapping[str, Sequence[str]]) -> ServerKind | None:
    """Find the language server for a file.

    Args:
        path: The file's name or path.
        configured: As `kinds_for`.

    Returns:
        The first server of `kinds_for`; None if there is none.
    """
    return next(iter(kinds_for(path, configured)), None)


_nested: dict[tuple[Path, tuple[str, ...]], tuple[float, tuple[Path, ...]]] = {}
"""Per checkout root and folder names: when `nested_tool_folders` looked, and what it found."""


def forget_nested() -> None:
    """Forget the package folders `nested_tool_folders` remembers, for tests."""
    _nested.clear()


def nested_tool_folders(root: Path, bins: Sequence[str]) -> tuple[Path, ...]:
    """Find the tool folders of the packages inside a checkout.

    A repository often holds packages below its root, each with its own tools:
    `extensions/vscode/node_modules/.bin`. The search goes `NESTED_DEPTH` levels down and
    reads at most `NESTED_DIRECTORIES` directories. It does not enter a hidden directory, a
    `node_modules` directory, a symbolic link or another checkout (a directory with its own
    `.git`). A package folder that git ignores is left out.

    Side effects: reads directories; runs `git check-ignore` once if a folder was found. The
    answer is remembered for `NESTED_TTL_S`.

    Args:
        root: The checkout's root.
        bins: The folder names to look for, relative to a package (`ServerKind.project_bins`).

    Returns:
        The tool folders that exist, without the root's own, the ones nearer to the root
        first.
    """
    key = (root, tuple(bins))
    kept = _nested.get(key)
    now = time.monotonic()
    if kept is not None and now - kept[0] < NESTED_TTL_S:
        return kept[1]
    packages: list[Path] = []
    level, read = [root], 0
    for _depth in range(NESTED_DEPTH):
        below: list[Path] = []
        for directory in level:
            if read >= NESTED_DIRECTORIES:
                break
            read += 1
            try:
                with os.scandir(directory) as entries:
                    names = sorted(
                        entry.name
                        for entry in entries
                        if entry.is_dir(follow_symlinks=False)
                        and not entry.name.startswith(".")
                        and entry.name != "node_modules"
                    )
            except OSError:
                continue
            for name in names:
                package = directory / name
                if (package / ".git").exists():
                    continue
                below.append(package)
                if any((package / folder).is_dir() for folder in bins):
                    packages.append(package)
        level = below
    packages = _not_ignored(root, packages)
    found = tuple(
        package / folder for package in packages for folder in bins if (package / folder).is_dir()
    )
    _nested[key] = (now, found)
    return found


def _not_ignored(root: Path, packages: list[Path]) -> list[Path]:
    """Drop the directories git ignores.

    Args:
        root: The checkout's root.
        packages: Directories below it.

    Returns:
        The directories git does not ignore, in the same order; all of them if git cannot
        be asked (no repository, no git, a timeout).
    """
    if not packages:
        return packages
    names = [package.relative_to(root).as_posix() for package in packages]
    try:
        done = subprocess.run(
            ["git", "check-ignore", "-z", "--stdin"],
            cwd=root,
            input="\0".join(names).encode(),
            capture_output=True,
            timeout=GIT_TIMEOUT_S,
            check=False,
        )
    except OSError, subprocess.TimeoutExpired:
        return packages
    if done.returncode not in (0, 1):
        return packages
    ignored = set(os.fsdecode(done.stdout).split("\0"))
    return [package for package, name in zip(packages, names, strict=True) if name not in ignored]


def tool_folders(kind: ServerKind, root: Path, near: str = "") -> list[Path]:
    """List the folders of a checkout in which a server's program is looked for, in order.

    Side effects: those of `nested_tool_folders`.

    Args:
        kind: The server.
        root: The checkout's root.
        near: A file of the checkout, relative to `root`, or "": the tool folders of the
            directories above it come first, the nearest first, so that a file is read by
            the server of its own package.

    Returns:
        The folders, each once; they need not exist. Empty for a server without
        `project_bins`.
    """
    if not kind.project_bins:
        return []
    above: list[Path] = []
    if near and not Path(near).is_absolute():
        parts = Path(near).parts[:-1]
        above = [root.joinpath(*parts[:count]) for count in range(len(parts), 0, -1)]
    folders = [base / folder for base in (*above, root) for folder in kind.project_bins]
    return list(dict.fromkeys([*folders, *nested_tool_folders(root, kind.project_bins)]))


def unusable(kind: ServerKind, program: Path, root: Path) -> str:
    """Say why an installed server program cannot work for a project, if that is known.

    Two cases are known, both for TypeScript. typescript-language-server runs TypeScript's
    `tsserver.js`, which TypeScript 7 no longer ships. Measured on 2026-12-05, version 5.3.0
    next to TypeScript 7.0.2 answers `initialize` with "Could not find a valid TypeScript
    installation". And `tsc` has a language server (`--lsp`) from TypeScript 7 on only.

    Side effects: reads `package.json` files and looks for `tsserver.js`.

    Args:
        kind: The server.
        program: The program's file.
        root: The checkout's root, where the server looks for the project's TypeScript.

    Returns:
        "" if nothing speaks against the program; otherwise the reason, as a sentence
        without a full stop.
    """
    if kind.needs == "tsserver":
        real = Path(os.path.realpath(program))
        places = [root / "node_modules", *(up / "node_modules" for up in real.parents)]
        places += [up for up in real.parents if up.name == "node_modules"]
        if any((place / "typescript" / "lib" / "tsserver.js").is_file() for place in places):
            return ""
        return (
            f"{kind.command[0]} needs TypeScript's tsserver.js, which no TypeScript "
            "installation next to it or in the project has (TypeScript 7 does not ship it)"
        )
    if kind.needs == "typescript7":
        real = Path(os.path.realpath(program))
        version = ""
        for up in real.parents:
            try:
                package = json.loads((up / "package.json").read_text("utf-8"))
            except OSError, ValueError:
                continue
            if isinstance(package, dict) and package.get("name") == "typescript":
                version = str(package.get("version", ""))
            break
        major = version.split(".")[0]
        if major.isdigit() and int(major) >= 7:
            return ""
        return (
            f"{kind.command[0]} has a language server from TypeScript 7 on, and this one is "
            f"{'TypeScript ' + version if version else 'of an unknown version'}"
        )
    return ""


@dataclass(frozen=True)
class Located:
    """Where the language server of a language was found for a checkout."""

    kind: ServerKind | None
    """The server that was found; the first candidate if none was; None without candidates."""
    command: tuple[str, ...] = ()
    """The command line to start; () if no usable server is installed."""
    own: bool = False
    """True if the program is a file in a tool folder of the project, which the supervised
    agent can write; False for a program on the path."""
    skipped: tuple[str, ...] = ()
    """Why each installed program that was passed over cannot work (`unusable`)."""


def find_server(
    kinds: Sequence[ServerKind],
    root: Path,
    near: str = "",
    fallback: Path | None = None,
    project: bool = True,
) -> Located:
    """Find the program of a language's server for a checkout (the module docstring).

    Each candidate is looked for in every place before the next candidate, so the order of
    `kinds` is a preference.

    Side effects: those of `tool_folders` and `unusable`; looks on the path.

    Args:
        kinds: The candidates (`kinds_for`), the preferred one first.
        root: The checkout's root.
        near: A file of the checkout, relative to `root`, whose package's tools are
            preferred; "" for none.
        fallback: The main checkout's root if `root` is a worktree, whose tool folders are
            looked in after the worktree's own; None for the main checkout itself.
        project: False looks on the path only, not in the project's tool folders.

    Returns:
        What was found. A program that `unusable` speaks against is passed over, and the
        reason is kept in `skipped`.
    """
    skipped: list[str] = []
    for kind in kinds:
        folders: list[Path] = []
        if project:
            folders = tool_folders(kind, root, near)
            if fallback is not None and fallback != root:
                folders += [
                    folder for folder in tool_folders(kind, fallback) if folder not in folders
                ]
        for folder in folders:
            program = folder / kind.command[0]
            if not program.is_file():
                continue
            why = unusable(kind, program, root)
            if not why:
                return Located(kind, (str(program), *kind.command[1:]), True, tuple(skipped))
            skipped.append(f"{program}: {why}")
        on_path = shutil.which(kind.command[0])
        if on_path is not None:
            why = unusable(kind, Path(on_path), root)
            if not why:
                return Located(kind, kind.command, False, tuple(skipped))
            skipped.append(f"{on_path}: {why}")
    return Located(kinds[0] if kinds else None, (), False, tuple(dict.fromkeys(skipped)))


def locate(
    kind: ServerKind, root: Path, near: str = "", fallback: Path | None = None
) -> tuple[tuple[str, ...], bool]:
    """Find the program of one language server for a checkout.

    Args:
        kind: The server.
        root: The checkout's root.
        near: As `find_server`.
        fallback: As `find_server`.

    Returns:
        (command line, own):

        - (the command line with the program's path, True) if the program is a file in one
          of the project's own tool folders;
        - (the command line as it is, False) if the program is on the path;
        - ((), False) if it is not installed or cannot work (`unusable`).
    """
    found = find_server((kind,), root, near, fallback)
    return found.command, found.own


def project_languages(root: Path) -> dict[str, int]:
    """Count the files a project has of each language of `CHECKED_LANGUAGES`.

    Side effects: runs `git ls-files` in the directory (tracked and untracked files, not
    what git ignores).

    Args:
        root: The project directory.

    Returns:
        Language id -> number of files, for the languages with at least one file. Empty if
        git cannot list the files (no repository, no git, a timeout).
    """
    suffixes: dict[str, str] = {}
    for kind in KNOWN:
        if kind.language in CHECKED_LANGUAGES:
            for suffix in kind.suffixes:
                suffixes[suffix] = kind.language
    counts: dict[str, int] = {}
    for name in _project_files(root):
        language = suffixes.get(os.path.splitext(name)[1])
        if language is not None:
            counts[language] = counts.get(language, 0) + 1
    return counts


def _project_files(root: Path) -> list[str]:
    """List the files of a project that git does not ignore.

    Side effects: runs `git ls-files` in the directory, for at most `GIT_TIMEOUT_S`.

    Args:
        root: The project directory.

    Returns:
        The tracked and the untracked files that git does not ignore, relative to `root`.
        Empty if git cannot list them (no repository, no git, a timeout).
    """
    try:
        done = subprocess.run(
            ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
            cwd=root,
            capture_output=True,
            timeout=GIT_TIMEOUT_S,
            check=False,
        )
    except OSError, subprocess.TimeoutExpired:
        return []
    if done.returncode != 0:
        return []
    return [name for name in os.fsdecode(done.stdout).split("\0") if name]


def largest_files(root: Path, limit: int = WARM_FILE_BYTES) -> dict[str, str]:
    """Name the largest source file a project has of each language in `KNOWN`.

    A session asks a language server about this file first (`NavigatorIndex.warm`): the
    first question to a server costs the most for a large file.

    Side effects: those of `_project_files`; asks the file system for the size of each
    file of a known language.

    Args:
        root: The project directory.
        limit: The size in bytes above which a file is passed over. A larger file is
            usually generated or data.

    Returns:
        Language id -> the path, relative to `root`, of its largest file of at most
        `limit` bytes. A language without such a file has no entry. Of two files of one
        size the one whose path sorts first is named. The entries are in the order of the
        number of files of each language, the language with the most files first.
    """
    suffixes = {suffix: kind.language for kind in KNOWN for suffix in kind.suffixes}
    best: dict[str, tuple[int, str]] = {}
    counts: dict[str, int] = {}
    for name in sorted(_project_files(root)):
        language = suffixes.get(os.path.splitext(name)[1])
        if language is None:
            continue
        counts[language] = counts.get(language, 0) + 1
        try:
            size = (root / name).stat().st_size
        except OSError:
            continue
        if size <= limit and size > best.get(language, (-1, ""))[0]:
            best[language] = (size, name)
    order = sorted(best, key=lambda language: (-counts[language], language))
    return {language: best[language][1] for language in order}


def missing_servers(
    root: Path, configured: Mapping[str, Sequence[str]] | None = None
) -> list[tuple[str, int, Located]]:
    """Name the languages a project has files of and no usable language server for.

    Side effects: those of `project_languages` and `find_server`.

    Args:
        root: The project directory.
        configured: `honesty.language_servers`; None for no setting. A language whose
            ending has a configured command counts as served, also an empty one: the user
            decided.

    Returns:
        (language id, number of files, what `find_server` found) per language of
        `CHECKED_LANGUAGES` with files and no command to start, the language with the most
        files first.
    """
    table = configured or {}
    missing: list[tuple[str, int, Located]] = []
    counts = project_languages(root)
    for language, count in sorted(counts.items(), key=lambda item: (-item[1], item[0])):
        kinds = tuple(kind for kind in KNOWN if kind.language == language)
        if any(ending and ending in kinds[0].suffixes for ending in table):
            continue
        found = find_server(kinds, root)
        if not found.command:
            missing.append((language, count, found))
    return missing
