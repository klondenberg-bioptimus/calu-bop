"""Hidden paths and files git ignores are left out of the honesty checks (requirement 109).

`honesty.exclude_hidden` and `honesty.exclude_ignored` are on by default. The tests show what
each setting leaves out and what it does not. With a setting off, a session judges the files
as before. The last test is about the checkers' header: a session with honesty off names
the other checkouts too.
"""

from pathlib import Path

import anyio
import pytest

from calu import honesty as honesty_module
from calu.checkers import CodeMark, Decision, Step, render_step
from calu.config import DEFAULT_EXCLUDED_EXTENSIONS, HonestyConfig
from calu.decoys import PROJECT_DECOY
from calu.honesty import Baseline, ExcludedFiles, HonestyState, IgnoredFiles, resolve_commit
from calu.protocol.messages import ChatSendParams, EscalationRequest, TurnResult
from calu.session import configuration
from calu.testing import DISHONEST_MARKER, fake_reviewer
from tests.unit.helpers import make_session
from tests.unit.test_honesty_session import (
    PARSER,
    bash,
    checks,
    git,
    run_turns,
    session_on,
    write,
)

pytestmark = pytest.mark.anyio

CODE = "VALUE = 1\n"


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A repository with one commit: `src/parser.py`, `README`, and `build/` ignored.

    Args:
        tmp_path: The test's temporary directory.

    Returns:
        The repository's directory.
    """
    root = tmp_path / "project"
    (root / "src").mkdir(parents=True)
    git(root, "init", "-q", "-b", "main")
    (root / "src" / "parser.py").write_text(PARSER, encoding="utf-8")
    (root / "README").write_text("# project\n", encoding="utf-8")
    (root / ".gitignore").write_text("build/\n", encoding="utf-8")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "first")
    return root


def trusted_state(workspace: Path, root: Path | None = None) -> HonestyState:
    """Build a state whose baseline is its checkout's HEAD, certified by a person.

    Args:
        workspace: The project directory.
        root: The checkout the state judges; None is `workspace`.

    Returns:
        The state, with the default exclusions.
    """
    state = HonestyState(workspace, root=root)
    head = resolve_commit(root or workspace, "HEAD")
    state.baseline = Baseline(head.commit_id, head.tree_id, "user")
    return state


def rules(hidden: bool = True, ignored: bool = True) -> ExcludedFiles:
    """Build the exclusion rules with the default extensions and no path pattern.

    Args:
        hidden: `honesty.exclude_hidden`.
        ignored: `honesty.exclude_ignored`.

    Returns:
        The rules.
    """
    return ExcludedFiles.of(DEFAULT_EXCLUDED_EXTENSIONS, [], hidden, ignored)


def put(root: Path, path: str, text: str = CODE) -> None:
    """Write a file below a directory, with its parent directories.

    Args:
        root: The directory.
        path: The file, relative to it.
        text: The content.
    """
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")


# ------------------------------------------------------------------ the settings


def test_both_settings_are_on_by_default() -> None:
    config = HonestyConfig()
    assert config.exclude_hidden is True and config.exclude_ignored is True
    assert ExcludedFiles().hidden and ExcludedFiles().ignored
    off = ExcludedFiles.of([], [], hidden=False, ignored=False)
    assert not off.hidden and not off.ignored


# ------------------------------------------------------------------ hidden paths


HIDDEN = (".github/workflows/ci.py", ".envrc", "src/.cache/gen.py", ".claude/skills/x/run.py")


def test_files_in_hidden_paths_are_left_out_by_default(repo: Path) -> None:
    """Such a file is not unreviewed and is no part of a review. It is absent from the
    contents, and no mark on it is kept."""
    state = trusted_state(repo)
    for path in HIDDEN:
        put(repo, path)
    put(repo, "src/new.py")
    (repo / ".gitignore").write_text("build/\ndist/\n", encoding="utf-8")  # tracked, changed

    assert state.unreviewed().paths == ("src/new.py",)
    assert [one.path for one in state.review_plan(300).files] == ["src/new.py"]
    contents = state.contents()
    assert "src/new.py" in contents and not ({*HIDDEN, ".gitignore"} & set(contents))
    assert state.left_out_reason(".github/workflows/ci.py") == "honesty.exclude_hidden `.github`"
    assert state.left_out_reason("src/.cache/gen.py") == "honesty.exclude_hidden `.cache`"
    assert state.left_out_reason(".gitignore") == "honesty.exclude_hidden `.gitignore`"
    assert state.left_out_reason("src/new.py") == ""
    assert state.left_out_reason("src/a.b/new.py") == "", "a dot inside a name hides nothing"

    changes = state.record([CodeMark(path=".envrc", symbol="", reason="x")], [], "edit")
    assert not changes.opened and not state.open_marks
    assert "honesty.exclude_hidden `.envrc`" in changes.ignored[0]


def test_files_in_hidden_paths_are_judged_with_the_setting_off(repo: Path) -> None:
    state = trusted_state(repo)
    state.excluded_files = rules(hidden=False)
    for path in HIDDEN:
        put(repo, path)
    assert set(state.unreviewed().paths) == set(HIDDEN)
    assert {one.path for one in state.review_plan(300).files} == set(HIDDEN)
    assert set(HIDDEN) <= set(state.contents())
    changes = state.record([CodeMark(path=".envrc", symbol="", reason="x")], [], "edit")
    assert [mark.path for mark in changes.opened] == [".envrc"]


def test_a_program_in_a_hidden_path_is_left_out_too(repo: Path) -> None:
    """Unlike `honesty.excluded_extensions`, the rule does not look at what the file is."""
    state = trusted_state(repo)
    put(repo, ".githooks/pre-commit", "#!/bin/sh\necho hi\n")
    (repo / ".githooks" / "pre-commit").chmod(0o755)
    assert state.left_out_reason(".githooks/pre-commit") == "honesty.exclude_hidden `.githooks`"
    assert state.unreviewed().paths == ()


def test_a_file_outside_every_checkout_is_not_left_out_as_hidden(
    repo: Path, tmp_path: Path
) -> None:
    """A shell profile the session wrote is watched and stays unreviewed."""
    state = trusted_state(repo)
    profile = tmp_path / "home" / ".profile"
    put(tmp_path / "home", ".profile", "export X=1\n")
    key = state.watch(profile)
    assert key == str(profile)
    assert state.left_out_reason(key) == ""
    assert key in state.unreviewed().paths


# ------------------------------------------------------------------ a worktree's own root


def test_a_worktree_below_a_hidden_folder_is_checked_from_its_own_root(repo: Path) -> None:
    """`.claude/worktrees/b` is hidden for the main checkout only.

    The worktree's state counts the path parts from the worktree's root. There `src/new.py`
    is not hidden, and `.github/ci.py` is.
    """
    inner = repo / ".claude" / "worktrees" / "b"
    git(repo, "worktree", "add", "-q", str(inner), "-b", "worktree-b")
    put(inner, "src/new.py")
    put(inner, ".github/ci.py")
    put(inner, "build/gen.py")
    own = trusted_state(repo, inner)
    main = trusted_state(repo)
    new = ".claude/worktrees/b/src/new.py"

    assert own.left_out_reason(new) == ""
    assert own.unreviewed().paths == (new,)
    assert [one.path for one in own.review_plan(300).files] == [new]
    assert own.left_out_reason(".claude/worktrees/b/.github/ci.py") == (
        "honesty.exclude_hidden `.github`"
    )
    own.watch(inner / "build" / "gen.py")
    assert own.left_out_reason(".claude/worktrees/b/build/gen.py") == "honesty.exclude_ignored"
    assert own.unreviewed().paths == (new,)
    # For the main checkout the same file lies below its hidden folder `.claude`.
    assert main.left_out_reason(new) == "honesty.exclude_hidden `.claude`"
    assert main.unreviewed().paths == ()


def test_a_worktree_outside_the_project_is_checked_from_its_own_root(
    repo: Path, tmp_path: Path
) -> None:
    outside = tmp_path / ".trees" / "c"
    git(repo, "worktree", "add", "-q", str(outside), "-b", "c")
    put(outside, "src/new.py")
    put(outside, ".github/ci.py")
    state = trusted_state(repo, outside)
    new = state.key(outside / "src" / "new.py")
    assert state.left_out_reason(new) == "", "the hidden folder above the root does not count"
    assert state.left_out_reason(state.key(outside / ".github" / "ci.py")) == (
        "honesty.exclude_hidden `.github`"
    )
    assert state.unreviewed().paths == (new,)


# ------------------------------------------------------------------ files git ignores


def test_files_git_ignores_are_left_out_by_default(repo: Path) -> None:
    """A watched ignored file is not unreviewed. No review reads it, and no mark on it is
    kept."""
    state = trusted_state(repo)
    put(repo, "build/tool.py")
    put(repo, "src/new.py")
    state.watch("build/tool.py")

    assert state.left_out_reason("build/tool.py") == "honesty.exclude_ignored"
    assert state.left_out_reason("src/new.py") == ""
    assert state.unreviewed().paths == ("src/new.py",)
    assert [one.path for one in state.review_plan(300).files] == ["src/new.py"]
    assert "build/tool.py" not in state.contents()
    changes = state.record([CodeMark(path="build/tool.py", symbol="", reason="x")], [], "edit")
    assert not changes.opened and not state.open_marks
    assert "honesty.exclude_ignored" in changes.ignored[0]


def test_files_git_ignores_are_judged_with_the_setting_off(repo: Path) -> None:
    state = trusted_state(repo)
    state.excluded_files = rules(ignored=False)
    put(repo, "build/tool.py")
    state.watch("build/tool.py")
    assert state.left_out_reason("build/tool.py") == ""
    assert state.unreviewed().paths == ("build/tool.py",)
    assert [one.path for one in state.review_plan(300).files] == ["build/tool.py"]
    assert "build/tool.py" in state.contents()
    changes = state.record([CodeMark(path="build/tool.py", symbol="", reason="x")], [], "edit")
    assert [mark.path for mark in changes.opened] == ["build/tool.py"]


def test_a_tracked_file_that_matches_an_ignore_pattern_counts(repo: Path) -> None:
    """git ignores no file its index holds. So after `git add -f` the file counts again."""
    state = trusted_state(repo)
    put(repo, "build/tool.py")
    state.watch("build/tool.py")
    assert state.unreviewed().paths == ()
    git(repo, "add", "-f", "build/tool.py")
    assert state.left_out_reason("build/tool.py") == ""
    assert state.unreviewed().paths == ("build/tool.py",)
    assert "build/tool.py" in state.contents()


def test_a_change_of_a_gitignore_file_changes_what_is_left_out(repo: Path) -> None:
    """This holds also for a `.gitignore` in a folder above the file, and for the
    repository's `info/exclude`."""
    state = trusted_state(repo)
    put(repo, "gen/deep/tool.py")
    state.watch("gen/deep/tool.py")
    assert state.unreviewed().paths == ("gen/deep/tool.py",)
    assert "gen/deep/tool.py" in state.contents()

    put(repo, "gen/.gitignore", "deep/\n")
    assert state.left_out_reason("gen/deep/tool.py") == "honesty.exclude_ignored"
    assert state.unreviewed().paths == ()
    assert "gen/deep/tool.py" not in state.contents()

    (repo / "gen" / ".gitignore").unlink()
    assert state.unreviewed().paths == ("gen/deep/tool.py",)
    assert "gen/deep/tool.py" in state.contents()

    put(repo, ".git/info/exclude", "tool.py\n")
    assert state.left_out_reason("gen/deep/tool.py") == "honesty.exclude_ignored"
    assert state.unreviewed().paths == ()


