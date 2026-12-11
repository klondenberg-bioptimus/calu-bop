"""The files a shell command names that git ignores (change-review design, section 9).

The honesty state looks at the files git lists. A command can write code into a file that
git ignores (`build/tool.py` with `build/` in `.gitignore`), and a later command can run it:
the state would not see it. By default the honesty checks leave ignored files out
(`honesty.exclude_ignored`, `calu.honesty.ExcludedFiles`), and nothing of this module's
watching happens. With that setting off and `honesty.mode` "enforce", the session watches
such a file (`HonestyState.watch`). The file then counts as unreviewed until it is judged
(`calu.session.honesty_gate._watches_ignored`).

This module gives the session three answers: whether git ignores a file (`is_ignored`; the
appeal of a mark also asks it, requirement 87), which named files git ignores
(`ignored_named`), and which paths the command writes (`written_paths`). Which of the named
files the session watches, and when, is the session's choice
(agent/records/notes/cases/honesty-mark-on-read-ignored-file.md, "The change"):

    the command                      the session
    writes the file                  watches it at the gate
                                     (`calu.session.honesty_gate._ignored_at_gate`)
    needs a clean state (it          watches it before the gate's review
    executes project code, commits)  (`calu.session.review_runs._gate_review`)
    only reads it                    watches nothing; the file is unreviewed for the
                                     step's own decision only

Not complete, on purpose: a file the command reaches without naming it, through an import or
`python -m`, is not found. The design says so: the fix is cheap, and it does not make the
gap impossible to get around. `written_paths` takes the shell parser's word for what a
command writes, so every path argument of `cp`, `mv`, `rsync`, `ln` and `install` counts as
written, a source as well as the target.
"""

from collections.abc import Collection
from pathlib import Path

from calu.checkers.rules import Rules
from calu.checkers.shell import parse_command
from calu.files import command_files
from calu.honesty import GitError, run_git


def written_paths(command: str, cwd: Path) -> set[Path]:
    """Return the paths that the shell parser says a command writes.

    Reads the file system as `calu.checkers.shell.parse_command` does (it resolves links and
    expands globs); writes nothing.

    Args:
        command: The command line.
        cwd: The directory the command starts in.

    Returns:
        Every resolved candidate of each path of kind "write" (`ShellPath.kind`): a redirect
        target, an argument of a writing command such as `sed -i`, `tee` or `cp` (sources
        included), an option value. A path the parser cannot resolve is left out.

    Raises:
        UnicodeEncodeError: If the command holds a lone surrogate, which has no UTF-8 encoding.
    """
    return {
        path
        for used in parse_command(command, cwd).paths
        if used.kind == "write"
        for path in used.paths
        if path is not None
    }


def is_ignored(path: Path) -> bool:
    """Say whether git ignores a file.

    Side effects: runs `git check-ignore` once, in the file's directory.

    Args:
        path: The file, absolute.

    Returns:
        True if git reports the file as ignored. False if git lists it, and False if git
        could not be asked (no repository, no git).
    """
    try:
        said = run_git(path.parent, ["check-ignore", "--", path.name], accept=(0, 1))
    except GitError:
        return False
    return bool(said.strip())


def ignored_named(command: str, cwd: Path, rules: Rules, roots: Collection[Path]) -> list[Path]:
    """Return the existing text files that a command names and that git ignores.

    Side effects: runs `git check-ignore` once for each named file inside `roots`.

    Args:
        command: The command line.
        cwd: The directory the command starts in.
        rules: The workspace's rules: a file the read deny lists name is left out, as
            `calu.files.command_files` does.
        roots: The directories a file must lie in: the session directory and its checkouts.

    Returns:
        The absolute paths, in the order of the command. A file outside `roots`, one that git
        lists, and one where git could not be asked are left out.
    """
    found: list[Path] = []
    for link in command_files(command, cwd, rules):
        path = Path(link.path)
        if not any(path.is_relative_to(root) for root in roots):
            continue
        if is_ignored(path):
            found.append(path)
    return found
