"""The fast reference index (`calu.refindex.lsp`) against a scripted language server.

`tests/unit/fake_lsp_server.py` plays the server: a child process of the test that answers
from a JSON file and reads no project file.
"""

import json
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from calu.refindex import Place, Unit
from calu.refindex.lsp import LspClient, LspNavigator, lsp_index
from calu.refindex.model import Resolution
from calu.refindex.navigator import NavigatorIndex, OutlineUnit, Position, name_column

SERVER = Path(__file__).with_name("fake_lsp_server.py")


def project(tmp_path: Path, script: dict[str, Any]) -> NavigatorIndex:
    """Write a small project and the server's script, and build the index on them.

    Args:
        tmp_path: The test's temporary directory.
        script: What the scripted server answers.

    Returns:
        The index; the caller closes it.
    """
    root = tmp_path / "project"
    root.mkdir()
    (root / "a.py").write_text("class Store:\n    def save(self, x):\n        return x\n", "utf-8")
    (root / "base.py").write_text("class Base:\n    def save(self, x): ...\n", "utf-8")
    (root / "b.py").write_text("store.save(1)\nbase.save(2)\n", "utf-8")
    plan = tmp_path / "script.json"
    plan.write_text(json.dumps(script), "utf-8")
    return lsp_index(root, command=(sys.executable, str(SERVER), str(plan)))


def test_the_index_reports_the_servers_references_and_those_of_a_base_method(
    tmp_path: Path,
) -> None:
    """The server's references of the unit are confirmed places. A call through a base class
    counts too: the server lists it under the base method, and the index finds that method
    through the symbols of the same name and their implementations. The definition itself is
    left out. The test has no place outside the project, so it does not check that case."""
    script = {
        "ready": True,
        "references": {"a.py:2": [["b.py", 1, 6], ["a.py", 2, 8]], "base.py:2": [["b.py", 2, 5]]},
        "symbols": [["Store.save", "a.py", 2, 8], ["Base.save", "base.py", 2, 8]],
        "implementations": {"base.py:2": [["a.py", 2, 8]]},
    }
    with project(tmp_path, script) as index:
        answer = index.find(Unit("a.py", "Store.save", line=2))
    assert [(p.path, p.line, p.column) for p in answer.referrers] == [
        ("b.py", 1, 6),
        ("b.py", 2, 5),
    ]
    assert answer.referrers[0].text == "store.save(1)"
    assert answer.unclear == () and answer.complete and answer.problem == ""


