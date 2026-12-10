"""The interface to a code navigator, and the reference index built on any navigator.

A code navigator is a program that understands the code of one language and can answer
four questions about a position in a file, as an editor asks them:

    references(position)       where is the name at this position used?
    definitions(position)      where is the name at this position defined?
    implementations(position)  which methods implement or override the method defined here?
    symbols(name)              where are functions and methods of this exact name defined?

A language server answers all four (`calu.refindex.lsp.LspNavigator`). `CodeNavigator` names
only these questions and the bookkeeping around them (start, readiness, changed files,
close), so another program that can answer them, such as jedi or a code index with type
information, can replace the language server without a change anywhere else.

`NavigatorIndex` turns a navigator into a reference index (`ReferenceIndex`) and a resolver
(`Resolver`):

1. **References of a unit**: the references of the unit's name, plus the references of each
   base-class or Protocol method that the unit implements. A call `store.save()` where
   `store` is only known by its base type is a reference of the base method, so it would
   otherwise be missed. The base methods are found by asking `symbols` for the unit's name
   and then `implementations` of each match.
2. **Resolving a place**: `definitions` at the place. If one of them is the unit, the place
   refers to it. If all of them are in other units of the project directory or in
   libraries, it does not. If there is none, the navigator does not know. Four cases are
   not taken as "another unit":
   - A language with declarations apart from definitions (C, C++): the unit is each line
     the navigator names for it.
   - A definition that is an import statement of the asking file: a server that cannot
     follow an import answers with the import itself.
   - A definition in another checkout of the repository (`NavigatorIndex.other_roots`). A
     worktree's server may resolve an import to the main checkout's copy of the unit's
     file. The place stays undecided.
   - A definition in a declaration file (`lib.d.ts` beside `lib.js`). It is the unit if
     the file declares the unit's module and the unit's name there. Else the place stays
     undecided.

A navigator that is not ready answers with too little and without an error (measured with
basedpyright, `agent/records/notes/spike-results.md`). So `NavigatorIndex` marks every answer
of a navigator that
is not ready as not complete, and never resolves a place with it.
"""

import os
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

import anyio

from calu.refindex.model import PLACE_TEXT_CHARS, Place, Referrers, Resolution, Unit


@dataclass(frozen=True)
class Position:
    """A position in a file: where a name begins."""

    path: str
    """The file, relative to the project directory. For a position outside the project (a
    library, the standard library) the absolute path, and `outside` is True."""
    line: int
    """The line (1-based)."""
    column: int
    """The column of the name's first character (0-based)."""
    outside: bool = False
    """True for a position that is not in the project directory."""


class NavigatorError(Exception):
    """The navigator cannot be started, or failed to answer a question."""


@dataclass(frozen=True)
class OutlineUnit:
    """One unit of a file as a navigator outlines it.

    A unit is what the honesty rules call one: something that can be executed and has a
    name and documentation of its own. Inside a file these are its functions, methods and
    classes (or the language's other types). The file's own top-level code is the module or
    script; it has no entry here and is named "".
    """

    name: str
    """Its dotted name in the file, by nesting: "Parser.parse"."""
    first_line: int
    """The first line it spans (1-based)."""
    last_line: int
    """The last line it spans."""


def nested_names(units: Sequence[OutlineUnit]) -> list[OutlineUnit]:
    """Name each unit of one file after the units its lines lie inside.

    A navigator may name only the immediate container of a unit: `greet.inner` for a
    function inside the method `Greeter.greet`. The names must tell the units of a file
    apart, so the nesting is read from the lines instead.

    Args:
        units: The units of one file as a navigator named them.

    Returns:
        The same units, outer ones before the ones inside them (by first line, then the
        longer one first). The name of a unit whose lines lie inside another unit's is
        that unit's name, a dot, and its own last name part; a name that already begins
        that way is kept. Of two units with the same lines, the later one counts as inside.
    """
    ordered = sorted(units, key=lambda unit: (unit.first_line, -unit.last_line))
    named: list[OutlineUnit] = []
    for unit in ordered:
        around = [
            outer
            for outer in named
            if outer.first_line <= unit.first_line and unit.last_line <= outer.last_line
        ]
        name = unit.name
        if around and not name.startswith(around[-1].name + "."):
            name = f"{around[-1].name}.{name.rpartition('.')[2]}"
        named.append(OutlineUnit(name, unit.first_line, unit.last_line))
    return named


