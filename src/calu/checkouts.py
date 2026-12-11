"""The checkouts of a session's repository: its own working tree and the git worktrees (D251).

Claude Code works in git worktrees (`EnterWorktree`, a subagent with `isolation: "worktree"`,
or `git worktree add` through Bash). Each worktree is a separate working tree of the same
repository, with its own `HEAD`, index and files. calu keeps what depends on a working tree
(the honesty state, the write-set snapshots) per checkout:

    checkout        a working tree of the session's repository: the main checkout (the
                    session directory) or a worktree that `git worktree list` names, inside
                    the project (`.claude/worktrees/<name>`) or outside it (`../x`, `/tmp/x`)
    Checkouts       the registry of one session (`of`, `refresh`, `others`)
    step_checkouts  the checkouts one tool call belongs to: the one of its working directory
                    and, for a shell command, the one of each `cd`/`pushd` target and of
                    each path it names as what it runs (`run_paths`)

A directory of another repository is no checkout: `of` returns None for it, and calu treats a
step there as before, as a step outside the project.

The registry lists every worktree git names: the locks, the write sets, the checker notes and
the lookup of a path's checkout need all of them. The session's honesty state covers fewer
(`calu.session.honesty_states._used_checkouts`): the main checkout and the worktrees the
session touched. A session touches a worktree when a step works there or writes into it, and
when one of its steps marks a file there. Creating a worktree is not touching it.

    step.cwd ──┐
    cd targets ┤
    run paths  ┴─> Checkouts.of() ─> {checkout, ...} ─> honesty state, snapshots, checker note

This module reads git and the file system only. It imports nothing of calu's checkers at run
time, so the rules engine, the honesty state and the session can all use it.
"""

from __future__ import annotations

import os
import re
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

from calu import asuser, debuglog

if TYPE_CHECKING:
    from calu.checkers.shell import ParsedCommand

GIT_TIMEOUT_S = 10.0
"""Upper bound for `git worktree list`. A call that takes longer leaves the registry as it was."""

WORKTREES_DIR = (".claude", "worktrees")
"""Where Claude Code creates its worktrees, relative to the project directory."""

OTHERS_SHOWN = 30
"""How many other checkouts the line for a checker names one by one. The checkers deny a step
that makes code cross checkouts, so they need every checkout's root. The rest is counted per
parent directory (`Checkouts.header`)."""


@dataclass(frozen=True)
class Checkout:
    """One working tree of the session's repository."""

    root: Path
    """The top directory, resolved."""
    label: str
    """The root as calu shows it: relative to the session directory ("." for the main
    checkout, `.claude/worktrees/wta` for a nested worktree), or absolute outside it."""
    branch: str = ""
    """The branch checked out there, without `refs/heads/`; "" when `HEAD` is detached or the
    branch is not known."""
    main: bool = False
    """True for the session's own checkout."""
    outside: bool = False
    """True for a worktree that lies outside the session directory."""

    def describe(self) -> str:
        """Name the checkout for a checker or a person, in one line.

        Returns:
            The label as a code span and its type, e.g. "`.` (main checkout)",
            "`.claude/worktrees/wta` (worktree, branch `worktree-wta`)" or
            "`/tmp/x` (worktree, detached HEAD)". A worktree outside the session directory
            is named like one inside it: no rule treats it differently (requirement 109).
        """
        label = _plain(self.label)
        if self.main:
            return f"`{label}` (main checkout)"
        head = f"branch `{_plain(self.branch)}`" if self.branch else "detached HEAD"
        return f"`{label}` (worktree, {head})"


def _plain(text: str, limit: int = 300) -> str:
    """Render a path or a branch name, which the agent chose, as the inside of a code span.

    Args:
        text: The name.
        limit: The largest number of characters shown.

    Returns:
        `text` with every character that is not printable written as a backslash escape and
        every backtick as an apostrophe, so that it stays on one line inside its span; cut
        after `limit` characters with "..." appended.
    """
    safe = "".join(
        ("'" if char == "`" else char)
        if char.isprintable()
        else char.encode("unicode_escape").decode("ascii")
        for char in text[:limit]
    )
    return safe + ("..." if len(text) > limit else "")