def test_a_server_that_never_reports_ready_gives_no_complete_answer(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """Measured with basedpyright: asked before it has read the project, the server answers
    with an empty list. Without the ready message the index says that its answer is not
    complete, so an empty list is not read as "no referrers"."""
    monkeypatch.setattr("calu.refindex.lsp.START_TIMEOUT_S", 0.5)
    with project(tmp_path, {"ready": False}) as index:
        answer = index.find(Unit("a.py", "Store.save", line=2))
    assert answer.referrers == () and not answer.complete
    assert "did not report that it has read the project" in answer.problem


def test_a_missing_server_is_a_problem_not_an_empty_answer(tmp_path: Path) -> None:
    """Without the server's program there is no fast index; the answer says so."""
    index = lsp_index(tmp_path, command=("calu-no-such-language-server",))
    answer = index.find(Unit("a.py", "Store.save", line=2))
    assert not answer.complete and "is not installed" in answer.problem


def test_a_unit_whose_name_is_not_on_its_line_is_a_problem(tmp_path: Path) -> None:
    """The server is asked at the position of the name; a wrong line cannot be asked about."""
    with project(tmp_path, {"ready": True}) as index:
        answer = index.find(Unit("a.py", "Store.save", line=1))
    assert not answer.complete and "is not on line 1 of a.py" in answer.problem


def test_resolving_a_place_asks_where_its_name_is_defined(tmp_path: Path) -> None:
    """`resolve` asks the server for the definition of the name at a place: the unit itself
    means the place refers to it, another definition means it does not, no answer means the
    server does not know. A file the server does not cover is never asked about."""
    script = {
        "ready": True,
        "definitions": {"b.py:1": [["a.py", 2, 8]], "b.py:2": [["base.py", 2, 8]]},
    }
    unit = Unit("a.py", "Store.save", line=2)
    with project(tmp_path, script) as index:
        assert index.resolve_blocking(Place("b.py", 1, 6), unit) is Resolution.UNIT
        assert index.resolve_blocking(Place("b.py", 2, 5), unit) is Resolution.OTHER
        assert index.resolve_blocking(Place("a.py", 3, 15), unit) is Resolution.UNKNOWN
        assert index.resolve_blocking(Place("glue.rs", 1, 0), unit) is Resolution.UNKNOWN


@dataclass
class DictNavigator:
    """A code navigator without a process: answers from dictionaries. It shows that the index
    needs nothing of a language server beyond the `CodeNavigator` interface."""

    uses: dict[Position, list[Position]] = field(default_factory=dict)
    ready: bool = True

    def covers(self, path: str) -> bool:
        """Cover Python files.

        Args:
            path: The file.

        Returns:
            True for a name ending in ".py".
        """
        return path.endswith(".py")

    def start(self) -> None:
        """Nothing to start."""

    def references(self, at: Position) -> list[Position]:
        """Answer from `uses`.

        Args:
            at: The position.

        Returns:
            The listed uses.
        """
        return self.uses.get(at, [])

    def outline(self, path: str, text: str | None = None) -> list[OutlineUnit]:
        """Know no units.

        Args:
            path: The file, unused.
            text: A text to outline instead, unused.

        Returns:
            Nothing.
        """
        return []

    def definitions(self, at: Position) -> list[Position]:
        """Know no definitions.

        Args:
            at: The position, unused.

        Returns:
            Nothing.
        """
        return []

    def implementations(self, at: Position) -> list[Position]:
        """Know no implementations.

        Args:
            at: The position, unused.

        Returns:
            Nothing.
        """
        return []

    def symbols(self, name: str) -> list[Position]:
        """Know no other symbols.

        Args:
            name: The name, unused.

        Returns:
            Nothing.
        """
        return []

    def changed(self, paths: list[str]) -> None:
        """Ignore changes.

        Args:
            paths: The files, unused.
        """

    def close(self) -> None:
        """Nothing to stop."""


def nested(name: str, kind: int, first: int, last: int, children: list | None = None) -> dict:
    """Build one nested symbol as a server answers `textDocument/documentSymbol`.

    Args:
        name: The symbol's name.
        kind: Its `SymbolKind` of the protocol.
        first: Its first line (1-based).
        last: Its last line.
        children: The symbols inside it.

    Returns:
        The symbol with its range in the protocol's 0-based lines.
    """
    span = {"start": {"line": first - 1, "character": 0}, "end": {"line": last - 1, "character": 0}}
    return {"name": name, "kind": kind, "range": span, "children": children or []}


@pytest.mark.anyio
async def test_the_unit_around_a_line_comes_from_the_servers_outline(tmp_path: Path) -> None:
    """The index names the function, method or type around a line from the server's outline
    of the file, in any language: the innermost unit, with the names of what contains it. A
    variable or a field is no unit; a line outside every unit belongs to the file's top
    level (""); a file the server gives no outline for is not known (None). Both shapes of
    the protocol's answer are read."""
    rust = [
        nested("LIMIT", 14, 1, 1),
        nested("Parser", 23, 3, 5, [nested("depth", 8, 4, 4)]),
        nested("impl Parser", 19, 7, 20, [nested("parse", 6, 8, 12), nested("reset", 6, 14, 19)]),
        nested("main", 12, 22, 30, [nested("helper", 12, 24, 26)]),
    ]
    flat = [
        {
            "name": "run",
            "kind": 12,
            "containerName": "tools",
            "location": {
                "uri": "file:///x",
                "range": {"start": {"line": 2, "character": 0}, "end": {"line": 6, "character": 1}},
            },
        }
    ]
    with project(tmp_path, {"ready": True, "outline": {"a.py": rust, "b.py": flat}}) as index:
        places = [("a.py", 1), ("a.py", 4), ("a.py", 10), ("a.py", 16), ("a.py", 21)]
        places += [("a.py", 25), ("a.py", 28), ("b.py", 4), ("b.py", 9), ("missing.rs", 1)]
        assert await index.units_around(places) == [
            "",
            "Parser",
            "impl Parser.parse",
            "impl Parser.reset",
            "",
            "main.helper",
            "main",
            "tools.run",
            "",
            None,
        ]


def test_any_navigator_that_answers_the_interface_serves_the_index(tmp_path: Path) -> None:
    """The index works on any `CodeNavigator`; a navigator that is not ready gives answers that
    are marked as not complete."""
    (tmp_path / "a.py").write_text("class Store:\n    def save(self, x): ...\n", "utf-8")
    (tmp_path / "b.py").write_text("store.save(1)\n", "utf-8")
    navigator = DictNavigator({Position("a.py", 2, 8): [Position("b.py", 1, 6)]})
    with NavigatorIndex(tmp_path, navigator) as index:
        answer = index.find(Unit("a.py", "Store.save", line=2))
        assert [(p.path, p.line, p.text) for p in answer.referrers] == [
            ("b.py", 1, "store.save(1)")
        ]
        assert answer.complete
        navigator.ready = False
        assert not index.find(Unit("a.py", "Store.save", line=2)).complete


@dataclass
class RecordingNavigator(DictNavigator):
    """A `DictNavigator` that outlines every file as `units` and records its questions."""

    units: list[OutlineUnit] = field(default_factory=list)
    asked: list[str] = field(default_factory=list)

    def outline(self, path: str, text: str | None = None) -> list[OutlineUnit]:
        """Answer with `units` and record the question.

        Args:
            path: The file.
            text: A text to outline instead, unused.

        Returns:
            `units`.
        """
        self.asked.append(f"outline {path}")
        return self.units

    def references(self, at: Position) -> list[Position]:
        """Answer from `uses` and record the question.

        Args:
            at: The position.

        Returns:
            The listed uses.
        """
        self.asked.append(f"references {at.path}:{at.line}:{at.column}")
        return super().references(at)


@pytest.mark.anyio
async def test_warming_asks_for_an_outline_and_for_the_references_of_one_unit(
    tmp_path: Path,
) -> None:
    """`NavigatorIndex.warm` asks the navigator for the outline of the file and then for
    the references of the first unit whose name is on its first line. A unit that begins
    with a decorator line is passed over. A file the navigator does not read is not asked
    about, and `warm` then says False."""
    (tmp_path / "a.py").write_text(
        "@cached\ndef first(): ...\n\nclass Store:\n    def save(self, x): ...\n", "utf-8"
    )
    units = [
        OutlineUnit("first", 1, 2),
        OutlineUnit("Store", 4, 5),
        OutlineUnit("Store.save", 5, 5),
    ]
    navigator = RecordingNavigator(units=units)
    with NavigatorIndex(tmp_path, navigator) as index:
        assert await index.warm("a.py")
        assert navigator.asked == ["outline a.py", "references a.py:4:6"]
        assert not await index.warm("a.rs")
        assert navigator.asked == ["outline a.py", "references a.py:4:6"]


def test_a_name_is_looked_for_only_on_an_existing_line(tmp_path: Path) -> None:
    """Line 0 and a line past the end of the file have no column: line 0 must not read the
    last line of the file."""
    (tmp_path / "a.py").write_text("def save(): ...\n", "utf-8")
    assert name_column(tmp_path, "a.py", 1, "save") == 4
    assert name_column(tmp_path, "a.py", 0, "save") is None
    assert name_column(tmp_path, "a.py", 2, "save") is None


def test_a_server_that_ended_is_started_again_with_the_next_start(tmp_path: Path) -> None:
    """A server process that ended by itself is replaced by a new one at the next `start`,
    and the navigator answers again. Before, the dead process stayed the navigator's server
    and every later question failed (`calu serve --user`, 2026-12-10). The test starts the
    scripted server twice as child processes and kills the first."""
    outline = {"a.py": [nested("Store", 5, 1, 3)]}
    with project(tmp_path, {"ready": True, "outline": outline}) as index:
        navigator = index.navigator
        assert isinstance(navigator, LspNavigator)
        navigator.start()
        first = navigator._client  # pyright: ignore[reportPrivateUsage]
        assert first is not None and not first.ended
        process = first._process  # pyright: ignore[reportPrivateUsage]
        assert process is not None
        process.kill()
        process.wait(timeout=10)
        assert first.ended
        navigator.start()
        second = navigator._client  # pyright: ignore[reportPrivateUsage]
        assert second is not None and second is not first and not second.ended
        assert navigator.outline("a.py") == [OutlineUnit("Store", 1, 3)]


def test_a_server_that_ends_by_itself_does_not_stay_a_zombie(tmp_path: Path) -> None:
    """A server process that exits right after its start ends its output. The reader thread
    then collects the process, so it does not stay a zombie until `close` (test plan AB6,
    where a language server under `calu serve --sudo` stayed `<defunct>`). The test starts
    a Python process that prints nothing and exits."""
    client = LspClient((sys.executable, "-c", "pass"), tmp_path)
    client.start()
    process = client._process  # pyright: ignore[reportPrivateUsage]
    assert process is not None
    deadline = time.monotonic() + 10
    while process.returncode is None and time.monotonic() < deadline:
        time.sleep(0.05)
    assert process.returncode == 0
    client.close()