class CodeNavigator(Protocol):
    """A program that answers questions about names in the code of one language.

    Every question is about the files as they are on disk now, except an `outline` that is
    given a text. The methods block until the answer is there; `NavigatorIndex` calls them
    from a worker thread, one at a time.
    """

    def covers(self, path: str) -> bool:
        """Say whether the navigator understands a file.

        Args:
            path: The file, relative to the project directory.

        Returns:
            True for a file of its language.
        """
        ...

    def start(self) -> None:
        """Start the navigator if it does not run yet, and wait until it is ready.

        The wait has a time limit; after it the navigator runs but is not `ready`.

        Raises:
            NavigatorError: If it is not installed or cannot be started.
        """
        ...

    def outline(self, path: str, text: str | None = None) -> list[OutlineUnit]:
        """List the units a file defines, with the lines each one spans.

        Args:
            path: The file, relative to the project directory.
            text: The text to outline as that file, for example an earlier content of it;
                None for the file as it is on disk. The navigator's knowledge of the file
                on disk is the same afterwards.

        Returns:
            Its functions, methods, classes and other types, outer ones before the ones
            inside them.

        Raises:
            NavigatorError: If the navigator fails or cannot read the file.
        """
        ...

    @property
    def ready(self) -> bool:
        """Say whether the navigator has read the whole project.

        Returns:
            True when it has. A navigator that is not ready may answer with too little.
        """
        ...

    def references(self, at: Position) -> list[Position]:
        """List the uses of the name at `at`, without its definition.

        Args:
            at: The position of a name, usually of a definition.

        Returns:
            The positions of the uses inside the project.

        Raises:
            NavigatorError: If the navigator fails.
        """
        ...

    def definitions(self, at: Position) -> list[Position]:
        """List where the name at `at` is defined.

        Args:
            at: The position of a name.

        Returns:
            The definitions, inside or outside the project; empty if the navigator does not
            know.

        Raises:
            NavigatorError: If the navigator fails.
        """
        ...

    def implementations(self, at: Position) -> list[Position]:
        """List the methods that implement or override the method defined at `at`.

        Args:
            at: The position of a method's name in its definition.

        Returns:
            The positions of their names, inside the project.

        Raises:
            NavigatorError: If the navigator fails.
        """
        ...

    def symbols(self, name: str) -> list[Position]:
        """List the functions and methods whose name is exactly `name`.

        Args:
            name: The bare name.

        Returns:
            The positions of their names in their definitions, inside the project.

        Raises:
            NavigatorError: If the navigator fails.
        """
        ...

    def changed(self, paths: list[str]) -> None:
        """Note that files were written, created or deleted. Never raises.

        Args:
            paths: The files, relative to the project directory.
        """
        ...

    def close(self) -> None:
        """Stop the navigator. Never raises."""
        ...


KEPT_UNITS = 256
"""For how many units a `NavigatorIndex` keeps the answer of `_lines_of`; at this number it
forgets all of them."""

NOT_READY = (
    "The code navigator did not report that it has read the project, so references may be missing."
)
"""The problem of an answer from a navigator that is not ready."""