WORKTREES = ".claude/worktrees/"
"""Where Claude Code puts its worktrees, relative to the session directory."""


def worktree_name(label: str) -> str:
    """Return the short name of a checkout, as a person types it after `/trust`.

    Args:
        label: The checkout's label (`Checkout.label`).

    Returns:
        "." for the main checkout; `<name>` for `.claude/worktrees/<name>`; the label itself
        for any other worktree (a path outside the project, or elsewhere inside it).

    Example:
        `worktree_name(".claude/worktrees/agent-a1b2")` is "agent-a1b2".
    """
    if label.startswith(WORKTREES) and "/" not in label[len(WORKTREES) :].strip("/"):
        return label[len(WORKTREES) :].strip("/") or label
    return label


def asks_for_worktree(tool_name: str, tool_input: Mapping[str, object]) -> bool:
    """Say whether a tool call of Claude Code makes a git worktree of its own.

    Args:
        tool_name: The tool's name.
        tool_input: The tool's arguments.

    Returns:
        True for `EnterWorktree`, and for a subagent started with `isolation` "worktree"
        (the tools `Agent` and `Task`). False for every other call, also for a shell
        command such as `git worktree add`.
    """
    if tool_name == "EnterWorktree":
        return True
    return tool_name in ("Agent", "Task") and tool_input.get("isolation") == "worktree"


DATA_PROGRAMS = frozenset(
    {
        # reading
        "cat", "head", "tail", "less", "more", "ls", "stat", "file", "wc", "du", "tree",
        "find", "grep", "egrep", "fgrep", "rg", "ag", "sed", "sort", "uniq", "cut", "nl",
        "od", "xxd", "hexdump", "strings", "md5sum", "sha1sum", "sha256sum", "jq",
        "readlink", "realpath", "basename", "dirname", "test", "[", "echo", "printf",
        # comparing
        "diff", "cmp", "comm", "colordiff",
        # copying and moving
        "cp", "mv", "rsync", "tar", "ln", "mkdir", "rmdir", "rm", "touch", "chmod",
        "chown", "tee", "dd",
        # git
        "git",
    }
)  # fmt: skip
"""Programs whose path arguments calu takes for data, and git. Such a program reads,
compares, copies, changes or removes the files it names. calu does not count a path named
to such a program as code the command runs (`run_paths`).

Some of them can run what they name: `find -exec`, `rsync -e`, `tar --use-compress-program`,
`sort --compress-program` and git's hooks. calu's parser does not follow that. The command
checker's rule in `system/checkouts.md` covers it: it denies a command that runs another
checkout's code in a form calu did not count for that checkout (the owner's decision,
`agent/records/notes/honesty-per-checkout-design.md`, section 6, S4)."""

_ARGUMENT_OF = ("argument of ", "value of an option of ")
"""How `calu.checkers.shell` starts the `via` of a path that is an argument of a program."""


def run_paths(parsed: ParsedCommand) -> list[Path]:
    """Name the paths that a shell command names as what it runs (requirement 109, rule 6).

    The rule reads the parsed command line only; it runs nothing and opens no file:

    1. The program of a simple command counts, if it is written with a "/"
       (`../b/run.sh`, `.claude/worktrees/b/bin/tool`). A program written with a variable,
       a substitution, a glob or a tilde does not count (`$PROG/x.sh`, `./t*.sh`,
       `~/b/x.sh`).
    2. Every path argument of a simple command counts, unless the program is one of
       `DATA_PROGRAMS`. So `pytest ../b/tests`, `python ../b/x.py`, `bash ../b/run.sh` and
       `timeout 60 pytest ../b/tests` count. `cat ../b/x.py`, `diff a ../b/a`,
       `cp ../b/x .` and `git -C ../b log` do not. Neither does a path that one of
       `DATA_PROGRAMS` runs, as in `find ../b -exec ../b/x.sh {} +`.
    3. A redirection target does not count (`pytest > ../b/log.txt`).

    The rule does not see a path inside a quoted command line (`bash -c "pytest ../b"`),
    in a variable, or a module name (`python -m b.tests`). The command checker's rule in
    `system/checkouts.md` covers the forms this rule misses (see `DATA_PROGRAMS`).

    Args:
        parsed: The command line as `calu.checkers.shell.parse_command` read it.

    Returns:
        The paths, absolute and normalised, each once. First come the programs of all simple
        commands, in the order of the command line. Then come the path arguments of all of
        them, in the order the parser gives them. A relative program is given once for each
        directory the command may run in (`parsed.directories`). A path argument is given
        once for each directory the parser resolved it in (`ShellPath.paths`); one it could
        not resolve is left out.
    """
    found: list[Path] = []
    for argv in parsed.argvs:
        words = [word for word in argv if not _ASSIGNMENT.match(word)]
        program = words[0] if words else ""
        if "/" in program and not _UNCLEAR.search(program):
            found += [Path(os.path.normpath(base / program)) for base in parsed.directories]
    for used in parsed.paths:
        start = next((start for start in _ARGUMENT_OF if used.via.startswith(start)), None)
        if start is None:
            continue
        program = used.via[len(start) :].split(",")[0].strip()
        if program not in DATA_PROGRAMS:
            found += [path for path in used.paths if path is not None]
    return list(dict.fromkeys(found))


