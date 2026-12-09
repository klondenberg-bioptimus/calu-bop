"""Which files and lines a tool call reads (`calu.file_reads`), and `file.read` events."""

from pathlib import Path

import pytest

from calu.file_reads import MAX_READS, ReadRange, reads_of


@pytest.fixture
def work(tmp_path: Path) -> Path:
    """A project with `a.py` (40 lines) and `src/calu/homes.py` (100 lines).

    Args:
        tmp_path: pytest's directory for the test.

    Returns:
        The project directory, resolved.
    """
    (tmp_path / "src" / "calu").mkdir(parents=True)
    (tmp_path / "a.py").write_text("".join(f"{n}\n" for n in range(1, 41)), encoding="utf-8")
    homes = tmp_path / "src" / "calu" / "homes.py"
    homes.write_text("".join(f"{n}\n" for n in range(1, 101)), encoding="utf-8")
    return tmp_path.resolve()


def lines(command: str, work: Path) -> list[tuple[str, int, int | None]]:
    """Give the reads of a shell command as (path relative to `work`, first, last).

    Args:
        command: The command line.
        work: The directory it starts in.

    Returns:
        One tuple per read.
    """
    return [
        (str(read.path.relative_to(work)), read.start_line, read.end_line)
        for read in reads_of("Bash", {"command": command}, work)
    ]


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("sed -n '10,20p' a.py", [("a.py", 10, 20)]),
        ("sed -n 5p a.py", [("a.py", 5, 5)]),
        ("sed -n '3,+4p' a.py", [("a.py", 3, 7)]),
        ("sed -n '30,$p' a.py", [("a.py", 30, None)]),
        ("sed -n -e '2,4p' a.py", [("a.py", 2, 4)]),
        ("cd src && sed -n '10,20p' calu/homes.py", [("src/calu/homes.py", 10, 20)]),
        ("cd src/calu; sed -n 50,60p homes.py", [("src/calu/homes.py", 50, 60)]),
        ("head -n 30 a.py", [("a.py", 1, 30)]),
        ("head -5 a.py", [("a.py", 1, 5)]),
        ("head a.py", [("a.py", 1, 10)]),
        ("tail -n 5 a.py", [("a.py", 36, 40)]),
        ("tail -3 a.py", [("a.py", 38, 40)]),
        ("tail -n +30 a.py", [("a.py", 30, None)]),
        ("awk 'NR>=3 && NR<=9' a.py", [("a.py", 3, 9)]),
        ("awk 'NR==12' a.py", [("a.py", 12, 12)]),
        ("awk 'NR>5 && NR<8' a.py", [("a.py", 6, 7)]),
        ("bat -r 4:8 a.py", [("a.py", 4, 8)]),
        ("cat -n a.py", [("a.py", 1, None)]),
        ("nl -ba src/calu/homes.py | head -n 40", [("src/calu/homes.py", 1, 40)]),
        ("cat -n a.py | sed -n 12,15p", [("a.py", 12, 15)]),
        ("sed -n 5p a.py; tail -5 a.py", [("a.py", 5, 5), ("a.py", 36, 40)]),
    ],
)
def test_the_usual_commands_that_print_lines_of_a_file_are_read(
    command: str, expected: list[tuple[str, int, int | None]], work: Path
) -> None:
    """`sed -n`, `head`, `tail`, `awk 'NR...'`, `bat -r` and the whole-file printers give
    their lines, also after `cd` and through a pipe into a command without a file."""
    assert lines(command, work) == expected


@pytest.mark.parametrize(
    "command",
    [
        "sed -i 's/1/2/' a.py",  # writes
        "sed -n '/def/p' a.py",  # no line range with -n: not a read of lines here
        "grep -n x a.py",  # not a printer of lines
        "head -3 missing.py",  # no such file
        "cat",  # no file
        "awk '{print $1}' a.py",  # no NR selection
        "",
    ],
)
def test_other_commands_read_nothing(command: str, work: Path) -> None:
    assert lines(command, work) == []


def test_the_read_tool_names_its_lines_and_another_tool_reads_nothing(work: Path) -> None:
    """`offset` is the first line and `limit` the number of lines; without them the tool
    reads from line 1, `READ_TOOL_LIMIT` lines."""
    a = work / "a.py"
    assert reads_of("Read", {"file_path": str(a), "offset": 10, "limit": 5}, work) == [
        ReadRange(a, 10, 14)
    ]
    assert reads_of("Read", {"file_path": "a.py"}, work) == [ReadRange(a, 1, 2000)]
    assert reads_of("Read", {"file_path": str(work / "nope.py")}, work) == []
    assert reads_of("Grep", {"pattern": "x", "path": str(a)}, work) == []


def test_a_command_gives_at_most_a_few_reads_without_repeats(work: Path) -> None:
    for n in range(MAX_READS + 3):
        (work / f"f{n}.txt").write_text("x\n", encoding="utf-8")
    many = " ".join(f"f{n}.txt" for n in range(MAX_READS + 3))
    assert len(reads_of("Bash", {"command": f"cat {many}"}, work)) == MAX_READS
    assert lines("cat a.py a.py", work) == [("a.py", 1, None)]


@pytest.mark.anyio
async def test_the_session_sends_file_read_after_a_successful_call_only(work: Path) -> None:
    """A `Read` and a `sed` that succeed send one `file.read` each, with the path relative
    to the workspace and the checkout; a failed call sends none."""
    import anyio

    from calu.protocol.messages import ChatSendParams, FileRead, TurnResult
    from tests.unit.helpers import make_session

    session, rec, _ = make_session(
        work,
        [
            [
                {"tool": "Read", "input": {"file_path": str(work / "a.py"), "offset": 3}},
                {"tool": "Bash", "input": {"command": "sed -n 7,9p a.py"}, "result": "7"},
                {"tool": "Bash", "input": {"command": "head -n 2 a.py"}, "fails": True},
            ]
        ],
    )
    async with anyio.create_task_group() as tg:
        await session.start(tg)
        await session.send_chat(ChatSendParams(text="read"))
        await rec.wait_for(TurnResult)
        await session.stop()
    assert [(e.path, e.start_line, e.end_line) for e in rec.of(FileRead)] == [
        ("a.py", 3, 2002),
        ("a.py", 7, 9),
    ]