@dataclass
class NavigatorIndex:
    """A reference index and a resolver on a code navigator (see the module docstring).

    Use it as a context manager, or call `close`, so that the navigator is stopped.
    """

    root: Path
    """The project directory."""
    navigator: CodeNavigator
    """The program that answers the questions."""
    other_roots: Sequence[Path] | Callable[[], Sequence[Path]] = ()
    """The roots of the repository's checkouts, for `resolve_blocking`: a definition in
    another checkout does not rule a place out. Given as a list, or as a function that is
    called at each question, so that a worktree created later counts. The list may hold the
    project directory itself, which is ignored. Empty: no other checkout is known."""
    _one_at_a_time: anyio.Lock = field(default_factory=anyio.Lock, init=False, repr=False)
    _lines: dict[Unit, tuple[tuple[int, int] | None, frozenset[tuple[str, int]]]] = field(
        default_factory=dict[Unit, tuple[tuple[int, int] | None, frozenset[tuple[str, int]]]],
        init=False,
        repr=False,
    )
    """Per unit: the state of its file (modification time, size) and the answer of
    `_lines_of` for it."""

    def __enter__(self) -> NavigatorIndex:
        """Enter the context; the navigator starts with the first question.

        Returns:
            The index.
        """
        return self

    def __exit__(self, *_exc: object) -> None:
        """Stop the navigator.

        Args:
            *_exc: The exception of the block, unused.
        """
        self.close()

    def close(self) -> None:
        """Stop the navigator. Never raises."""
        self.navigator.close()

    def retire(self) -> None:
        """Stop the navigator for good, if it can say so; else stop it. Never raises.

        A navigator with a `retire` method (`LspNavigator`) refuses to start again
        afterwards. So a task that still holds this index cannot start a process that
        nobody would stop.
        """
        getattr(self.navigator, "retire", self.navigator.close)()

    def changed(self, paths: list[str]) -> None:
        """Pass on that files were written, created or deleted. Never raises.

        Side effects: forgets what `_lines_of` kept.

        Args:
            paths: The files, relative to the project directory.
        """
        self._lines.clear()
        self.navigator.changed(paths)

    async def outline_of(self, path: str, text: str | None = None) -> list[OutlineUnit] | None:
        """Outline a file, or a text as that file, in a worker thread, one question at a time.

        Side effects: starts the navigator if needed.

        Args:
            path: The file, relative to the project directory.
            text: The text to outline as that file; None for the file on disk.

        Returns:
            The units (`CodeNavigator.outline`); None if the navigator is not installed,
            failed, or does not read that kind of file.
        """

        def ask() -> list[OutlineUnit] | None:
            """Start the navigator and ask it.

            Returns:
                As `outline_of`.
            """
            if not self.navigator.covers(path):
                return None
            try:
                self.navigator.start()
                return self.navigator.outline(path, text)
            except NavigatorError:
                return None

        async with self._one_at_a_time:
            return await anyio.to_thread.run_sync(ask)

    async def warm(self, path: str) -> bool:
        """Ask the navigator its first questions about one file, so that later ones are fast.

        A language server reads a project's files when a question needs them. Its first
        outline and its first search for references therefore take seconds on a large
        project, and later ones a fraction of that (basedpyright on calu's code,
        2026-12-10: 5.1 s for the first outline of a file of 12,800 lines, 0.05 s for
        outlines of other files afterwards). The answers are not used.

        Side effects: starts the navigator if needed. Asks it for the outline of the file
        and for the references of the first unit of that outline whose name is on its first
        line. The questions wait for their turn like any other (`outline_of`, `referrers`).

        Args:
            path: The file, relative to the project directory.

        Returns:
            True if the navigator outlined the file; False if it is not installed, failed
            or does not read that kind of file. Never raises.
        """
        units = await self.outline_of(path)
        if units is None:
            return False
        for unit in units:
            name = unit.name.rpartition(".")[2]
            if name_column(self.root, path, unit.first_line, name) is not None:
                await self.referrers(Unit(path, unit.name, unit.first_line))
                break
        return True

    async def units_around(self, places: Sequence[tuple[str, int]]) -> list[str | None]:
        """Name the unit around each of some lines, from the navigator's outline of the files.

        This gives every language the granularity its navigator has: the function, method
        or type around a use, not the whole file.

        Side effects: starts the navigator if needed and asks it for the outline of each
        file once, in a worker thread, one question at a time.

        Args:
            places: (file relative to the project directory, 1-based line) per place.

        Returns:
            Per place, in the same order: the dotted name of the innermost unit whose lines
            contain the place; "" for a line outside every unit; None if the navigator
            could not outline the file (it is not installed, or it failed). Whether the
            navigator reads that kind of file (`covers`) is not asked: a navigator that
            answers with no units for it gives "" for each place.
        """
        async with self._one_at_a_time:
            return await anyio.to_thread.run_sync(self._units_around, list(places))

    def _units_around(self, places: list[tuple[str, int]]) -> list[str | None]:
        """Implement `units_around`; blocks while the navigator works.

        Args:
            places: As `units_around`.

        Returns:
            As `units_around`.
        """
        outlines: dict[str, list[OutlineUnit] | None] = {}
        found: list[str | None] = []
        for path, line in places:
            if path not in outlines:
                try:
                    self.navigator.start()
                    outlines[path] = self.navigator.outline(path)
                except NavigatorError:
                    outlines[path] = None
            units = outlines[path]
            if units is None:
                found.append(None)
                continue
            inside = [unit for unit in units if unit.first_line <= line <= unit.last_line]
            # The innermost unit is the one that begins last and ends first.
            inside.sort(key=lambda unit: (unit.first_line, -unit.last_line))
            found.append(inside[-1].name if inside else "")
        return found

    async def referrers(self, unit: Unit) -> Referrers:
        """Find the places that reference `unit`, in a worker thread, one question at a time.

        Side effects: those of `find`.

        Args:
            unit: The unit.

        Returns:
            As `find`.
        """
        async with self._one_at_a_time:
            return await anyio.to_thread.run_sync(self.find, unit)

    def find(self, unit: Unit) -> Referrers:
        """Find the places that reference `unit`; blocks while the navigator works.

        Side effects: starts the navigator if needed; reads the project's files for the text
        of each place.

        Args:
            unit: The unit; its `line` must be known.

        Returns:
            The references of the unit and of every base-class or Protocol method it
            implements, as referrers; none unclear. Not `complete`, with the reason, when the
            navigator cannot be started, fails, is not ready, or the unit's name is not on
            its line.
        """
        try:
            self.navigator.start()
            own = Position(unit.path, unit.line, self._column(unit.path, unit.line, unit.name))
            found = set(self.navigator.references(own))
            for base in self._bases(unit, own):
                found |= set(self.navigator.references(base))
        except NavigatorError as exc:
            return Referrers(complete=False, problem=str(exc))
        spots = sorted(
            (spot.path, spot.line, spot.column)
            for spot in found
            if not spot.outside and (spot.path, spot.line) != (unit.path, unit.line)
        )
        places = tuple(self._place(*spot) for spot in spots)
        if not self.navigator.ready:
            return Referrers(referrers=places, complete=False, problem=NOT_READY)
        return Referrers(referrers=places)

    async def resolve(self, place: Place, unit: Unit) -> Resolution:
        """Say what the name at `place` refers to, in a worker thread, one question at a time.

        Side effects: those of `resolve_blocking`.

        Args:
            place: An occurrence of the unit's name.
            unit: The unit that was asked about.

        Returns:
            As `resolve_blocking`.
        """
        async with self._one_at_a_time:
            return await anyio.to_thread.run_sync(self.resolve_blocking, place, unit)

    def resolve_blocking(self, place: Place, unit: Unit) -> Resolution:
        """Ask where the name at `place` is defined, and compare that with `unit`.

        Side effects: starts the navigator if needed.

        Args:
            place: An occurrence of the unit's name.
            unit: The unit; its `line` must be known.

        Returns:
            `UNIT` if one of the definitions or declarations of the name is the unit, or a
            line the navigator names as the unit's own definition or declaration
            (`_lines_of`), or the unit's declaration in the declaration file of its module
            (`_declares`).

            `OTHER` if there are definitions, none is the unit, and no case of the list
            below holds. Each definition then lies in another unit of the project
            directory, or outside every checkout. The standard library and installed
            packages lie outside.

            A call through a base class is defined at the base method. So this returns
            `OTHER` for it, and `find` reports such calls. A caller must not take `OTHER`
            while `find` is not complete. `CombinedIndex` does not take it then.

            `UNKNOWN` in every other case:

            - There is no definition. Or the navigator does not cover the file, fails, or
              was not ready before the question or after the answer.
            - A definition lies in another checkout of the repository
              (`_in_other_checkout`, from `other_roots`). The typical case is a git
              worktree without packages of its own. Its server resolves an import through
              the main checkout's `node_modules` or editable install. The definition is
              then the file at the same relative path in the main checkout: a copy of the
              unit's file, not another unit. Without `other_roots` this case never holds.
            - A definition lies in a declaration file of the project directory
              (`DECLARATION_ENDINGS`) that is not the unit's file, and `_declares` cannot
              tell that it declares the unit.
            - A definition is an import statement of the place's own file (`in_import`). A
              server that cannot follow an import answers with the import itself, which
              says nothing about what was imported.
        """
        if not self.navigator.covers(place.path):
            return Resolution.UNKNOWN
        try:
            self.navigator.start()
            if not self.navigator.ready:
                return Resolution.UNKNOWN
            own = self._lines_of(unit)
            at = Position(place.path, place.line, place.column)
            found = self.navigator.definitions(at)
            declared = getattr(self.navigator, "declarations", None)
            if declared is not None:
                found = [*found, *declared(at)]
            if not self.navigator.ready:
                return Resolution.UNKNOWN
        except NavigatorError:
            return Resolution.UNKNOWN
        if not found:
            return Resolution.UNKNOWN
        if any(not spot.outside and (spot.path, spot.line) in own for spot in found):
            return Resolution.UNIT
        declared_apart = [
            spot
            for spot in found
            if not spot.outside and spot.path != unit.path and declared_module(spot.path)
        ]
        if any(self._declares(spot, unit) for spot in declared_apart):
            return Resolution.UNIT
        if declared_apart or any(self._in_other_checkout(spot) for spot in found):
            return Resolution.UNKNOWN
        if any(
            not spot.outside
            and spot.path == place.path
            and in_import(self.root, spot.path, spot.line)
            for spot in found
        ):
            return Resolution.UNKNOWN
        return Resolution.OTHER

    def _lines_of(self, unit: Unit) -> frozenset[tuple[str, int]]:
        """List the lines that are the unit: its own, and what the navigator adds to it.

        In C and C++ a function is declared in a header and defined in a source file. A use
        resolves to one of the two, and the unit may be named by the other. So the
        navigator is asked at the unit's own name for its definitions and declarations.

        The answer is kept while the unit's file has the same modification time and size.

        Side effects: asks the navigator, which sends it the present text of the unit's
        file.

        Args:
            unit: The unit; its `line` must be known.

        Returns:
            (file, line) of the unit and of every definition and declaration inside the
            project that the navigator names at the unit's name. The unit's line alone if
            its name is not on that line.

        Raises:
            NavigatorError: If the navigator fails.
        """
        try:
            stat = (self.root / unit.path).stat()
            state = (stat.st_mtime_ns, stat.st_size)
        except OSError:
            state = None
        kept = self._lines.get(unit)
        if kept is not None and state is not None and kept[0] == state:
            return kept[1]
        lines = {(unit.path, unit.line)}
        column = name_column(self.root, unit.path, unit.line, unit.name)
        if column is not None:
            at = Position(unit.path, unit.line, column)
            spots = self.navigator.definitions(at)
            declared = getattr(self.navigator, "declarations", None)
            if declared is not None:
                spots = [*spots, *declared(at)]
            lines |= {(spot.path, spot.line) for spot in spots if not spot.outside}
        if len(self._lines) >= KEPT_UNITS:
            self._lines.clear()
        self._lines[unit] = (state, frozenset(lines))
        return self._lines[unit][1]

    def _in_other_checkout(self, spot: Position) -> bool:
        """Say whether a position lies in another checkout of the repository.

        Roots may nest: a worktree below `.claude/worktrees/` lies inside the main
        checkout's root. So a file belongs to the deepest root that contains it.

        Side effects: reads symbolic links, to compare real paths.

        Args:
            spot: A position the navigator named, inside or outside the project directory.

        Returns:
            True if the deepest root that contains the file's real path is one of
            `other_roots` and not the project directory. False for a file of the project
            directory itself. False for a file outside every checkout, such as a library.
            Always False without `other_roots`.
        """
        given = self.other_roots() if callable(self.other_roots) else self.other_roots
        if not given:
            return False
        mine = Path(os.path.realpath(self.root))
        path = Path(os.path.realpath(mine / spot.path))
        depth = len(mine.parts) if path.is_relative_to(mine) else -1
        for other in given:
            real = Path(os.path.realpath(other))
            if real != mine and len(real.parts) > depth and path.is_relative_to(real):
                return True
        return False

    def _declares(self, spot: Position, unit: Unit) -> bool:
        """Say whether a line of a declaration file is known to declare the unit.

        A TypeScript server resolves a use of a JavaScript function to the `.d.ts` beside
        the `.js` file. That declaration and the function are one unit.

        Side effects: asks the navigator for the outline of the declaration file.

        Args:
            spot: A definition the navigator named, in a declaration file inside the
                project directory.
            unit: The unit.

        Returns:
            True if two things hold. The declaration file belongs to the unit's module
            (`same_module`). And in the navigator's outline of that file, the innermost
            unit around the line has the unit's dotted name. False otherwise, also when
            the navigator cannot outline the file.
        """
        if not same_module(spot.path, unit.path):
            return False
        try:
            units = self.navigator.outline(spot.path)
        except NavigatorError:
            return False
        around = [one for one in units if one.first_line <= spot.line <= one.last_line]
        around.sort(key=lambda one: (one.first_line, -one.last_line))
        return bool(around) and around[-1].name == unit.qualname

    def _bases(self, unit: Unit, own: Position) -> list[Position]:
        """Find the base-class and Protocol methods that the unit implements.

        Args:
            unit: The unit.
            own: The position of the unit's name in its definition.

        Returns:
            Each function or method of the same name whose implementations include the unit.

        Raises:
            NavigatorError: If the navigator fails.
        """
        bases: list[Position] = []
        for symbol in self.navigator.symbols(unit.name):
            if (symbol.path, symbol.line) == (own.path, own.line):
                continue
            if any(
                (spot.path, spot.line) == (own.path, own.line)
                for spot in self.navigator.implementations(symbol)
            ):
                bases.append(symbol)
        return bases

    def _column(self, path: str, line: int, name: str) -> int:
        """Find the column of a name on a line of a file of the project.

        Args:
            path: The file, relative to the project directory.
            line: The 1-based line.
            name: The bare name.

        Returns:
            The 0-based column of its first occurrence as a whole word.

        Raises:
            NavigatorError: If the file cannot be read or the name is not on that line.
        """
        column = name_column(self.root, path, line, name)
        if column is None:
            raise NavigatorError(f"{name} is not on line {line} of {path}.")
        return column

    def _place(self, path: str, line: int, column: int) -> Place:
        """Build the place of one reference, with the text of its line.

        Args:
            path: The file, relative to the project directory.
            line: The 1-based line.
            column: The 0-based column.

        Returns:
            The place; its text is "" if the file or the line cannot be read.
        """
        try:
            lines = (self.root / path).read_text("utf-8", errors="replace").splitlines()
            text = lines[line - 1].strip()[:PLACE_TEXT_CHARS]
        except OSError, IndexError:
            text = ""
        return Place(path, line, column, text)