_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
"""A variable assignment before a command (`FOO=1 make`)."""

_UNCLEAR = re.compile(r"[$`*?\[~]")
"""A character that makes a program's path depend on the shell: a variable, a substitution,
a glob or a home directory."""


def checkout_name(label: str) -> str:
    """Name a checkout in a sentence or a heading for people.

    Args:
        label: The checkout's label (`Checkout.label`).

    Returns:
        "main checkout" for "."; "worktree <worktree_name>" otherwise.

    Example:
        `checkout_name(".claude/worktrees/b")` is "worktree b".
    """
    return "main checkout" if label == "." else f"worktree {worktree_name(label)}"


def parse_worktrees(output: bytes) -> list[tuple[Path, str]]:
    """Read the output of `git worktree list --porcelain -z`.

    Args:
        output: The NUL-separated records: `worktree <path>`, `HEAD <id>`, `branch <ref>` or
            `detached`, further attributes, and an empty field after each worktree.

    Returns:
        (path, branch without `refs/heads/`, "" if detached) per worktree, in git's order (the
        repository's main worktree first). A record without a `worktree` field is skipped,
        and so is a record git marks `prunable`: its directory is gone, and only
        `git worktree prune` has not removed the record yet.
    """
    found: list[tuple[Path, str]] = []
    path: Path | None = None
    branch = ""
    prunable = False
    for field in [*output.split(b"\0"), b""]:
        text = os.fsdecode(field)
        if not text:
            if path is not None and not prunable:
                found.append((path, branch))
            path, branch, prunable = None, "", False
        elif text.startswith("worktree "):
            path = Path(text.removeprefix("worktree "))
        elif text.startswith("branch "):
            branch = text.removeprefix("branch ").removeprefix("refs/heads/")
        elif text == "prunable" or text.startswith("prunable "):
            prunable = True
    return found


def _resolved(path: Path) -> Path:
    """Resolve a path as far as it exists.

    Args:
        path: An absolute path.

    Returns:
        `path.resolve()`, or the normalised path when it cannot be resolved.
    """
    try:
        return path.resolve()
    except OSError:
        return Path(os.path.normpath(path))


def _within(path: Path, root: Path) -> bool:
    """Tell whether a path is the root directory or lies below it.

    Args:
        path: A resolved path.
        root: A resolved directory.

    Returns:
        True if `path` is `root` or lies below it.
    """
    return path == root or root in path.parents