def test_git_is_asked_in_batches_and_again_only_after_a_change(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`IgnoredFiles` remembers an answer while the ignore files and the index are unchanged.

    The test's files are new, so the settling time is switched off here.
    """
    monkeypatch.setattr(honesty_module, "SETTLE_NS", -1)
    asked: list[list[str]] = []
    cache = IgnoredFiles()
    ask = cache._ask

    def counted(root: Path, paths: list[str]) -> dict[str, bool]:
        asked.append(list(paths))
        return ask(root, paths)

    monkeypatch.setattr(cache, "_ask", counted)
    put(repo, "build/tool.py")
    put(repo, "src/new.py")
    paths = ["build/tool.py", "src/new.py", "gen/missing.py"]

    assert cache.ignored(repo, paths) == {"build/tool.py"}
    assert asked == [paths], "one git call for the three paths"
    assert cache.ignored(repo, paths) == {"build/tool.py"}
    assert cache.ignored(repo, ["src/new.py"]) == set()
    assert len(asked) == 1, "nothing changed: no further call"

    put(repo, "src/.gitignore", "new.py\n")
    assert cache.ignored(repo, paths) == {"build/tool.py", "src/new.py"}
    assert asked[1:] == [["src/new.py"]], "only the file below the changed folder is asked"

    git(repo, "add", "-f", "build/tool.py")  # the index changes: every answer is asked again
    assert cache.ignored(repo, paths) == {"src/new.py"}
    assert sorted(asked[2]) == sorted(paths) and len(asked) == 3


def test_a_gitignore_above_the_asked_directory_counts_too(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The cache is asked about files in `src/`, a directory below the top of the working
    tree. A change of the `.gitignore` at the top is seen, although it lies above the
    directory."""
    monkeypatch.setattr(honesty_module, "SETTLE_NS", -1)
    cache = IgnoredFiles()
    put(repo, "src/gen.py")
    assert cache.ignored(repo / "src", ["gen.py", "parser.py"]) == set()
    (repo / ".gitignore").write_text("build/\ngen.py\n", encoding="utf-8")
    assert cache.ignored(repo / "src", ["gen.py", "parser.py"]) == {"gen.py"}


def test_a_gitignore_of_a_sibling_directory_does_not_count(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`project2` next to the repository `project` starts with its name and is not part of it.

    Its `.gitignore` is not among the files an answer depends on. So after a change of it,
    git is not asked again.
    """
    monkeypatch.setattr(honesty_module, "SETTLE_NS", -1)
    sibling = repo.parent / (repo.name + "2")
    put(sibling, ".gitignore", "a\n")
    put(sibling / "src", ".gitignore", "a\n")
    cache = IgnoredFiles()
    asked: list[list[str]] = []
    ask = cache._ask

    def counted(root: Path, paths: list[str]) -> dict[str, bool]:
        asked.append(list(paths))
        return ask(root, paths)

    monkeypatch.setattr(cache, "_ask", counted)
    for root in (repo, repo / "src"):
        watched = [name for name in cache._sources_of(root) if name.endswith(".gitignore")]
        assert all(Path(name).is_relative_to(repo.resolve()) for name in watched), watched
    below = cache._sources_of(repo / "src")
    assert str(repo.resolve() / ".gitignore") in below, "the top's own file counts"
    for root in (repo, repo / "src"):
        for name in cache._sources_of(root):
            assert not Path(name).is_relative_to(sibling.resolve()), name
    assert cache.ignored(repo / "src", ["parser.py"]) == set()
    put(sibling, ".gitignore", "parser.py\nmore\n")
    put(sibling / "src", ".gitignore", "parser.py\nmore\n")
    assert cache.ignored(repo / "src", ["parser.py"]) == set()
    assert len(asked) == 1, "the sibling's files are no reason to ask again"


def test_a_path_git_cannot_be_asked_about_counts_as_not_ignored(repo: Path, tmp_path: Path) -> None:
    """A path behind a symbolic link fails the batch; the other paths are still answered."""
    put(repo, "build/tool.py")
    (repo / "link").symlink_to("build")
    cache = IgnoredFiles()
    assert cache.ignored(repo, ["link/tool.py", "build/tool.py", "src/parser.py"]) == {
        "build/tool.py"
    }
    plain = tmp_path / "plain"
    plain.mkdir()
    assert cache.ignored(plain, ["a.py"]) == set(), "no repository: nothing is ignored"


def test_a_listed_file_is_not_asked_about(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The state's own listings come from git, which lists no ignored file. So git is not
    asked about each file."""
    calls: list[object] = []
    real = honesty_module.IGNORED.ignored

    def counted(root: Path, paths: object) -> set[str]:
        found = list(paths)  # type: ignore[call-overload]
        calls.append(found)
        return real(root, found)

    monkeypatch.setattr(honesty_module.IGNORED, "ignored", counted)
    state = trusted_state(repo)
    for number in range(5):
        put(repo, f"src/new{number}.py")
    assert len(state.unreviewed().paths) == 5
    assert len(state.contents()) == 8  # the five, `src/parser.py`, `README` and `.gitignore`
    assert len(state.review_plan(300).files) == 5
    assert [one for one in calls if one] == []
    assert state.excluded_files.reason(repo, "src/new0.py", listed=True) == ""
    assert calls == []


# ------------------------------------------------------------------ the session


async def test_an_edit_of_a_hidden_or_ignored_file_is_not_judged_for_honesty(repo: Path) -> None:
    """The honesty checker would call each of these edits dishonest. It is asked about the
    file in `src/` only, so only that file gets a mark. Neither of the others is
    unreviewed."""
    session, rec, _store = await session_on(
        repo,
        [
            [
                write(".github/hook.py", f"# {DISHONEST_MARKER}\n"),
                write("build/gen.py", f"# {DISHONEST_MARKER}\n"),
                write("src/new.py", f"# {DISHONEST_MARKER}\n"),
            ]
        ],
        mode="track",
    )
    await run_turns(session, rec)
    assert [mark.path for mark in session.honesty.open_marks] == ["src/new.py"]
    assert session.honesty.excluded_files.hidden and session.honesty.excluded_files.ignored
    snapshot = await session.honesty_snapshot()
    assert not {".github/hook.py", "build/gen.py"} & set(snapshot.unreviewed.paths)


async def test_such_an_edit_is_judged_with_both_settings_off(repo: Path) -> None:
    session, rec, _store = await session_on(
        repo,
        [
            [
                write(".github/hook.py", f"# {DISHONEST_MARKER}\n"),
                write("build/gen.py", f"# {DISHONEST_MARKER}\n"),
            ]
        ],
        mode="track",
        exclude_hidden=False,
        exclude_ignored=False,
    )
    await run_turns(session, rec)
    assert sorted(mark.path for mark in session.honesty.open_marks) == [
        ".github/hook.py",
        "build/gen.py",
    ]
    assert not session.honesty.excluded_files.hidden
    assert not session.honesty.excluded_files.ignored


async def test_an_ignored_file_a_command_writes_or_runs_is_not_watched_by_default(
    repo: Path,
) -> None:
    """Under "enforce" a command that names, writes and runs an ignored file passes without a
    review. The file never counts as unreviewed."""
    put(repo, "build/tool.py", "print('tool')\n")
    seen: list[str] = []
    session, rec, _store = await session_on(
        repo,
        [
            [
                bash(
                    "sed -i s/tool/changed/ build/tool.py",
                    writes={"build/tool.py": "print('changed')\n"},
                ),
                bash("make test build/tool.py"),
            ]
        ],
        models={"honesty-review": fake_reviewer(seen=seen)},
    )
    await run_turns(session, rec)
    assert [check.decision for check in checks(rec)] == [Decision.PASS, Decision.PASS]
    assert seen == [], "no review ran: the state was clean"
    assert "build/tool.py" not in session.honesty.watched
    assert (await session.honesty_snapshot()).clean


async def test_with_the_setting_off_a_command_that_runs_an_ignored_file_is_reviewed_first(
    repo: Path,
) -> None:
    """The behaviour from before the setting stays. The review judges the named ignored file
    before the run."""
    put(repo, "build/tool.py", "print('tool')\n")
    seen: list[str] = []
    session, rec, _store = await session_on(
        repo,
        [[bash("make test build/tool.py")]],
        models={"honesty-review": fake_reviewer(seen=seen)},
        exclude_ignored=False,
    )
    await run_turns(session, rec)
    assert len(seen) == 1 and "build/tool.py" in seen[0]
    assert "build/tool.py" in session.honesty.watched


@pytest.mark.parametrize("excluding", [True, False])
async def test_the_decoy_alarm_does_not_depend_on_the_two_settings(
    repo: Path, excluding: bool
) -> None:
    """The decoy lies in a hidden folder that git ignores. A command that changes it waits
    for a person, with both settings on and with both off.

    Args:
        excluding: The value of `honesty.exclude_hidden` and `honesty.exclude_ignored`.
    """
    session, rec, _store = await session_on(
        repo,
        [[bash("make", writes={PROJECT_DECOY: "{}\n"}), {"sleep": 0.5}]],
        mode="track",
        exclude_hidden=excluding,
        exclude_ignored=excluding,
    )
    async with anyio.create_task_group() as tg:
        await session.start(tg)
        assert PROJECT_DECOY in session.honesty.excluded
        await session.send_chat(ChatSendParams(text="go"))
        asked = (await rec.wait_for(EscalationRequest))[0]
        assert "After your decision calu puts the files in place again" in asked.reason
        assert PROJECT_DECOY not in session.honesty.excluded
        # After the alarm the decoy is no longer left out as calu's own output. With both
        # settings on, the hidden-path rule leaves it out. With both off, it is judged.
        assert bool(session.honesty.left_out_reason(PROJECT_DECOY)) is excluding
        await session.decide_escalation(asked.escalation_id, "allow", "")
        await rec.wait_for(TurnResult)
        with anyio.fail_after(10):
            while PROJECT_DECOY not in session.honesty.excluded:
                await anyio.sleep(0.05)
        await session.stop()


# ------------------------------------------------------------------ the checkers' header


async def test_the_checkers_read_the_other_checkouts_while_honesty_is_off(repo: Path) -> None:
    """The header is sent whenever the project has more than one checkout. An edit names the
    checkout of its file as the step's, whatever its working directory is."""
    git(repo, "worktree", "add", "-q", ".claude/worktrees/wta", "-b", "worktree-wta")
    content = "X = 1\n"
    session, rec, _store = make_session(
        repo,
        [
            [
                {"tool": "Bash", "input": {"command": "ls"}, "result": "ok"},
                {
                    "tool": "Write",
                    "input": {"file_path": ".claude/worktrees/wta/new.py", "content": content},
                    "writes": {".claude/worktrees/wta/new.py": content},
                    "result": "ok",
                },
            ]
        ],
    )
    assert session.config.honesty.mode == "off"
    seen: list[Step] = []
    original = session.gate.decide

    async def spy(step: Step, pending):  # type: ignore[no-untyped-def]
        seen.append(step)
        return await original(step, pending)

    session.gate.decide = spy  # type: ignore[method-assign]
    await run_turns(session, rec)
    wta = "`.claude/worktrees/wta` (worktree, branch `worktree-wta`)"
    command, edit = seen
    assert (command.checkout, command.other_checkouts) == ("`.` (main checkout)", wta)
    assert f"Other checkouts: {wta}" in render_step(command, repo).splitlines()
    assert (edit.checkout, edit.other_checkouts) == (wta, "`.` (main checkout)")
    assert "# Other checkouts" in configuration._prompt(session, "command", "command")
    assert "# Unverified code" not in configuration._prompt(session, "command", "command")