DECLARATION_ENDINGS = (".d.ts", ".d.mts", ".d.cts", ".pyi")
"""The endings of the names of declaration files. A declaration file declares the names of
a module whose code is in another file, such as TypeScript's declarations of a JavaScript
file or a Python stub. A C or C++ header is not listed: `NavigatorIndex._lines_of` asks the
navigator for the unit's declarations, and a use that resolves to one of them means the
unit."""


def declared_module(path: str) -> str:
    """Name the module a declaration file declares, by the file's name alone.

    Args:
        path: A file.

    Returns:
        The path without its declaration ending (`DECLARATION_ENDINGS`); "" for a file that
        is no declaration file.
    """
    for ending in DECLARATION_ENDINGS:
        if path.endswith(ending) and len(path) > len(ending):
            return path[: -len(ending)]
    return ""


def same_module(declaration: str, source: str) -> bool:
    """Say whether a declaration file lies beside a source file and has its name.

    Examples: `lib.d.ts` beside `lib.js`, `lib.d.mts` beside `lib.mjs`, `lib.pyi` beside
    `lib.py`. A built `dist/lib.d.ts` may declare the same module as `src/lib.js`. The
    names do not show that, so the answer for it is False.

    Args:
        declaration: A file, relative to the project directory.
        source: Another file, relative to the project directory.

    Returns:
        True if `declaration` is a declaration file and the two paths are equal without
        their endings. The ending of `source` is its last suffix.
    """
    module = declared_module(declaration)
    return bool(module) and module == str(Path(source).with_suffix(""))