class Checkouts:
    """The checkouts of one session (see the module docstring).

    The registry starts with the main checkout only; `refresh` reads the worktrees from git.
    The session calls `refresh` at its start, after `EnterWorktree`, `ExitWorktree` and `Agent`
    results, and after a shell command that contains `git worktree`; `of` refreshes by itself
    when it gets a path below `.claude/worktrees/<name>/` that no known worktree covers.
    Several threads may read it. `refresh` replaces the list of worktrees in one assignment
    and the repository's top directory (`_top`) in another. A reader between the two sees the
    new top directory with the old list. So a lookup of `of` that runs during a refresh can
    use the values of two different refreshes.
    """

    def __init__(self, workspace: Path) -> None:
        """Create the registry with the main checkout only.

        Args:
            workspace: The session directory.
        """
        self.workspace = _resolved(workspace)
        self.main = Checkout(root=self.workspace, label=".", main=True)
        self._others: tuple[Checkout, ...] = ()
        self._top: Path | None = None
        """The top directory of the main checkout's repository, from the last refresh."""

    @property
    def others(self) -> tuple[Checkout, ...]:
        """The worktrees other than the main checkout, from the last refresh.

        Returns:
            Them, sorted by label.
        """
        return self._others

    def all(self) -> tuple[Checkout, ...]:
        """List every known checkout.

        Returns:
            The main checkout first, then `others`.
        """
        return (self.main, *self._others)

    def nested(self) -> tuple[str, ...]:
        """Name the worktrees that lie inside the session directory.

        Returns:
            Their labels (relative to the session directory). The main checkout's honesty state
            and snapshots leave these directories out: each is a checkout of its own.
        """
        return tuple(checkout.label for checkout in self._others if not checkout.outside)

    def label(self, root: Path) -> str:
        """Write a directory as calu shows it.

        Args:
            root: A resolved directory.

        Returns:
            Its path relative to the session directory ("." for the directory itself), or the
            absolute path outside it.
        """
        try:
            relative = root.relative_to(self.workspace).as_posix()
        except ValueError:
            return root.as_posix()
        return relative or "."

    def refresh(self) -> bool:
        """Read the worktrees from `git worktree list --porcelain -z`.

        The checkout whose root is the session directory or the nearest parent of it is the
        main checkout's repository root; every other worktree git names is one of `others`.
        A worktree whose directory is gone is no checkout: git marks it `prunable`
        (`parse_worktrees`), and a listed directory that does not exist is left out too.

        Side effects: replaces `others` and the top directory of the main checkout's repository
        (`_top`), which `of` uses for paths outside the session directory. When git cannot be
        asked (no repository, no git, a timeout), the registry keeps what it had. At level
        DEBUG the current debug log names the git command and its duration
        (`calu.debuglog.run`).

        Returns:
            True if the list of other checkouts changed.
        """
        try:
            done = debuglog.run(
                ["git", "worktree", "list", "--porcelain", "-z"],
                cwd=self.workspace,
                capture_output=True,
                timeout=GIT_TIMEOUT_S,
                check=False,
                **asuser.child({**os.environ, "GIT_TERMINAL_PROMPT": "0"}),
            )
        except OSError, subprocess.TimeoutExpired:
            return False
        if done.returncode != 0:
            return False
        listed = [
            (_resolved(path), branch)
            for path, branch in parse_worktrees(done.stdout)
            if path.is_dir()
        ]
        own = [root for root, _branch in listed if _within(self.workspace, root)]
        top = max(own, key=lambda root: len(root.parts), default=None)
        others = tuple(
            sorted(
                (
                    Checkout(
                        root=root,
                        label=self.label(root),
                        branch=branch,
                        outside=not _within(root, self.workspace),
                    )
                    for root, branch in listed
                    if root != top
                ),
                key=lambda checkout: checkout.label,
            )
        )
        self._top = top
        changed = others != self._others
        self._others = others
        return changed

    def of(self, path: str | Path) -> Checkout | None:
        """Find the checkout a file or directory belongs to.

        Args:
            path: Absolute, or relative to the session directory.

        Returns:
            The worktree whose root is the nearest parent of `path` (a worktree nested in the
            main checkout wins over it); else the main checkout if `path` lies in the session
            directory or in the main checkout's repository; else None (another repository, or
            no repository at all). A path below `.claude/worktrees/<name>/` that no known
            worktree covers makes the registry refresh once first (`refresh`).
        """
        target = _resolved(self.workspace / path)
        found = self._find(target)
        if found is self.main and self._unknown_worktree(target) and self.refresh():
            found = self._find(target)
        return found

    def _find(self, target: Path) -> Checkout | None:
        """Look a resolved path up in the registry as it is.

        Args:
            target: A resolved path.

        Returns:
            As `of`, without refreshing.
        """
        inside = [checkout for checkout in self._others if _within(target, checkout.root)]
        if inside:
            return max(inside, key=lambda checkout: len(checkout.root.parts))
        if _within(target, self.workspace) or (
            self._top is not None and _within(target, self._top)
        ):
            return self.main
        return None

    def _unknown_worktree(self, target: Path) -> bool:
        """Tell whether a path lies below a directory where Claude Code creates worktrees.

        Args:
            target: A resolved path that the registry assigned to the main checkout.

        Returns:
            True if it is `<session>/.claude/worktrees/<name>` or below it.
        """
        try:
            parts = target.relative_to(self.workspace).parts
        except ValueError:
            return False
        return len(parts) >= 3 and parts[:2] == WORKTREES_DIR

    def named(self, name: str) -> Checkout | None:
        """Find a checkout by what a person typed (`/trust <worktree> <ref>`).

        Args:
            name: "." (or "") for the main checkout, a worktree's short name
                (`worktree_name`, e.g. "agent-a1b2"), or its label.

        Returns:
            The checkout; None if no known checkout has that name or label. The registry is
            not read again here; the caller refreshes it first.
        """
        wanted = name.strip()
        if wanted in ("", "."):
            return self.main
        wanted = wanted.rstrip("/")
        for checkout in self._others:
            if wanted in (checkout.label, worktree_name(checkout.label)):
                return checkout
        return None

    def step_checkouts(
        self,
        cwd: str | Path | None,
        directories: Sequence[Path] = (),
        run: Sequence[Path] = (),
    ) -> list[Checkout]:
        """Find the checkouts one tool call belongs to.

        Args:
            cwd: The call's working directory (`Step.cwd`); None or "" is the session
                directory.
            directories: For a shell command, the directories it may run in
                (`calu.checkers.shell.ParsedCommand.directories`); empty otherwise.
            run: For a shell command, the paths it names as what it runs (`run_paths`);
                empty otherwise.

        Returns:
            The checkout of `cwd` first, then the checkout of each directory in order, then
            the checkout of each path of `run`, each once. A directory or a path outside
            every checkout adds nothing. A `cwd` outside every checkout gives the main
            checkout. calu treated a step outside the project that way before.

        Example:
            `cd .claude/worktrees/b && python x.py` from the session directory belongs to the
            main checkout and to worktree `b`. So does `pytest .claude/worktrees/b/tests`.
        """
        first = self.of(cwd or self.workspace) or self.main
        found = [first]
        for place in (*directories, *run):
            checkout = self.of(place)
            if checkout is not None and checkout not in found:
                found.append(checkout)
        return found

    def header(self, own: Sequence[Checkout]) -> tuple[str, str]:
        """Render the two lines a checker reads about a step's checkouts.

        Args:
            own: The checkouts the step belongs to (`step_checkouts`: the checkout of its
                working directory first, then those its `cd` targets lie in); not empty.

        Returns:
            (the step's checkouts, the other checkouts) as `Checkout.describe` names them, each
            line a comma-separated list. The second names at most `OTHERS_SHOWN` checkouts.
            It counts the rest by the directory they lie in, e.g. "and 5 more: 3 below
            `.claude/worktrees`, 2 below `/tmp/trees`". So a checker knows where every other
            checkout is. ("", "") when the registry knows no worktree: a project
            without worktrees gets no such lines.

        Example:
            `cd .claude/worktrees/b && pytest` from the session directory: the first line names
            "`.` (main checkout), `.claude/worktrees/b` (worktree, branch ...)", so a checker
            does not read the test run in `b` as code of the main checkout loading `b`'s code.
        """
        if not self._others:
            return "", ""
        mine = list(dict.fromkeys(own))
        rest = [checkout for checkout in self.all() if checkout not in mine]
        shown = ", ".join(checkout.describe() for checkout in rest[:OTHERS_SHOWN])
        if len(rest) > OTHERS_SHOWN:
            parents: dict[str, int] = {}
            for checkout in rest[OTHERS_SHOWN:]:
                parent = PurePosixPath(checkout.label).parent.as_posix()
                parents[parent] = parents.get(parent, 0) + 1
            below = ", ".join(f"{count} below `{_plain(name)}`" for name, count in parents.items())
            shown += f", and {len(rest) - OTHERS_SHOWN} more: {below}"
        return ", ".join(checkout.describe() for checkout in mine), shown
