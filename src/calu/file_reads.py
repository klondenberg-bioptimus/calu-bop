"""Which files and lines a tool call reads, for the spectator mode (requirement 110).

The `Read` tool names its file and lines itself. For a shell command, `reads_of` takes the
simple commands of `calu.checkers.shell.parse_command` in their order, follows `cd`, and
reads the usual commands that print a file or a part of it by heuristics, not by a full
model of each program:

| Command | Lines |
|---|---|
| `sed -n 'A,Bp' F`, `sed -n Ap F`, `'A,+Np'`, `'A,$p'` | A to B (A; A to A+N; to the end) |
| `head -n N F`, `head -N F` | 1 to N (10 without a number) |
| `tail -n N F`, `tail -N F`, `tail -n +A F` | the last N (from A to the end) |
| `awk 'NR>=A && NR<=B' F`, `awk 'NR==A' F`, `awk 'NR>A'` | A to B |
| `bat -r A:B F` (`batcat`, `--line-range`) | A to B |
| `cat F`, `nl F`, `less F`, `more F`, `bat F` | the whole file |

A command of the table without a file of its own (`cat F | sed -n 5,9p`) narrows the read
before it in the same command line. A path counts only if it names an existing file; a
`sed` with `-i` writes and reads nothing here. No model, no import from calu but the shell
parser.
"""

import re
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from calu.checkers.shell import parse_command

MAX_READS = 8
"""Most reads `reads_of` gives for one tool call; the rest are left out."""

TAIL_COUNT_LIMIT = 50_000_000
"""Largest file in bytes whose lines `tail` reads are counted for; a larger one is shown
from its start."""

READ_TOOL_LIMIT = 2000
"""Lines the `Read` tool reads when its call names no `limit`."""

WHOLE_FILE = frozenset({"cat", "nl", "less", "more", "bat", "batcat"})
"""Commands that print every line of the files they name."""

_SED_RANGE = re.compile(r"^\s*(\d+)\s*(?:,\s*(\d+|\$|\+\d+))?\s*p\b")
_AWK_RANGE = re.compile(r"NR\s*(==|>=|>)\s*(\d+)(?:\s*&&\s*NR\s*(<=|<)\s*(\d+))?")
_BAT_RANGE = re.compile(r"^(\d*):(\d*)$")
_COUNT = re.compile(r"^-?(\d+)$")


@dataclass(frozen=True)
class ReadRange:
    """One file a tool call read, and which of its lines."""

    path: Path
    """The file, absolute."""
    start_line: int = 1
    """First line read, 1-based."""
    end_line: int | None = None
    """Last line read, inclusive; None for "to the end of the file"."""


def reads_of(tool_name: str, tool_input: dict[str, Any], cwd: Path) -> list[ReadRange]:
    """Say which files and lines a tool call reads.

    Side effects: looks at the file system (whether a path is a file; for `tail`, the
    file's lines are counted). Never raises for odd input: what it cannot read gives no
    entry.

    Args:
        tool_name: The tool, e.g. "Read" or "Bash".
        tool_input: The call's input as Claude sent it.
        cwd: The directory a relative path resolves against, where the command starts.

    Returns:
        At most `MAX_READS` reads, in the order of the command line, without repeats; empty
        for another tool, a call that reads no existing file, or a command line that cannot
        be parsed.
    """
    if tool_name == "Read":
        return _read_tool(tool_input, cwd)
    if tool_name != "Bash":
        return []
    command = tool_input.get("command")
    if not isinstance(command, str) or not command.strip():
        return []
    try:
        argvs = parse_command(command, cwd).argvs
    except UnicodeEncodeError, ValueError:
        return []
    found: list[ReadRange] = []
    here = cwd
    for argv in argvs:
        if not argv:
            continue
        name = Path(argv[0]).name
        if name in ("cd", "pushd"):
            here = _changed_directory(here, argv[1:], cwd)
            continue
        found = _with_command(found, name, argv[1:], here)
    unique = list(dict.fromkeys(found))
    return unique[:MAX_READS]


def _read_tool(tool_input: dict[str, Any], cwd: Path) -> list[ReadRange]:
    """Give the read of a `Read` tool call.

    Args:
        tool_input: The call's input: `file_path`, and optionally `offset` (first line,
            1-based) and `limit` (number of lines).
        cwd: The directory a relative `file_path` resolves against.

    Returns:
        One read, or none when the path is no existing file.
    """
    raw = tool_input.get("file_path")
    if not isinstance(raw, str) or not raw:
        return []
    path = _existing_file(raw, cwd)
    if path is None:
        return []
    offset = tool_input.get("offset")
    limit = tool_input.get("limit")
    start = offset if isinstance(offset, int) and offset >= 1 else 1
    count = limit if isinstance(limit, int) and limit >= 1 else READ_TOOL_LIMIT
    return [ReadRange(path, start, start + count - 1)]