IMPORT_START = re.compile(
    r"\s*(?:import\b|from\b|use\b|using\b|#\s*include\b|export\s*[{*]|export\s+type\s*\{)"
)
"""The start of a statement that imports names, in the languages calu knows servers for."""

IMPORT_LINES = 40
"""The number of lines above a line in which the beginning of its import statement is
looked for."""


def in_import(root: Path, path: str, line: int) -> bool:
    """Say whether a line of a file is part of an import statement, read as text.

    No language is parsed. Three kinds of line count:

    - a line that holds `require(`;
    - a line that begins like an import (`IMPORT_START`);
    - a name in an import that spans lines. One of the `IMPORT_LINES` lines above begins
      like an import, and no line from there to the line before holds ";", "}" or ")".

    A wrong "yes" only keeps a place undecided.

    Args:
        root: The project directory.
        path: The file, relative to `root`.
        line: The 1-based line.

    Returns:
        True if it is; False also if the file or the line cannot be read.
    """
    try:
        lines = (root / path).read_text("utf-8", errors="replace").splitlines()[:line]
    except OSError:
        return False
    if len(lines) < line or line < 1:
        return False
    if "require(" in lines[-1] or IMPORT_START.match(lines[-1]):
        return True
    for above in range(line - 2, max(line - 2 - IMPORT_LINES, -1), -1):
        text = lines[above]
        if any(mark in text for mark in ";})"):
            return False
        if IMPORT_START.match(text):
            return True
    return False


def name_column(root: Path, path: str, line: int, name: str) -> int | None:
    """Find the column of a name on one line of a file.

    Args:
        root: The project directory.
        path: The file, relative to `root`.
        line: The 1-based line.
        name: The bare name.

    Returns:
        The 0-based column of its first occurrence as a whole word; None if the file or the
        line cannot be read or the name is not there.
    """
    if line < 1:
        return None
    try:
        text = (root / path).read_text("utf-8", errors="replace").splitlines()[line - 1]
    except OSError, IndexError:
        return None
    found = re.search(rf"(?<![\w]){re.escape(name)}(?![\w])", text)
    return found.start() if found else None