def _changed_directory(here: Path, arguments: Sequence[str], start: Path) -> Path:
    """Follow a `cd` or `pushd`.

    Args:
        here: The directory before it.
        arguments: Its arguments.
        start: The directory the command line started in, for `cd` without a directory
            that exists.

    Returns:
        The new directory; `here` when the target is not an existing directory (a
        variable, `-`, the home).
    """
    targets = [word for word in arguments if not word.startswith("-")]
    if not targets:
        return here
    target = Path(targets[0]).expanduser()
    target = target if target.is_absolute() else here / target
    return target.resolve() if target.is_dir() else here if here.is_dir() else start


def _with_command(
    found: list[ReadRange], name: str, arguments: Sequence[str], here: Path
) -> list[ReadRange]:
    """Add the reads of one simple command.

    A command of the table without a file of its own narrows the last read before it
    (`cat F | head -n 5`).

    Args:
        found: The reads of the commands before it.
        name: The program's name, without its directory.
        arguments: Its arguments.
        here: The directory it runs in.

    Returns:
        The reads with this command's.
    """
    if name == "sed":
        lines, words = _sed(arguments)
    elif name == "head":
        lines, words = _head(arguments)
    elif name == "tail":
        lines, words = _tail(arguments)
    elif name in ("awk", "gawk", "mawk"):
        lines, words = _awk(arguments)
    elif name in WHOLE_FILE:
        lines, words = _whole(arguments)
    else:
        return found
    if lines is None:
        return found
    files = [path for word in words if (path := _existing_file(word, here)) is not None]
    if not files:
        if found and words == []:
            return [*found[:-1], _narrowed(found[-1], lines)]
        return found
    return found + [_placed(path, lines) for path in files]


@dataclass(frozen=True)
class Printed:
    """What a command prints of its input: lines `first` to `last`, or its last `tail`."""

    first: int = 1
    """First line printed, 1-based."""
    last: int | None = None
    """Last line printed, inclusive; None for the end."""
    tail: int = 0
    """If above 0: only the last `tail` lines are printed, and `first` and `last` do not
    count."""


def _placed(path: Path, lines: Printed) -> ReadRange:
    """Make the read of a file from what a command prints of it.

    Args:
        path: The file.
        lines: What the command prints.

    Returns:
        The read; for the last N lines the file's lines are counted.
    """
    if lines.tail:
        total = _line_count(path)
        if total is None:
            return ReadRange(path)
        return ReadRange(path, max(1, total - lines.tail + 1), max(total, 1))
    return ReadRange(path, lines.first, lines.last)


def _narrowed(read: ReadRange, lines: Printed) -> ReadRange:
    """Narrow an earlier read by a command that reads what that one printed.

    Args:
        read: The earlier read.
        lines: What the later command prints of its input.

    Returns:
        The lines of the file the later command shows.
    """
    if lines.tail:
        return replace(_placed(read.path, lines), start_line=max(read.start_line, 1))
    start = read.start_line + lines.first - 1
    end = None if lines.last is None else read.start_line + lines.last - 1
    if read.end_line is not None:
        end = read.end_line if end is None else min(end, read.end_line)
    return ReadRange(read.path, start, end)


def _existing_file(word: str, here: Path) -> Path | None:
    """Resolve a word to an existing file.

    Args:
        word: An argument.
        here: The directory it is relative to.

    Returns:
        The file, absolute and resolved; None for an option, `-` or no existing file.
    """
    if not word or word.startswith("-"):
        return None
    try:
        path = Path(word).expanduser()
        path = path if path.is_absolute() else here / path
        return path.resolve() if path.is_file() else None
    except OSError, RuntimeError, ValueError:
        return None


def _line_count(path: Path) -> int | None:
    """Count a file's lines.

    Args:
        path: The file.

    Returns:
        The number of lines, a last line without newline included; None for a file larger
        than `TAIL_COUNT_LIMIT` or one that cannot be read.
    """
    try:
        if path.stat().st_size > TAIL_COUNT_LIMIT:
            return None
        data = path.read_bytes()
    except OSError:
        return None
    return data.count(b"\n") + (1 if data and not data.endswith(b"\n") else 0)


def _sed(arguments: Sequence[str]) -> tuple[Printed | None, list[str]]:
    """Read a `sed` command.

    Args:
        arguments: Its arguments.

    Returns:
        The lines its script prints (the whole file for a script without a line range),
        None for one with `-i`; and its file arguments.
    """
    scripts: list[str] = []
    files: list[str] = []
    quiet = False
    words = list(arguments)
    index = 0
    while index < len(words):
        word = words[index]
        if word in ("-e", "--expression") and index + 1 < len(words):
            scripts.append(words[index + 1])
            index += 2
            continue
        if word.startswith("--expression="):
            scripts.append(word.split("=", 1)[1])
        elif word in ("-n", "--quiet", "--silent"):
            quiet = True
        elif word.startswith("-i") or word.startswith("--in-place"):
            return None, []
        elif word.startswith("-") and len(word) > 1:
            if "n" in word[1:] and not word.startswith("--"):
                quiet = True
            if "i" in word[1:] and not word.startswith("--"):
                return None, []
        elif not scripts:
            scripts.append(word)
        else:
            files.append(word)
        index += 1
    for script in scripts:
        for part in script.split(";"):
            match = _SED_RANGE.match(part)
            if match:
                start = int(match.group(1))
                end = match.group(2)
                if end is None:
                    return Printed(start, start), files
                if end == "$":
                    return Printed(start), files
                if end.startswith("+"):
                    return Printed(start, start + int(end[1:])), files
                return Printed(start, max(start, int(end))), files
    return (Printed() if not quiet else None), files


def _head(arguments: Sequence[str]) -> tuple[Printed | None, list[str]]:
    """Read a `head` command.

    Args:
        arguments: Its arguments.

    Returns:
        Lines 1 to N (N = 10 without a count; the whole file for `-n -N` and `-c`); and
        its file arguments.
    """
    count, files, other = _count_and_files(arguments, "head")
    if other or (count is not None and count.startswith("-")):
        return Printed(), files
    number = 10 if count is None else int(count.lstrip("+"))
    return Printed(1, max(number, 1)), files


def _tail(arguments: Sequence[str]) -> tuple[Printed | None, list[str]]:
    """Read a `tail` command.

    Args:
        arguments: Its arguments.

    Returns:
        The last N lines (10 without a count), or from line A with `+A`; the whole file
        for `-c`; and its file arguments. `-f` follows the file, which changes nothing here.
    """
    count, files, other = _count_and_files(arguments, "tail")
    if other:
        return Printed(), files
    if count is None:
        return Printed(tail=10), files
    if count.startswith("+"):
        return Printed(max(int(count[1:]), 1)), files
    return Printed(tail=max(int(count.lstrip("-")), 1)), files


def _count_and_files(arguments: Sequence[str], name: str) -> tuple[str | None, list[str], bool]:
    """Split the arguments of `head` or `tail` into the line count and the files.

    Args:
        arguments: The arguments.
        name: "head" or "tail".

    Returns:
        The count as written (`"20"`, `"+5"`, `"-3"`) or None; the file arguments; and
        whether `-c` (bytes) was given.
    """
    count: str | None = None
    files: list[str] = []
    other = False
    words = list(arguments)
    index = 0
    while index < len(words):
        word = words[index]
        if word in ("-n", "--lines") and index + 1 < len(words):
            count = words[index + 1]
            index += 2
            continue
        if word.startswith("--lines="):
            count = word.split("=", 1)[1]
        elif word.startswith("-n") and len(word) > 2:
            count = word[2:]
        elif word in ("-c", "--bytes") or word.startswith(("-c", "--bytes")):
            other = True
            if word in ("-c", "--bytes"):
                index += 1
        elif _COUNT.match(word) and word.startswith("-"):
            count = word[1:]
        elif name == "tail" and re.match(r"^\+\d+$", word):
            count = word
        elif not word.startswith("-") or word == "-":
            files.append(word)
        index += 1
    if count is not None and not re.match(r"^[+-]?\d+$", count):
        count = None
    return count, files, other


def _awk(arguments: Sequence[str]) -> tuple[Printed | None, list[str]]:
    """Read an `awk` command whose program selects lines by `NR`.

    Args:
        arguments: Its arguments.

    Returns:
        The lines its program selects (`NR==A`, `NR>=A`, `NR>A`, each optionally with
        `&& NR<=B` or `&& NR<B`), None for another program; and its file arguments.
    """
    words = list(arguments)
    program: str | None = None
    files: list[str] = []
    index = 0
    while index < len(words):
        word = words[index]
        if word in ("-F", "-v", "-f") and index + 1 < len(words):
            if word == "-f":
                return None, []
            index += 2
            continue
        if word.startswith("-") and program is None:
            index += 1
            continue
        if program is None:
            program = word
        else:
            files.append(word)
        index += 1
    match = _AWK_RANGE.search(program or "")
    if match is None:
        return None, files
    relation, first, upper, last = match.groups()
    start = int(first) + (1 if relation == ">" else 0)
    if relation == "==":
        return Printed(start, start), files
    if last is None:
        return Printed(start), files
    end = int(last) - (1 if upper == "<" else 0)
    return Printed(start, max(start, end)), files


def _whole(arguments: Sequence[str]) -> tuple[Printed | None, list[str]]:
    """Read `cat`, `nl`, `less`, `more` or `bat`.

    Args:
        arguments: Its arguments.

    Returns:
        The whole file, or the range of `bat -r A:B` (`--line-range`); and its file
        arguments.
    """
    lines = Printed()
    files: list[str] = []
    words = list(arguments)
    index = 0
    while index < len(words):
        word = words[index]
        value: str | None = None
        if word in ("-r", "--line-range") and index + 1 < len(words):
            value = words[index + 1]
            index += 1
        elif word.startswith("--line-range="):
            value = word.split("=", 1)[1]
        elif not word.startswith("-"):
            files.append(word)
        if value is not None:
            match = _BAT_RANGE.match(value)
            if match and (match.group(1) or match.group(2)):
                start = int(match.group(1) or 1)
                lines = Printed(start, int(match.group(2)) if match.group(2) else None)
        index += 1
    return lines, files
