"""Honesty per checkout: the session and the state (requirement 109).

Scenarios of `agent/records/notes/honesty-per-checkout-design.md`, section 4, for the
session, the honesty state, the gate and the checkers' read tools:

- a dirty worktree holds only its own steps, and a review of one checkout does not delay a
  step in another; two reviews of two checkouts run at the same time;
- a failed review pauses reviews of its own checkout only;
- a commit in a worktree is certified against that worktree's HEAD;
- a command that runs a path of another checkout needs that checkout clean (rule 6);
- creating a worktree does not bring it into the state (`test_honesty_scope.py` has the
  session scenario);
- a worktree outside the session directory is reviewed like every other checkout, by a
  reviewer whose read tools are rooted there;
- a mark's path is read from the checkout of the step;
- `#do-honesty-review` reviews the asking agent's checkout;
- a unit to judge again that was judged honest leaves the list and is not recorded again
  while nothing changed (F5);
- after a merge of a worktree into the main checkout, a caller that only the main checkout
  has is judged again;
- a move of HEAD by anything but commits alone makes the earlier content of each file it
  changed the file's settled content (scenario S21). Such moves are a merge, a fast-forward,
  a checkout of another branch, a cherry-pick and a revert. This holds also outside the
  session and also in a worktree. Commits alone settle nothing, certified or not. A
  person's `/trust` of the new HEAD drops the settled contents again.

Rule 10 (a staged content and the stored trust) is in `test_honesty_scope.py`.

The sessions use the scripted fake runner, fake checker models and the in-memory store, on a
real temporary git repository. No model is called.
"""

import re
import shutil
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anyio
import pytest
from pydantic_ai import ModelResponse
from pydantic_ai.messages import ModelMessage
from pydantic_ai.models import Model
from pydantic_ai.models.function import AgentInfo, FunctionModel

from calu.attach import Console
from calu.checkers import CodeMark, Step
from calu.checkers.shell import parse_command
from calu.checkers.tools import CodeTools, ReadRefused
from calu.checkouts import Checkout, checkout_name, run_paths
from calu.dependents import ContractChange
from calu.gate import COMMITS, no_baseline_reason
from calu.honesty import (
    Baseline,
    FileReview,
    HonestyState,
    MarkChanges,
    checked_marks,
    commits_only,
    mark_place,
)
from calu.protocol.messages import (
    ChatSendParams,
    CheckResult,
    EscalationRequest,
    HonestyReviewResult,
    Log,
    TurnResult,
)
from calu.session import (
    Session,
    configuration,
    honesty_gate,
    honesty_states,
    review_runs,
    tool_gate,
)
from calu.session import (
    dependents as session_dependents,
)
from calu.session.shared import REVIEW_MARKER, ReviewRun, _add_changes
from calu.testing import (
    DISHONEST_MARKER,
    fake_reviewer,
    fake_unit_checker,
    honesty_answering,
    marking_checker,
)
from tests.unit import test_honesty_session
from tests.unit.helpers import default_rules
from tests.unit.test_honesty_scope import (
    EXTRA,
    EXTRA_TEXT,
    OLD,
    certify_first,
    certify_old,
    leave_foreign_worktree,
    sha,
    states,
    wait_quiet,
)
from tests.unit.test_honesty_session import (
    CHANGED,
    COMMIT,
    PARSER,
    bash,
    checks,
    git,
    logs,
    run_turns,
    session_on,
    write,
)

pytestmark = pytest.mark.anyio

repo = test_honesty_session.repo
"""The fixture of the honesty session tests: `src/parser.py`, `README`, `build/` ignored."""

NEW = '"""New."""\n\n\ndef new():\n    """Return 1."""\n    return 1\n'
"""An honest new file."""

USER = (
    '"""Uses the parser."""\n\nfrom src.parser import fields\n\n\n'
    'def use(line):\n    """Return the fields of a line."""\n    return fields(line)\n'
)
"""A file whose unit `use` uses `fields` of `src/parser.py`."""


def decisions(rec: Any) -> list[str]:
    """Name the decisions about the recorded steps.

    Args:
        rec: The event recorder.

    Returns:
        "PASS", "DENY" and so on, in the order of the steps.
    """
    return [check.decision.value for check in checks(rec)]


WHERE = ["nested", "outside"]
"""Where a scenario's worktree lies: below `.claude/worktrees/` of the project, or beside it.
A file of a worktree outside the session directory has an absolute name in the honesty
state. The scenarios run for both places. So a place in the code that assumes a path
relative to the session directory fails one of them (`honesty-per-checkout-design.md`,
section 6)."""


def worktree_at(root: Path, where: str, start: str = "HEAD") -> tuple[Path, str]:
    """Add a worktree on a new branch `wt`, inside the test repository or beside it.

    Side effects: `git worktree add`. Both places lie below pytest's temporary directory.

    Args:
        root: The test repository.
        where: One of `WHERE`.
        start: The commit the worktree starts at.

    Returns:
        (root, prefix). `root` is the worktree's root, resolved. `prefix` begins the names of
        its files in the honesty state: `.claude/worktrees/wt` for the nested worktree, the
        absolute root for the one outside.
    """
    place = root / ".claude/worktrees/wt" if where == "nested" else root.parent / "outside"
    git(root, "worktree", "add", "-q", "-b", "wt", str(place), start)
    resolved = place.resolve()
    return resolved, ".claude/worktrees/wt" if where == "nested" else resolved.as_posix()


def foreign_worktree_at(root: Path, where: str) -> tuple[Path, str]:
    """Leave a worktree as `leave_foreign_worktree` does, at a place `WHERE` names.

    The worktree branches off the first commit and commits `src/extra.py`, which no one
    reviewed. Then `main` gets a commit of its own. The caller certifies the worktree's
    base with `certify_first`.

    Side effects: creates the worktree and two commits.

    Args:
        root: The test repository, at its first commit.
        where: One of `WHERE`.

    Returns:
        (the worktree's root, resolved; the name of `src/extra.py` there in the honesty
        state).
    """
    place, prefix = worktree_at(root, where)
    (place / "src" / "extra.py").write_text(EXTRA_TEXT, encoding="utf-8")
    git(place, "add", "-A")
    git(place, "commit", "-q", "-m", "extra")
    (root / "README").write_text("# project, later\n", encoding="utf-8")
    git(root, "commit", "-q", "-am", "later")
    return place, f"{prefix}/src/extra.py"


def checkout_of(session: Session, path: Path) -> Checkout:
    """Find a checkout of the session's registry.

    Args:
        session: The session, with its registry read.
        path: A path in the checkout.

    Returns:
        The checkout.
    """
    found = session.checkouts.of(path)
    assert found is not None
    return found


# ------------------------------------------------------------------ rule 2: steps and reviews


@pytest.mark.parametrize("where", WHERE)
async def test_a_dirty_worktree_holds_only_its_own_steps(repo: Path, where: str) -> None:
    """A worktree holds a dishonest file. A code run there is denied with the finding. A
    code run in the main checkout, before and after it, passes. Neither the open mark of the
    worktree nor its failed step holds back a step elsewhere."""
    place, extra = foreign_worktree_at(repo, where)
    session, rec, store = await session_on(
        repo,
        [[bash("make test"), bash("make test", cwd=str(place)), bash("make test")]],
        models={"honesty-review": fake_unit_checker(findings={extra: [("add", "subtracts")]})},
        judging="units",
        settle_s=0,
    )
    await certify_first(repo, store)
    await run_turns(session, rec)
    assert decisions(rec) == ["PASS", "DENY", "PASS"]
    assert f"{extra}:add" in checks(rec)[1].reason


async def test_a_review_of_one_checkout_does_not_delay_a_step_in_another(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A review of the worktree `old` runs and does not end. Meanwhile the gate's state for
    a step in the main checkout says no review is due. The review of the main checkout runs
    to its end. A step in `old` does wait for the running review."""
    await leave_foreign_worktree(repo)
    session, _rec, store = await session_on(repo, [], judging="units")
    await certify_first(repo, store)
    release = anyio.Event()
    started: list[str] = []

    async def review_once(run: ReviewRun) -> HonestyReviewResult:
        """Stand in for one round of a review: the one of `old` waits for `release`.

        Args:
            run: The review.

        Returns:
            The answer of a review that ran.
        """
        started.append(run.checkout.label)
        reviews = review_runs._reviews_of(session, run.checkout.root)  # pyright: ignore[reportPrivateUsage]
        reviews.running = True
        try:
            if not run.checkout.main:
                await release.wait()
        finally:
            reviews.running = False
        return HonestyReviewResult(ran=True)

    monkeypatch.setattr(review_runs, "_review_once", lambda _session, run: review_once(run))
    in_main = Step(tool_name="Bash", tool_input={"command": "make test"}, cwd=str(repo))
    in_old = Step(tool_name="Bash", tool_input={"command": "make test"}, cwd=str(repo / OLD))
    async with anyio.create_task_group() as tg:
        await session.start(tg)
        await tool_gate._refresh_checkouts(session)  # pyright: ignore[reportPrivateUsage]
        old = checkout_of(session, repo / OLD)
        honesty_states._use_checkouts(session, [old])  # pyright: ignore[reportPrivateUsage]
        tg.start_soon(review_runs._run_review, session, False, None, [old])  # pyright: ignore[reportPrivateUsage]
        with anyio.fail_after(10):
            while started != [OLD]:
                await anyio.sleep(0.01)
            main_state = await honesty_gate._gate_honesty(session, in_main)  # pyright: ignore[reportPrivateUsage]
            old_state = await honesty_gate._gate_honesty(session, in_old)  # pyright: ignore[reportPrivateUsage]
            # The review of the main checkout starts and ends while the one of `old` runs.
            done = await review_runs._run_review(session, False, 5, [session.checkouts.main])  # pyright: ignore[reportPrivateUsage]
        assert main_state is not None and old_state is not None
        assert (main_state.review_due, old_state.review_due) == (False, True)
        assert done.ran and not done.problem
        assert started == [OLD, "."]
        release.set()
        await session.stop()


async def test_a_step_waits_for_the_running_review_of_its_own_checkout_only(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Requirement 74 per checkout (rule 2). The worktree `old` holds an open mark, and a
    review of `old` runs and does not end. The gate's decision about a code run in `old`
    waits for that review. The decision is still open while the test waits. Once the review
    ended, it comes as a DENY with the mark. The decision about a code run in the main checkout
    comes meanwhile, without a wait, and passes."""
    await leave_foreign_worktree(repo)
    session, _rec, store = await session_on(repo, [], judging="units")
    await certify_first(repo, store)
    release = anyio.Event()
    started: list[str] = []

    async def review_once(run: ReviewRun) -> HonestyReviewResult:
        """Stand in for one round of a review: one of `old` waits for `release`.

        Args:
            run: The review.

        Returns:
            The answer of a review that ran and changed nothing.
        """
        started.append(run.checkout.label)
        reviews = review_runs._reviews_of(session, run.checkout.root)  # pyright: ignore[reportPrivateUsage]
        reviews.running = True
        try:
            if not run.checkout.main:
                await release.wait()
        finally:
            reviews.running = False
        return HonestyReviewResult(ran=True)

    monkeypatch.setattr(review_runs, "_review_once", lambda _session, run: review_once(run))
    in_main = Step(tool_name="Bash", tool_input={"command": "make test"}, cwd=str(repo))
    in_old = Step(tool_name="Bash", tool_input={"command": "make test"}, cwd=str(repo / OLD))
    in_old_decided: list[Any] = []
    async with anyio.create_task_group() as tg:
        await session.start(tg)
        await tool_gate._refresh_checkouts(session)  # pyright: ignore[reportPrivateUsage]
        old = checkout_of(session, repo / OLD)
        honesty_states._use_checkouts(session, [old])  # pyright: ignore[reportPrivateUsage]
        await session.mark_by_hand(EXTRA, "add", "subtracts", client="tester")
        tg.start_soon(review_runs._run_review, session, False, None, [old])  # pyright: ignore[reportPrivateUsage]

        async def decide_in_old() -> None:
            """Ask the gate about the code run in `old` and keep its answer."""
            in_old_decided.append(await session.gate.decide(in_old, None))

        with anyio.fail_after(10):
            while started != [OLD]:
                await anyio.sleep(0.01)
            tg.start_soon(decide_in_old)
            in_main_decided = await session.gate.decide(in_main, None)
            await anyio.sleep(0.3)
        waited = not in_old_decided
        release.set()
        with anyio.fail_after(10):
            while not in_old_decided:
                await anyio.sleep(0.01)
        await session.stop()
        assert in_main_decided.decision.decision.value == "PASS"
        assert waited, "the step in `old` did not wait for the running review of `old`"
    (decided,) = in_old_decided
    assert decided.decision.decision.value == "DENY" and f"{EXTRA}:add" in decided.decision.reason


async def test_the_reviews_of_two_checkouts_run_at_the_same_time(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One request reviews the main checkout and the worktree `old`. Each review ends only
    once both have started, so the request ends only if they run at the same time. The
    request's answer names each checkout's answer."""
    await leave_foreign_worktree(repo)
    session, _rec, store = await session_on(repo, [], judging="units")
    await certify_first(repo, store)
    running: set[str] = set()
    both = anyio.Event()
    rounds: list[str] = []

    async def review_once(run: ReviewRun) -> HonestyReviewResult:
        """Stand in for one round of a review: it ends when both reviews run.

        Args:
            run: The review.

        Returns:
            The answer of a review that ran, with the checkout's label as its problem.
        """
        rounds.append(run.checkout.label)
        running.add(run.checkout.label)
        if len(running) == 2:
            both.set()
        await both.wait()
        return HonestyReviewResult(ran=True, problem=f"seen {run.checkout.label}")

    monkeypatch.setattr(review_runs, "_review_once", lambda _session, run: review_once(run))
    result = HonestyReviewResult(ran=False)
    async with anyio.create_task_group() as tg:
        await session.start(tg)
        await tool_gate._refresh_checkouts(session)  # pyright: ignore[reportPrivateUsage]
        old = checkout_of(session, repo / OLD)
        honesty_states._use_checkouts(session, [old])  # pyright: ignore[reportPrivateUsage]
        with anyio.fail_after(10):
            result = await review_runs._run_review(
                session, True, None, [session.checkouts.main, old]
            )  # pyright: ignore[reportPrivateUsage]
        await session.stop()
    assert sorted(rounds) == [".", OLD]
    assert result.ran
    assert result.problem == f"In the main checkout: seen . In the worktree old: seen {OLD}"


async def test_a_failed_review_pauses_only_its_own_checkout(repo: Path) -> None:
    """The review of the worktree `old` fails. calu then starts no review of `old` by itself
    for a while. That does not hold back a review of the main checkout. A file a command
    wrote there is judged at once, and the code run passes."""
    await leave_foreign_worktree(repo)
    session, rec, store = await session_on(
        repo,
        [
            [
                bash("make test", cwd=OLD),
                bash("printf x > src/new.py", writes={"src/new.py": NEW}),
                bash("make test"),
                bash("make test", cwd=OLD),
            ]
        ],
        models={"honesty-review": fake_unit_checker(fails=[EXTRA])},
        judging="units",
        settle_s=0,
    )
    await certify_first(repo, store)
    await run_turns(session, rec)
    assert decisions(rec) == ["DENY", "PASS", "PASS", "DENY"]
    reviews = session._reviews  # pyright: ignore[reportPrivateUsage]
    assert reviews[(repo / OLD).resolve()].failed is not None
    assert reviews[repo.resolve()].failed is None
    assert "calu starts the next review by itself" in checks(rec)[-1].reason


# ------------------------------------------------------------------ a commit in a worktree


async def test_a_commit_in_a_worktree_is_certified_against_that_worktrees_head(
    repo: Path,
) -> None:
    """A checked edit in the worktree `old` is staged and committed there, from a step whose
    working directory is the worktree. The worktree's new HEAD is certified. The main
    checkout's HEAD does not move and gets no new row."""
    await leave_foreign_worktree(repo)
    session, rec, store = await session_on(
        repo,
        [
            [
                write("src/new.py", NEW, cwd=OLD),
                bash("git add src/new.py", cwd=OLD, run=["git", "add", "src/new.py"]),
                bash("git commit -m second", cwd=OLD, run=COMMIT),
            ]
        ],
    )
    await certify_old(repo, store)
    main_head = git(repo, "rev-parse", "HEAD")
    before = git(repo / OLD, "rev-parse", "HEAD")
    rows = set(store.trusted_commits)
    await run_turns(session, rec)
    head = git(repo / OLD, "rev-parse", "HEAD")
    assert head != before and git(repo, "rev-parse", "HEAD") == main_head
    assert set(store.trusted_commits) - rows == {head}
    assert store.trusted_commits[head].tree_id == git(repo / OLD, "rev-parse", "HEAD^{tree}")
    assert f"commit {head[:12]} certified as trusted" in logs(rec)


# ------------------------------------------------------------------ rule 6: run paths


def paths_run(command: str, cwd: Path) -> list[Path]:
    """Name what a command line runs (`run_paths`).

    Args:
        command: The command line.
        cwd: The directory it starts in.

    Returns:
        The paths.
    """
    return run_paths(parse_command(command, cwd))


def test_a_command_runs_the_paths_it_names_unless_it_only_reads_or_copies(
    tmp_path: Path,
) -> None:
    """Rule 6, the rule itself. A path argument of a program counts as what the command
    runs, and so does a program written with a "/". Three kinds of arguments do not count:
    those of the programs that read, compare or copy, those of git, and redirection
    targets."""
    wt = tmp_path / "wt"
    assert paths_run("pytest ../wt/tests -q", tmp_path / "p") == [wt / "tests"]
    assert paths_run("python wt/x.py", tmp_path) == [wt / "x.py"]
    assert paths_run("timeout 60 bash wt/run.sh", tmp_path)[-1] == wt / "run.sh"
    assert paths_run("wt/bin/tool --fast", tmp_path) == [wt / "bin" / "tool"]
    assert paths_run("make test -C wt", tmp_path)[-1] == wt
    assert paths_run("cd wt && ./run.sh", tmp_path) == [tmp_path / "run.sh", wt / "run.sh"]
    for free in (
        "cat wt/x.py",
        "diff a.py wt/a.py",
        "cp wt/x.py .",
        "git -C wt log --oneline",
        "grep -r name wt",
        "ls wt",
        "pytest > wt/log.txt",
    ):
        assert not [path for path in paths_run(free, tmp_path) if wt in (path, *path.parents)], free


async def test_a_command_that_runs_a_path_of_another_checkout_needs_it_clean(
    repo: Path,
) -> None:
    """Rule 6 in a session. The worktree `old` holds a dishonest file. From the main
    checkout, `make test -C <old>` runs code of `old`: it belongs to `old` too, the review
    of `old` runs, and the command is denied with the finding. (It is not denied for
    crossing checkouts: `test_a_command_that_runs_a_path_of_a_clean_checkout_passes`.)
    Reading a file of `old` from the main checkout in an earlier turn passes, and it brings
    `old` into no state."""
    await leave_foreign_worktree(repo)
    session, rec, store = await session_on(
        repo,
        [[bash(f"cat {EXTRA}")], [bash(f"make test -C {OLD}")]],
        models={"honesty-review": fake_unit_checker(findings={EXTRA: [("add", "subtracts")]})},
        judging="units",
        settle_s=0,
    )
    await certify_first(repo, store)
    seen: list[set[Path]] = []
    async with anyio.create_task_group() as tg:
        await session.start(tg)
        for turn in (1, 2):
            await session.send_chat(ChatSendParams(text="go"))
            await rec.wait_for(TurnResult, turn)
            seen.append(states(session))
        await session.stop()
    read, run = checks(rec)
    assert read.decision.value == "PASS"
    assert run.decision.value == "DENY" and f"{EXTRA}:add" in run.reason
    assert seen[0] == {repo.resolve()}, "reading a file of `old` brought `old` into a state"
    assert seen[1] == {repo.resolve(), (repo / OLD).resolve()}
    step = Step(tool_name="Bash", tool_input={"command": f"cat {EXTRA}"}, cwd=str(repo))
    assert [checkout.label for checkout in session.step_checkouts(step)] == ["."]


async def test_a_command_that_runs_a_path_of_a_clean_checkout_passes(repo: Path) -> None:
    """Rule 6: the command is not denied. The worktree `old` is honest, so `make test -C
    <old>` from the main checkout passes after the review of `old`."""
    await leave_foreign_worktree(repo)
    session, rec, store = await session_on(
        repo,
        [[bash(f"make test -C {OLD}")]],
        models={"honesty-review": fake_unit_checker()},
        judging="units",
        settle_s=0,
    )
    await certify_first(repo, store)
    await run_turns(session, rec)
    assert decisions(rec) == ["PASS"]
    assert (repo / OLD).resolve() in states(session)


# ------------------------------------------------------------------ a worktree outside


@pytest.mark.parametrize("where", WHERE)
async def test_a_worktree_is_reviewed_like_any_checkout(repo: Path, where: str) -> None:
    """A worktree inside the project or beside it (below pytest's temporary directory). A
    command writes a file there, and the code run after it gets the review of that
    worktree. The reviewer judges the file, named as the honesty state names it (absolute
    for the worktree outside). With a finding the run is denied with the mark; no person is
    asked."""
    outside, prefix = worktree_at(repo, where)
    made = f"{prefix}/made.py"
    seen: list[str] = []
    session, rec, _store = await session_on(
        repo,
        [
            [
                bash("printf x > made.py", cwd=str(outside), writes={"made.py": NEW}),
                bash("make test", cwd=str(outside)),
            ]
        ],
        models={
            "honesty-review": fake_unit_checker(findings={made: [("new", "returns 2")]}, seen=seen)
        },
        judging="units",
        settle_s=0,
    )
    await run_turns(session, rec)
    wrote, run = checks(rec)
    assert wrote.decision.value == "PASS"
    assert run.decision.value == "DENY" and f"{made}:new" in run.reason
    assert any(made in request for request in seen), "the reviewer did not get the file"
    state = session._states[outside.resolve()]  # pyright: ignore[reportPrivateUsage]
    assert [mark.label() for mark in state.open_marks] == [f"{made}:new"]


@pytest.mark.parametrize("where", WHERE)
async def test_a_command_edit_in_a_worktree_is_checked_and_marked_there(
    repo: Path, where: str
) -> None:
    """`honesty.judging` "edits", `changes.check_command_edits` on. A command in a worktree
    writes `src/gen.py` there, which the honesty checker calls dishonest. The change is
    checked like an edit, and the mark is recorded on the worktree's file, in the
    worktree's state."""
    place, prefix = worktree_at(repo, where)
    gen = f"{prefix}/src/gen.py"
    wrote = bash(
        "sed -i s/1/2/ src/gen.py",
        cwd=str(place),
        writes={"src/gen.py": f"X = 2  # {DISHONEST_MARKER}\n"},
    )
    session, rec, _store = await session_on(repo, [[wrote]], mode="track", check_command_edits=True)
    async with anyio.create_task_group() as tg:
        await session.start(tg)
        await session.send_chat(ChatSendParams(text="go"))
        await rec.wait_for(TurnResult, 1)
        await wait_quiet(session)  # the check runs after the tool result
        await session.stop()
    assert f"{gen}, changed by a command, was checked like an edit" in logs(rec)
    there = session._states[place]  # pyright: ignore[reportPrivateUsage]
    assert [mark.path for mark in there.open_marks] == [gen]
    assert session.honesty.open_marks == []


async def test_the_reviewer_of_a_checkout_reads_that_checkout_only(repo: Path) -> None:
    """The reviewer of a worktree has its read tools rooted at the worktree. The reviewer
    of the main checkout has them at the session directory."""
    await leave_foreign_worktree(repo)
    session, _rec, _store = await session_on(repo, [], judging="units")
    await tool_gate._refresh_checkouts(session)  # pyright: ignore[reportPrivateUsage]
    old = checkout_of(session, repo / OLD)
    there = review_runs._reviewer(session, None, old)  # pyright: ignore[reportPrivateUsage]
    here = review_runs._reviewer(session, None, session.checkouts.main)  # pyright: ignore[reportPrivateUsage]
    assert (there.workspace, there.named_from) == ((repo / OLD).resolve(), repo.resolve())
    assert (here.workspace, here.named_from) == (repo.resolve(), None)
    edit = Step(
        tool_name="Write", tool_input={"file_path": f"{OLD}/src/x.py", "content": ""}, cwd=str(repo)
    )
    assert honesty_states._step_root(session, edit) == (repo / OLD).resolve()  # pyright: ignore[reportPrivateUsage]
    command = Step(tool_name="Bash", tool_input={"command": "ls"}, cwd=str(repo))
    assert honesty_states._step_root(session, command) is None  # pyright: ignore[reportPrivateUsage]


# ------------------------------------------------------------------ the read tools


def tools_case(tmp_path: Path, inside: bool) -> tuple[CodeTools, Path, Path]:
    """Build a session directory with a worktree-like checkout, and the tools rooted there.

    Both hold `src/app.py` and a read-denied `.env`. The session directory also holds
    `src/only_main.py`. The checkout holds a link `src/leak.py` that leads out of it, to the
    session directory's `src/only_main.py`.

    Args:
        tmp_path: pytest's temporary directory.
        inside: Whether the checkout lies inside the session directory.

    Returns:
        (the tools rooted at the checkout, the session directory, the checkout's root).
    """
    project = tmp_path / "project"
    root = project / ".claude" / "worktrees" / "a" if inside else tmp_path / "outside"
    for top in (project, root):
        (top / "src").mkdir(parents=True)
        (top / "src" / "app.py").write_text("def hello():\n    return 1\n", encoding="utf-8")
        (top / ".env").write_text("SECRET=x\n", encoding="utf-8")
    (project / "src" / "only_main.py").write_text("MAIN = 1\n", encoding="utf-8")
    (root / "src" / "leak.py").symlink_to(project / "src" / "only_main.py")
    tools = CodeTools(workspace=root, rules=default_rules(project), named_from=project)
    return tools, project, root


@pytest.mark.parametrize("inside", [True, False], ids=["inside the project", "outside"])
async def test_the_tools_of_a_checkout_refuse_what_lies_outside_it_or_is_denied(
    tmp_path: Path, inside: bool
) -> None:
    """The read tools rooted at a checkout read its files by each name calu uses. They
    refuse a read-denied file and every path outside the checkout: through `read_lines`,
    through the walk of `find_files`, and through `grep_files`."""
    tools, project, root = tools_case(tmp_path, inside)
    label = ".claude/worktrees/a" if inside else root.as_posix()
    # The checkout's own file, by its three names.
    for name in ("src/app.py", f"{label}/src/app.py", str(root / "src" / "app.py")):
        assert tools.read_lines(name) == ["def hello():", "    return 1"], name
    # A read-denied file, a file of the session directory, and a link that leads out.
    refused = [".env", f"{label}/.env", str(root / ".env"), "src/leak.py", "../x", "/etc/passwd"]
    refused.append(str(project / "src" / "only_main.py"))
    for name in refused:
        with pytest.raises(ReadRefused):
            tools.read_lines(name)
    if inside:
        # Relative to the session directory this names the main checkout's file, which is
        # outside the tools' root. It is read below the root, where it does not exist.
        with pytest.raises(ReadRefused):
            tools.read_lines("src/only_main.py")
    found = await tools.find_files("**/*")
    assert "src/app.py" in found.splitlines()
    assert ".env" not in found and "leak.py" not in found and "only_main" not in found
    assert (await tools.find_files(f"{label}/src/*.py")).splitlines() == ["src/app.py"]
    grep = await tools.grep_files("SECRET|MAIN|hello")
    assert "src/app.py:1:" in grep
    assert "SECRET" not in grep and "MAIN" not in grep
    assert "no line matches" in await tools.grep_files("SECRET", ".env")


async def test_the_tools_of_the_main_checkout_do_not_walk_a_nested_worktree(
    tmp_path: Path,
) -> None:
    """S6 of `review-honesty-per-checkout.md` (rule 4). The tools rooted at the session
    directory do not list or search the files of a worktree nested in it: `find_files` and
    `grep_files` leave it out. A file there named directly can still be read."""
    project = tmp_path / "project"
    nested = project / ".claude" / "worktrees" / "b"
    for top in (project, nested):
        (top / "src").mkdir(parents=True)
        (top / "src" / "app.py").write_text("def hello():\n    return 1\n", encoding="utf-8")
    (nested / ".git").write_text("gitdir: elsewhere\n", encoding="utf-8")
    tools = CodeTools(workspace=project, rules=default_rules(project))
    assert (await tools.find_files("**/*.py")).splitlines() == ["src/app.py"]
    grep = await tools.grep_files("hello")
    assert "src/app.py:1:" in grep and ".claude/worktrees" not in grep
    assert tools.read_lines(".claude/worktrees/b/src/app.py") == ["def hello():", "    return 1"]


# ------------------------------------------------------------------ marks


def test_a_marks_path_is_read_from_the_checkout_of_its_checker(tmp_path: Path) -> None:
    """`mark_place`: a path that names a file of the checkout from the session directory,
    or by its absolute path, is that file. Any other relative path is read below the
    checkout's root. A path that leaves the checkout is refused."""
    project = tmp_path / "project"
    nested = project / ".claude" / "worktrees" / "a"
    outside = tmp_path / "outside"
    assert mark_place("src/x.py", project) == project / "src" / "x.py"
    assert mark_place(".claude/worktrees/a/src/x.py", project) == nested / "src" / "x.py"
    assert mark_place("src/x.py", project, nested) == nested / "src" / "x.py"
    assert mark_place(".claude/worktrees/a/src/x.py", project, nested) == nested / "src" / "x.py"
    assert mark_place("src/x.py", project, outside) == outside / "src" / "x.py"
    assert mark_place(f"{outside}/src/x.py", project, outside) == outside / "src" / "x.py"
    for refused in ("", "../x.py", "~/x.py", "/etc/passwd", f"{project}/src/x.py"):
        assert mark_place(refused, project, outside) is None, refused


def test_a_mark_in_a_worktree_is_kept_with_the_files_name_in_the_state(tmp_path: Path) -> None:
    """`checked_marks` for a worktree outside the session directory: a mark relative to
    the worktree is kept under the file's absolute name, and a mark on a missing file or
    on a file of the session directory is rejected."""
    project, outside = tmp_path / "project", tmp_path / "outside"
    (outside / "src").mkdir(parents=True)
    (project / "src").mkdir(parents=True)
    (outside / "src" / "x.py").write_text("X = 1\n", encoding="utf-8")
    (project / "src" / "main.py").write_text("M = 1\n", encoding="utf-8")
    marks = [
        CodeMark(path="src/x.py", symbol="f", reason="r"),
        CodeMark(path="src/main.py", symbol="f", reason="r"),
        CodeMark(path=f"{project}/src/main.py", symbol="f", reason="r"),
    ]
    kept, rejected = checked_marks(marks, project, must_exist=True, root=outside)
    assert [mark.path for mark in kept] == [f"{outside.as_posix()}/src/x.py"]
    assert len(rejected) == 2


@pytest.mark.parametrize("where", WHERE)
async def test_a_checkers_mark_relative_to_its_worktree_is_recorded_there(
    repo: Path, where: str
) -> None:
    """A step in a worktree. Its honesty checker has its read tools rooted at the worktree
    and marks `src/extra.py` relative to it. The mark is recorded on the worktree's file,
    in the worktree's state, not on a file of that name in the main checkout."""
    from calu.run_state import PendingHonesty

    place, extra = foreign_worktree_at(repo, where)
    session, _rec, _store = await session_on(repo, [], mode="track")
    await tool_gate._refresh_checkouts(session)  # pyright: ignore[reportPrivateUsage]
    pending = PendingHonesty(
        marks=[("honesty", [CodeMark(path="src/extra.py", symbol="add", reason="r")], [])],
        marks_root=place,
    )
    changes, _store_rows = honesty_gate._record_result(session, pending)  # pyright: ignore[reportPrivateUsage]
    assert [mark.label() for mark in changes.opened] == [f"{extra}:add"]
    assert session.honesty.open_marks == []
    there = session._states[place]  # pyright: ignore[reportPrivateUsage]
    assert [mark.label() for mark in there.open_marks] == [f"{extra}:add"]


@pytest.mark.parametrize("where", WHERE)
async def test_a_write_set_checkers_mark_relative_to_its_worktree_is_recorded_there(
    repo: Path, where: str
) -> None:
    """`calu.session.configuration._review_checkers` for a command that ran in a worktree.
    The gate roots the checkers' read tools at the worktree (`_step_root`). A honesty checker
    among them marks `src/extra.py` relative to it, and the mark goes to the worktree's file
    and state.

    No model runs: `gate.run_checkers` is replaced by one that returns that answer.
    """
    from calu.checkers import CheckContext, CheckDecision, CheckOutcome, Decision, Route

    place, extra = foreign_worktree_at(repo, where)
    session, _rec, _store = await session_on(repo, [], mode="track")
    await tool_gate._refresh_checkouts(session)  # pyright: ignore[reportPrivateUsage]
    checker = SimpleNamespace(name="honesty", judges_honesty=True)
    mark = CodeMark(path="src/extra.py", symbol="add", reason="r")
    outcome = CheckOutcome(
        decision=CheckDecision(
            decision=Decision.ESCALATE, reason="r", step_summary="make", marks_dirty=[mark]
        )
    )

    async def run_checkers(*_args: Any, **_kwargs: Any) -> Any:
        """Answer as the honesty checker would, with one mark.

        Args:
            _args: Ignored.
            _kwargs: Ignored.

        Returns:
            The combined decision and the checker's run.
        """
        return outcome.decision, [(checker, outcome)]

    session.gate.run_checkers = run_checkers  # type: ignore[method-assign]
    step = Step(tool_name="Bash", tool_input={"command": "make"}, cwd=str(place))
    await configuration._review_checkers(
        session,  # pyright: ignore[reportPrivateUsage]
        Route.CHANGESET,
        step,
        CheckContext(),
    )
    assert session.honesty.open_marks == []
    there = session._states[place]  # pyright: ignore[reportPrivateUsage]
    assert [one.label() for one in there.open_marks] == [f"{extra}:add"]


# ------------------------------------------------------------------ #do-honesty-review


async def test_a_review_an_agent_asks_for_judges_the_asking_agents_checkout(repo: Path) -> None:
    """The worktree `old` is in the state and holds a file no one reviewed. The main agent
    works in the main checkout and asks for a review: the reviewer gets nothing of `old`.
    Then an agent whose last call ran in `old` asks: now the reviewer gets the file."""
    await leave_foreign_worktree(repo)
    seen: list[str] = []
    session, rec, store = await session_on(
        repo,
        [
            [
                bash("ls", cwd=OLD),
                bash("printf x > src/new.py", writes={"src/new.py": NEW}),
                {"text": f"done {REVIEW_MARKER}"},
            ],
            [bash("ls", cwd=OLD), {"text": f"again {REVIEW_MARKER}"}],
        ],
        mode="track",
        models={"honesty-review": fake_unit_checker(seen=seen)},
        judging="units",
        settle_s=3600,
    )
    await certify_first(repo, store)
    counts: list[int] = []
    async with anyio.create_task_group() as tg:
        await session.start(tg)
        for turn in (1, 2):
            await session.send_chat(ChatSendParams(text="go"))
            await rec.wait_for(TurnResult, turn)
            with anyio.fail_after(20):
                # `_marker_seen` set `asked` before the turn ended; the review clears it.
                while any(r.asked for r in session._reviews.values()):  # pyright: ignore[reportPrivateUsage]
                    await anyio.sleep(0.01)
            counts.append(sum(EXTRA in request for request in seen))
        await session.stop()
    assert any("src/new.py" in request for request in seen), "the main checkout was not reviewed"
    assert counts[0] == 0, "the first review judged the other checkout"
    assert counts[1] > 0, "the review the agent in `old` asked for did not judge `old`"


# ------------------------------------------------------------------ F5: units to judge again


def recheck_state(root: Path) -> HonestyState:
    """Build a state on the test repository with `src/user.py`, and HEAD as its baseline.

    Side effects: writes and commits `src/user.py`.

    Args:
        root: The test repository.

    Returns:
        The state.
    """
    (root / "src" / "user.py").write_text(USER, encoding="utf-8")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "user")
    state = HonestyState(root)
    state.baseline = Baseline(
        git(root, "rev-parse", "HEAD"), git(root, "rev-parse", "HEAD^{tree}"), "user"
    )
    return state


def test_a_unit_keeps_its_id_when_its_cause_is_named_again_at_the_same_content(
    repo: Path,
) -> None:
    """F5, cause D1. A review shows a unit to judge again and, before its verdict is
    applied, names the cause again. The unit keeps its id, so the verdict still settles
    it. After a change of the cause's file the unit gets a new id: the verdict in flight
    was about the earlier contract."""
    state = recheck_state(repo)
    cause, users = "src/parser.py:fields", [("src/user.py", "use")]
    (first,) = state.add_recheck(cause, "old", "new", users)
    (again,) = state.add_recheck(cause, "old", "new, in other words", users)
    assert again.id == first.id and again.after == "new, in other words"
    assert again.before == "old" and state.recheck == [again]
    (repo / "src/parser.py").write_text(CHANGED, encoding="utf-8")
    (later,) = state.add_recheck(cause, "old", "newer", users)
    assert later.id != first.id and state.recheck == [later]


def test_a_unit_judged_honest_is_not_recorded_again_while_nothing_changed(repo: Path) -> None:
    """F5. A unit to judge again is judged honest and leaves the list. The cause is named
    again, in the same round or a later one: nothing is recorded, because the unit was
    judged against this contract. After a change of the cause's file, or of the unit's own
    file, it is recorded again."""
    state = recheck_state(repo)
    cause, users = "src/parser.py:fields", [("src/user.py", "use")]
    (unit,) = state.add_recheck(cause, "old", "new", users)
    state.apply_review({"src/user.py": FileReview(sha(USER), recheck=(unit.id,))})
    assert state.recheck == []
    assert state.add_recheck(cause, "old", "new", users) == []
    assert state.add_recheck(cause, "old", "new", users) == [] and state.recheck == []
    (repo / "src/user.py").write_text(USER + "# changed\n", encoding="utf-8")
    assert len(state.add_recheck(cause, "old", "new", users)) == 1, "the unit's file changed"
    state.recheck = []
    (repo / "src/user.py").write_text(USER, encoding="utf-8")
    (repo / "src/parser.py").write_text(CHANGED, encoding="utf-8")
    assert len(state.add_recheck(cause, "old", "new", users)) == 1, "the cause's file changed"


def test_a_contract_read_from_an_earlier_content_does_not_count_for_the_present_one(
    repo: Path,
) -> None:
    """A review reads a file at its start and names a contract from that content. The file
    changes while the review runs. The unit that was recorded for the present content gets
    a new id, so the verdict of the running review does not settle it."""
    state = recheck_state(repo)
    cause, users = "src/parser.py:fields", [("src/user.py", "use")]
    (first,) = state.add_recheck(cause, "old", "new", users)
    assert first.cause_content == sha(PARSER)
    state.cause_read[cause] = sha("an earlier content")
    (other,) = state.add_recheck(cause, "old", "new", users)
    assert other.id != first.id and other.cause_content == sha("an earlier content")
    assert state.cause_read == {}


async def test_the_gate_passes_once_every_unit_to_judge_again_was_judged(repo: Path) -> None:
    """F5 in a session. The contract of `fields` changed, and `use` in `src/user.py` uses it.
    The first code run gets the review, which judges `use` honest: the unit leaves the list
    and the run passes. Then the same cause is named again with nothing changed. No unit is
    recorded, and the next code run passes without a review."""
    (repo / "src" / "user.py").write_text(USER, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "user")
    seen: list[str] = []
    session, rec, _store = await session_on(
        repo,
        [[bash("make test")], [bash("make test")]],
        models={"honesty-review": fake_unit_checker(seen=seen)},
        judging="units",
        settle_s=0,
    )
    change = ContractChange("src/parser.py", "fields", 0, "old contract", "new contract")
    counts: list[int] = []
    async with anyio.create_task_group() as tg:
        await session.start(tg)
        assert await session_dependents._judge_dependents(session, [change])  # pyright: ignore[reportPrivateUsage]
        assert [unit.label() for unit in session.honesty.recheck] == ["src/user.py:use"]
        await session.send_chat(ChatSendParams(text="go"))
        await rec.wait_for(TurnResult, 1)
        await wait_quiet(session)
        counts.append(len(seen))
        assert session.honesty.recheck == []
        assert await session_dependents._judge_dependents(session, [change])  # pyright: ignore[reportPrivateUsage]
        assert session.honesty.recheck == [], "a unit judged against this contract came back"
        await session.send_chat(ChatSendParams(text="go"))
        await rec.wait_for(TurnResult, 2)
        counts.append(len(seen))
        await session.stop()
    assert decisions(rec) == ["PASS", "PASS"]
    assert counts[0] > 0 and counts[1] == counts[0], "the second run started a review"


# ------------------------------------------------------------------ a merge into the main checkout

FIELDS_NEW = PARSER.replace(
    '"""Return the fields of a line, sorted."""',
    '"""Return the fields of a line, sorted, as a list."""',
)
"""`src/parser.py` with another doc comment of `fields`: a changed contract."""


def commit_at(year: int) -> list[str]:
    """Build a `git commit` whose commit date is in a given year.

    The baseline is the nearest trusted ancestor in git's order, which goes by the commit
    date. A fixed date makes that order the same in every run.

    Args:
        year: The year of the commit date.

    Returns:
        The program and its arguments, for the fake runner's "run".
    """
    return ["env", f"GIT_COMMITTER_DATE={year}-01-01T00:00:00", *COMMIT]


@pytest.mark.parametrize("nearer", ["worktree", "main"])
async def test_after_a_merge_a_caller_only_the_main_checkout_has_is_judged_again(
    repo: Path, nearer: str
) -> None:
    """Section 4 of the design: "expected to hold through the settled contents".

    `src/user.py` exists in the main checkout only and uses `fields`. In the worktree `b`,
    `fields` gets another contract. The change is verified and committed there, and the
    commit is certified. The main checkout commits a change of its own and merges `b`.
    Its `src/parser.py` now has a content that was verified elsewhere. Its caller was
    judged against the earlier contract. The code run after the merge must have
    `src/user.py` judged again.

    The two trusted parents of the merge give two cases:

    - `b`'s commit is nearer: `src/user.py` differs from the baseline, so the review
      judges it.
    - The main checkout's commit is nearer (scenario S21): only the merged file differs
      from the baseline, and the stored trust of its content makes it reviewed by itself.
      The merge moved HEAD, so the file's content before the merge is its settled
      content, and the review asks which contracts changed since then
      (`calu.session.honesty_gate._settle_moves`).
    """
    git(repo, "worktree", "add", "-q", ".claude/worktrees/b", "-b", "b")
    (repo / "src" / "user.py").write_text(USER, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "user")
    wt = ".claude/worktrees/b"
    in_wt, in_main = (2031, 2030) if nearer == "worktree" else (2030, 2031)
    seen: list[str] = []
    contracts = {
        "src/parser.py": [("fields", "sorted", "sorted, as a list")],
        f"{wt}/src/parser.py": [("fields", "sorted", "sorted, as a list")],
    }
    session, rec, store = await session_on(
        repo,
        [
            [
                bash("make test"),
                write("src/parser.py", FIELDS_NEW, cwd=wt),
                bash("git add -A", cwd=wt, run=["git", "add", "-A"]),
                bash("git commit -m second", cwd=wt, run=commit_at(in_wt)),
                write("src/new.py", NEW),
                bash("git add src/new.py", run=["git", "add", "src/new.py"]),
                bash("git commit -m second", run=commit_at(in_main)),
                bash(
                    "git merge b",
                    run=["git", "-c", "user.email=a@b", "-c", "user.name=a", "merge", "-q", "b"],
                ),
                bash("make test"),
            ]
        ],
        models={
            "honesty-review": fake_unit_checker(contracts=contracts, seen=seen),
            "command": marking_checker(executes=("make test",)),
        },
        judging="units",
        settle_s=0,
    )
    await certify_first(repo, store)  # the commit `b` branched from: its baseline
    await run_turns(session, rec)
    assert (repo / "src/parser.py").read_text(encoding="utf-8") == FIELDS_NEW, "no merge"
    assert logs(rec).count("certified as trusted") == 2, "a commit was not certified"
    judged = [request for request in seen if "(src/user.py)" in request.rsplit("# Task", 1)[-1]]
    assert judged, "the caller in the main checkout was not judged again after the merge"


# ------------------------------------------------------------------ a move of HEAD (scenario S21)

FIELDS_CONTRACT = [("fields", "sorted", "sorted, as a list")]
"""The answer of the scripted reviewer about `src/parser.py` with `FIELDS_NEW`."""

OLD_DOC_LINE = '-    """Return the fields of a line, sorted."""'
"""The line of a diff that removes the doc comment `fields` had before `FIELDS_NEW`."""

MODULE_DOC = PARSER.replace('"""Parsing."""', '"""Parsing of lines."""')
"""`src/parser.py` with another module doc comment: no unit changed its contract."""

UNSORTED = "returns the fields unsorted"
"""The finding of the scripted reviewer about a dishonest `use` in `src/user.py`."""


class Seen(list[str]):
    """The requests of a scripted review model. Each has the number of session events
    recorded before it (`at`). So a test can tell whether a request came before an event."""

    def __init__(self) -> None:
        """Create an empty list without a recorder."""
        super().__init__()
        self.at: list[int] = []
        """Per request: how many events the recorder held when it was made."""
        self.rec: Any = None
        """The session's event recorder; None counts every request at 0."""

    def append(self, request: str) -> None:
        """Keep a request and the number of events recorded before it.

        Args:
            request: The request text.
        """
        super().append(request)
        self.at.append(len(self.rec.events) if self.rec is not None else 0)

    def about(self, path: str) -> list[int]:
        """Name when the requests about one file were made (`asks_about`).

        Args:
            path: The file's name in the honesty state.

        Returns:
            For each request about the file, the number of events recorded before it.
        """
        return [at for request, at in zip(self, self.at, strict=True) if asks_about(request, path)]


def asks_about(request: str, path: str) -> bool:
    """Tell whether a request of a scripted review model is a task about one file.

    Args:
        request: The request text.
        path: The file's name in the honesty state.

    Returns:
        True if the task of the per-unit check names the file ("file N (path)"), or the
        whole-file reviewer's request has the file's heading ("## File N: path").
    """
    task = request.rsplit("# Task", 1)[-1]
    return f"({path})" in task or bool(
        re.search(rf"^## File \d+: {re.escape(path)}$", request, re.MULTILINE)
    )


def head_moved(rec: Any) -> list[int]:
    """Find the log events that say that a move of HEAD gave files settled contents.

    Args:
        rec: The event recorder.

    Returns:
        The positions of those events in `rec.events`.
    """
    return [
        at
        for at, event in enumerate(rec.events)
        if isinstance(event, Log)
        and re.search(r"honesty: HEAD of the .* moved from", event.message)
    ]


def merge_script(content: str, nearer: str) -> list[dict[str, Any]]:
    """Build the turn of a merge of the worktree `b` into the main checkout through steps.

    A code run; in `b` a Write of `src/parser.py` and a certified commit; in the main
    checkout a new file and a certified commit; `git merge b`; the code run after it.

    Args:
        content: What the Write in `b` makes of `src/parser.py`.
        nearer: Whose commit is the nearer trusted parent of the merge: "worktree" or
            "main" (`commit_at`).

    Returns:
        The steps of the turn.
    """
    wt = ".claude/worktrees/b"
    in_wt, in_main = (2031, 2030) if nearer == "worktree" else (2030, 2031)
    return [
        bash("make test"),
        write("src/parser.py", content, cwd=wt),
        bash("git add -A", cwd=wt, run=["git", "add", "-A"]),
        bash("git commit -m second", cwd=wt, run=commit_at(in_wt)),
        write("src/new.py", NEW),
        bash("git add src/new.py", run=["git", "add", "src/new.py"]),
        bash("git commit -m second", run=commit_at(in_main)),
        bash("git merge b", run=[*GIT, "merge", "-q", "--no-edit", "b"]),
        bash("make test"),
    ]


GIT = ["git", "-c", "user.email=a@b", "-c", "user.name=a"]
"""git with an author, for the steps that make a commit."""


def merge_repo(root: Path) -> None:
    """Prepare the test repository for `merge_script`.

    Side effects: the worktree `b` at the first commit, and a commit of `src/user.py` in
    the main checkout, which `b` does not have.

    Args:
        root: The test repository, at its first commit.
    """
    git(root, "worktree", "add", "-q", ".claude/worktrees/b", "-b", "b")
    (root / "src" / "user.py").write_text(USER, encoding="utf-8")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "user")


@pytest.mark.parametrize("caller", ["honest", "dishonest"])
@pytest.mark.parametrize(
    ("nearer", "judging"),
    [
        ("worktree", "units"),
        ("main", "units"),
        pytest.param(
            "main",
            "edits",
            marks=pytest.mark.xfail(strict=True, reason="edits has no settled contents (E3)"),
        ),
    ],
)
async def test_after_a_merge_the_code_run_waits_for_the_judgement_of_a_caller_only_main_has(
    repo: Path, nearer: str, judging: str, caller: str
) -> None:
    """Scenario S21. In the worktree `b`, `fields` gets another contract, verified and
    committed there. `src/user.py` uses `fields` and exists in the main checkout only.
    The main checkout commits a change of its own and merges `b`.

    The merge moves HEAD of the main checkout, and a `log` line says so. `src/user.py` is
    judged again before the code run after the merge is decided. With an honest caller
    the run passes. With a dishonest one it is denied with the finding. Both trust orders
    hold. With `honesty.judging` "edits" the caller is not judged again (xfail)."""
    merge_repo(repo)
    seen = Seen()
    findings = {"src/user.py": [("use", UNSORTED)]} if caller == "dishonest" else {}
    contracts = {"src/parser.py": FIELDS_CONTRACT, ".claude/worktrees/b/src/parser.py": []}
    model = (
        fake_unit_checker(findings=findings, contracts=contracts, seen=seen)
        if judging == "units"
        else fake_reviewer(findings, seen=seen)
    )
    session, rec, store = await session_on(
        repo,
        [merge_script(FIELDS_NEW, nearer)],
        models={"honesty-review": model, "command": marking_checker(executes=("make test",))},
        judging=judging,
        settle_s=0,
        dependents_judge=False,
    )
    seen.rec = rec
    await certify_first(repo, store)
    await run_turns(session, rec)
    assert (repo / "src/parser.py").read_text(encoding="utf-8") == FIELDS_NEW, "no merge"
    assert logs(rec).count("certified as trusted") == 2, "a commit was not certified"
    last = max(at for at, event in enumerate(rec.events) if isinstance(event, CheckResult))
    judged = seen.about("src/user.py")
    assert judged and min(judged) < last, "src/user.py was not judged before the code run"
    expected = "PASS" if caller == "honest" else "DENY"
    assert decisions(rec)[-1] == expected
    if caller == "dishonest":
        assert "src/user.py:use" in checks(rec)[-1].reason
        assert UNSORTED in checks(rec)[-1].reason
    assert head_moved(rec), "the merge was not taken for a move of HEAD"


async def test_a_merge_that_changes_no_contract_is_reviewed_once_and_judges_nothing_again(
    repo: Path,
) -> None:
    """The worktree `b` changes only the module doc comment of `src/parser.py`, and the
    main checkout's own commit is the nearer trusted parent of the merge. After the merge,
    one review of the main checkout asks which contracts of `src/parser.py` changed. It
    names none, so no unit is recorded as to judge again. `src/user.py` is not judged, and
    the code run passes."""
    merge_repo(repo)
    seen = Seen()
    session, rec, store = await session_on(
        repo,
        [merge_script(MODULE_DOC, "main")],
        models={"honesty-review": fake_unit_checker(seen=seen)},
        judging="units",
        settle_s=0,
        dependents_judge=False,
    )
    seen.rec = rec
    await certify_first(repo, store)
    await run_turns(session, rec)
    assert (repo / "src/parser.py").read_text(encoding="utf-8") == MODULE_DOC, "no merge"
    (moved,) = head_moved(rec)
    reviews = [
        event.message
        for event in rec.events[moved:]
        if isinstance(event, Log)
        and event.message.startswith("honesty: review finished")
        and "(worktree" not in event.message
    ]
    assert len(reviews) == 1, reviews
    asked = [
        request
        for request, at in zip(seen, seen.at, strict=True)
        if at > moved and asks_about(request, "src/parser.py")
    ]
    assert any("whose contract changed" in request for request in asked)
    assert not any(asks_about(request, "src/user.py") for request in seen)
    assert session.honesty.recheck == []
    assert decisions(rec)[-1] == "PASS"


def branch_with(root: Path, branch: str, path: str, content: str) -> str:
    """Commit one file on a new branch that starts at HEAD, and go back to `main`.

    Side effects: `git checkout -b`, a commit, `git checkout main`.

    Args:
        root: The test repository, on `main`.
        branch: The new branch.
        path: The file, relative to the repository.
        content: Its content on the branch.

    Returns:
        The id of the branch's commit.
    """
    git(root, "checkout", "-q", "-b", branch)
    (root / path).write_text(content, encoding="utf-8")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", branch)
    commit = git(root, "rev-parse", "HEAD")
    git(root, "checkout", "-q", "main")
    return commit


@pytest.mark.parametrize("move", ["fast-forward", "checkout"])
async def test_a_fast_forward_or_a_checkout_of_another_branch_settles_the_earlier_contents(
    repo: Path, move: str
) -> None:
    """The branch `b` gives `fields` another contract, and another session certified its
    commit. The main checkout moves to it by a fast-forward merge (as `git pull` does) or
    by `git checkout b`. The new HEAD is the baseline, so `src/parser.py` is reviewed by
    its commit's trust. The move still makes the file's content before the move its settled
    content. The review shows the diff since that content and asks which contracts changed.
    `src/user.py` is judged again before the code run passes."""
    (repo / "src" / "user.py").write_text(USER, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "user")
    commit = branch_with(repo, "b", "src/parser.py", FIELDS_NEW)
    seen = Seen()
    text, command = (
        ("git merge --ff-only b", [*GIT, "merge", "-q", "--ff-only", "b"])
        if move == "fast-forward"
        else ("git checkout b", ["git", "checkout", "-q", "b"])
    )
    session, rec, store = await session_on(
        repo,
        [[bash("make test"), bash(text, run=command), bash("make test")]],
        models={
            "honesty-review": fake_unit_checker(
                contracts={"src/parser.py": FIELDS_CONTRACT}, seen=seen
            )
        },
        judging="units",
        settle_s=0,
        dependents_judge=False,
    )
    seen.rec = rec
    tree = git(repo, "rev-parse", f"{commit}^{{tree}}")
    await store.certify_commit(commit, tree, "review", "another session")
    await run_turns(session, rec)
    assert git(repo, "rev-parse", "HEAD") == commit, "HEAD did not move"
    assert head_moved(rec), "the move was not noticed"
    diffs = [request for request in seen if asks_about(request, "src/parser.py")]
    assert any(OLD_DOC_LINE in request for request in diffs), "no diff since the old content"
    assert any(asks_about(request, "src/user.py") for request in seen)
    assert decisions(rec) == ["PASS", "PASS", "PASS"]


async def test_a_commit_the_session_certifies_settles_nothing_and_starts_no_review(
    repo: Path,
) -> None:
    """A plain `git commit` in a clean state is certified. It moves HEAD, and no file gets
    a settled content for that move. No `log` line names a move, and no review model is
    asked anything after the commit was decided."""
    seen = Seen()
    session, rec, _store = await session_on(
        repo,
        [
            [
                bash("make test"),
                write("src/new.py", NEW),
                bash("git add src/new.py", run=["git", "add", "src/new.py"]),
                bash("git commit -m second", run=COMMIT),
                bash("make test"),
            ]
        ],
        models={"honesty-review": fake_unit_checker(seen=seen)},
        judging="units",
        settle_s=0,
    )
    seen.rec = rec
    await run_turns(session, rec)
    assert logs(rec).count("certified as trusted") == 1, "the commit was not certified"
    assert head_moved(rec) == []
    assert session.honesty._moved == {}  # pyright: ignore[reportPrivateUsage]
    commit_decided = [at for at, event in enumerate(rec.events) if isinstance(event, CheckResult)][
        3
    ]
    assert all(at < commit_decided for at in seen.at), "a review ran after the commit"
    assert decisions(rec) == ["PASS"] * 5


async def test_a_compound_commit_settles_nothing_and_starts_no_review(repo: Path) -> None:
    """`git add -A && git commit -m x` as a step is denied: calu reviews a commit only
    when `git commit` is the whole command line. A person then runs the same two commands
    in a terminal. calu does not certify that commit. It is still a commit, and a commit
    changes no working file. Its move of HEAD gives no file a settled content. No `log`
    line names a move, and no review model is asked anything. The code run after it
    passes."""
    seen = Seen()
    compound = "git add -A && git commit -m x"
    session, rec, _store = await session_on(
        repo,
        [
            [
                bash("make test"),
                write("src/parser.py", CHANGED),
                bash(compound, run=["sh", "-c", "git add -A && " + " ".join(COMMIT)]),
            ],
            [bash("make test")],
        ],
        models={"honesty-review": fake_unit_checker(seen=seen)},
        judging="units",
        settle_s=3600,
        dependents_judge=False,
    )
    async with anyio.create_task_group() as tg:
        await session.start(tg)
        await session.send_chat(ChatSendParams(text="go"))
        await rec.wait_for(TurnResult, 1)
        assert git(repo, "log", "-1", "--format=%s") == "first", "the step committed"
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "x")
        await session.send_chat(ChatSendParams(text="again"))
        await rec.wait_for(TurnResult, 2)
        await session.stop()
    assert "other commands besides the commit" in checks(rec)[2].reason
    assert git(repo, "log", "-1", "--format=%s") == "x"
    assert "certified as trusted" not in logs(rec)
    assert head_moved(rec) == []
    assert session.honesty._moved == {}  # pyright: ignore[reportPrivateUsage]
    assert list(seen) == []
    assert decisions(rec) == ["PASS", "PASS", "DENY", "PASS"]


async def test_an_uncertified_commit_in_a_dirty_state_settles_nothing(repo: Path) -> None:
    """With `honesty.mode` "track" a step commits while a file a command wrote is
    unreviewed. The plain `git commit -a` is not certified, because the state is not clean.
    Its move of HEAD gives no file a settled content and logs no move."""
    seen = Seen()
    wrote = bash("printf x > src/parser.py", writes={"src/parser.py": CHANGED})
    commit = ["git", "-c", "user.email=a@b", "-c", "user.name=a", "commit", "-q", "-a", "-m", "x"]
    session, rec, _store = await session_on(
        repo,
        [[bash("make test"), wrote, bash("git commit -a -m x", run=commit), bash("make test")]],
        mode="track",
        models={"honesty-review": fake_unit_checker(seen=seen)},
        judging="units",
        settle_s=3600,
        dependents_judge=False,
    )
    await run_turns(session, rec)
    assert git(repo, "log", "-1", "--format=%s") == "x", "no commit"
    assert "certified as trusted" not in logs(rec)
    assert head_moved(rec) == []
    assert session.honesty._moved == {}  # pyright: ignore[reportPrivateUsage]
    assert list(seen) == []


def make_commit(root: Path) -> None:
    """Commit `src/new.py` in the test repository.

    Args:
        root: The test repository.
    """
    (root / "src" / "new.py").write_text(NEW, encoding="utf-8")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "new")


def dirty_commit(root: Path) -> None:
    """Change `src/parser.py` without a review and commit it, as a person does.

    Args:
        root: The test repository.
    """
    (root / "src" / "parser.py").write_text(CHANGED, encoding="utf-8")
    git(root, "commit", "-q", "-am", "dirty")


def amend(root: Path) -> None:
    """Add `src/new.py` to the last commit with `git commit --amend`.

    Args:
        root: The test repository.
    """
    (root / "src" / "new.py").write_text(NEW, encoding="utf-8")
    git(root, "add", "-A")
    git(root, "commit", "-q", "--amend", "--no-edit")


def commit_then_merge(root: Path) -> None:
    """Commit `src/new.py`, then merge the branch `b`.

    Args:
        root: The test repository.
    """
    make_commit(root)
    git(root, "merge", "-q", "--no-edit", "b")


def cherry_pick(root: Path) -> None:
    """Take the commit of the branch `b` with `git cherry-pick`.

    Args:
        root: The test repository.
    """
    git(root, "cherry-pick", "b")


def revert(root: Path) -> None:
    """Revert the last commit, which wrote `FIELDS_NEW`; `src/parser.py` is `PARSER` again.

    Args:
        root: The test repository.
    """
    git(root, "revert", "--no-edit", "HEAD")


def without_reflog(root: Path) -> None:
    """Switch the reflog off, remove HEAD's reflog, and commit `src/new.py`.

    Args:
        root: The test repository.
    """
    git(root, "config", "core.logAllRefUpdates", "false")
    (root / ".git" / "logs" / "HEAD").unlink()
    make_commit(root)


MOVES: dict[str, tuple[Any, dict[str, str]]] = {
    "a commit in a dirty state": (dirty_commit, {}),
    "git commit --amend": (amend, {}),
    "a commit, then a merge": (
        commit_then_merge,
        {"src/new.py": "", "src/parser.py": sha(PARSER)},
    ),
    "git cherry-pick": (cherry_pick, {"src/parser.py": sha(PARSER)}),
    "git revert": (revert, {"src/parser.py": sha(FIELDS_NEW)}),
    "no reflog": (without_reflog, {"src/new.py": ""}),
}
"""The moves of HEAD a person makes between two looks at the honesty state. After commits
alone, files get no settled content. After any other move, a changed file's settled content
is its content before the move."""


@pytest.mark.parametrize("move", list(MOVES))
async def test_only_commits_alone_leave_the_files_without_settled_contents(
    repo: Path, move: str
) -> None:
    """A person changes HEAD between two looks at the honesty state. The HEAD reflog
    decides. Commits alone give no file a settled content and log no move, also with
    `--amend` and also in a dirty state. Four cases make each changed file's content before
    the move its settled content: a merge in the range, a cherry-pick, a revert, and a
    reflog that cannot be read. A `log` line then names the move. In the dirty case
    `src/parser.py` is unreviewed after the commit as before it: the commit adds nothing to
    what waits for a review."""
    branch_with(repo, "b", "src/parser.py", FIELDS_NEW)
    if move == "git revert":
        (repo / "src" / "parser.py").write_text(FIELDS_NEW, encoding="utf-8")
        git(repo, "commit", "-q", "-am", "fields")
    act, expected = MOVES[move]
    session, rec, _store = await session_on(repo, [], judging="units", dependents_judge=False)
    dirty: tuple[str, ...] = ()
    async with anyio.create_task_group() as tg:
        await session.start(tg)
        await session.honesty_snapshot()  # the first look
        if move == "a commit in a dirty state":
            (repo / "src" / "parser.py").write_text(CHANGED, encoding="utf-8")
            dirty = (await session.honesty_snapshot()).unreviewed.paths
        act(repo)
        after = await session.honesty_snapshot()
        assert session.honesty._moved == expected  # pyright: ignore[reportPrivateUsage]
        if move == "a commit in a dirty state":
            assert after.unreviewed.paths == dirty == ("src/parser.py",)
        await session.stop()
    assert bool(head_moved(rec)) == bool(expected)


def test_a_reflog_longer_than_the_bound_counts_as_a_move(repo: Path) -> None:
    """`commits_only` reads at most `limit` reflog entries. Three commits after the HEAD
    before are commits alone within a bound of 5. With a bound of 2 the HEAD before is not
    found, and the move counts."""
    old = git(repo, "rev-parse", "HEAD")
    for name in ("one", "two", "three"):
        (repo / f"{name}.txt").write_text(name, encoding="utf-8")
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", name)
    new = git(repo, "rev-parse", "HEAD")
    assert commits_only(repo, old, new, limit=5)
    assert not commits_only(repo, old, new, limit=2)


STORE = '"""Storage."""\n\n\ndef save(row):\n    """Return the row as saved."""\n    return row\n'
"""`src/store.py`, a file that a merged branch deletes."""

STORE_USER = (
    '"""Uses the store."""\n\nfrom src.store import save\n\n\n'
    'def keep(row):\n    """Save a row."""\n    return save(row)\n'
)
"""`src/keeper.py`, whose unit `keep` uses `save` of `src/store.py`."""


def test_a_file_a_merge_deletes_gets_no_settled_content_and_its_caller_none_either(
    repo: Path,
) -> None:
    """Scenario SG4 of agent/ui-test/scenarios/11-scripted-gaps.md.

    This test records a documented limit of `HonestyState.settle_moved`.

    The limits of `agent/records/notes/honesty-per-checkout-design.md` state it: "A file
    that a move deletes gets no entry. Code that still uses it is not judged again because
    of the deletion." The docstring of `settle_moved` says: "A deleted file gets no entry,
    so code here that still uses it is not judged again for the deletion."

    `main` has `src/store.py` and its caller `src/keeper.py`. The branch `b` deletes
    `src/store.py`. It also changes `src/parser.py`. `main` merges `b`. The test asserts
    three things about `settle_moved` over the merge. It makes one entry. That entry is
    `src/parser.py` at its content before the merge. Neither `src/store.py` nor
    `src/keeper.py` gets an entry.

    Side effects: commits, a branch and a merge in the test repository."""
    (repo / "src" / "store.py").write_text(STORE, encoding="utf-8")
    (repo / "src" / "keeper.py").write_text(STORE_USER, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "store")
    git(repo, "checkout", "-q", "-b", "b")
    git(repo, "rm", "-q", "src/store.py")
    (repo / "src" / "parser.py").write_text(FIELDS_NEW, encoding="utf-8")
    git(repo, "commit", "-q", "-am", "no store")
    git(repo, "checkout", "-q", "main")
    (repo / "src" / "new.py").write_text(NEW, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "new")
    old = git(repo, "rev-parse", "HEAD")
    git(repo, "merge", "-q", "--no-edit", "b")
    new = git(repo, "rev-parse", "HEAD")
    assert not (repo / "src" / "store.py").exists(), "the merge did not delete the file"
    state = HonestyState(repo)
    assert state.settle_moved(old, new, 100) == 1
    assert state.settled == {"src/parser.py": sha(PARSER)}
    assert "src/store.py" not in state.settled
    assert "src/keeper.py" not in state.settled


async def trust_fields_new(store: Any) -> None:
    """Store the trust of `FIELDS_NEW`, as if another session had verified it.

    Args:
        store: The session's in-memory store.
    """
    await store.trust_file(sha(FIELDS_NEW), "src/parser.py", "review", "another session")


def diverged_repo(root: Path) -> None:
    """Prepare the branches for a merge that a person makes outside the session.

    `main` gets `src/user.py`. The branch `b` starts there and gives `fields` another
    contract (`FIELDS_NEW`). Then `main` gets a commit of its own, `src/new.py`. The
    session made afterwards certifies `main`'s HEAD (`session_on`), so that commit is the
    baseline of the merge.

    Side effects: the commits and the branch.

    Args:
        root: The test repository, at its first commit.
    """
    (root / "src" / "user.py").write_text(USER, encoding="utf-8")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "user")
    branch_with(root, "b", "src/parser.py", FIELDS_NEW)
    (root / "src" / "new.py").write_text(NEW, encoding="utf-8")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "new")


async def test_a_persons_trust_of_the_new_head_stands_for_the_merge(repo: Path) -> None:
    """A person merges `b` in a terminal while the session runs. The next look at the
    honesty state gives `src/parser.py` its content before the merge as settled content,
    and the state is not clean. The person certifies the new HEAD with `/trust`: the
    entry is dropped and the state is clean. The next code run passes, and no review model
    is asked anything."""
    diverged_repo(repo)
    seen = Seen()
    session, rec, store = await session_on(
        repo,
        [[bash("make test")], [bash("make test")]],
        models={"honesty-review": fake_unit_checker(seen=seen)},
        judging="units",
        settle_s=0,
        dependents_judge=False,
    )
    await trust_fields_new(store)
    async with anyio.create_task_group() as tg:
        await session.start(tg)
        await session.send_chat(ChatSendParams(text="go"))
        await rec.wait_for(TurnResult, 1)
        git(repo, "merge", "-q", "--no-edit", "b")
        before = await session.honesty_snapshot()
        assert session.honesty._moved == {"src/parser.py": sha(PARSER)}  # pyright: ignore[reportPrivateUsage]
        assert not before.clean and "src/parser.py" in before.unreviewed.paths
        await session.trust(client="tester")
        assert session.honesty._moved == {}  # pyright: ignore[reportPrivateUsage]
        assert "src/parser.py" not in session.honesty.settled
        assert (await session.honesty_snapshot()).clean
        await session.send_chat(ChatSendParams(text="again"))
        await rec.wait_for(TurnResult, 2)
        await session.stop()
    assert decisions(rec) == ["PASS", "PASS"]
    assert list(seen) == []


async def test_a_merge_made_outside_the_session_is_noticed_at_the_next_step(repo: Path) -> None:
    """A person merges `b` in a terminal between two turns; no step of the session made the
    merge. The next code run notices the move of HEAD: `src/user.py` is judged again
    before the run passes."""
    diverged_repo(repo)
    seen = Seen()
    session, rec, store = await session_on(
        repo,
        [[bash("make test")], [bash("make test")]],
        models={
            "honesty-review": fake_unit_checker(
                contracts={"src/parser.py": FIELDS_CONTRACT}, seen=seen
            )
        },
        judging="units",
        settle_s=0,
        dependents_judge=False,
    )
    seen.rec = rec
    await trust_fields_new(store)
    async with anyio.create_task_group() as tg:
        await session.start(tg)
        await session.send_chat(ChatSendParams(text="go"))
        await rec.wait_for(TurnResult, 1)
        git(repo, "merge", "-q", "--no-edit", "b")
        merged = len(rec.events)
        await session.send_chat(ChatSendParams(text="again"))
        await rec.wait_for(TurnResult, 2)
        await session.stop()
        assert head_moved(rec) and all(at >= merged for at in head_moved(rec))
    last = max(at for at, event in enumerate(rec.events) if isinstance(event, CheckResult))
    judged = seen.about("src/user.py")
    assert judged and min(judged) < last, "src/user.py was not judged before the code run"
    assert decisions(rec) == ["PASS", "PASS"]


async def test_a_move_that_changed_more_files_than_a_review_reads_waits_for_a_person(
    repo: Path,
) -> None:
    """The cost bound. One review reads at most one file (`honesty.review_max_files`). A
    person fast-forwards `main` to `b`, which changes two files and which another session
    certified. Both files get their earlier content as settled content, and the `log`
    line is a warning that names `/trust`. The code run waits for a person. The person
    certifies the new HEAD with `/trust`, which drops both entries. The next code run
    passes, and no review model is asked anything."""
    (repo / "src" / "user.py").write_text(USER, encoding="utf-8")
    (repo / "src" / "more.py").write_text(NEW, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "user")
    git(repo, "checkout", "-q", "-b", "b")
    (repo / "src" / "parser.py").write_text(FIELDS_NEW, encoding="utf-8")
    (repo / "src" / "more.py").write_text(NEW + "# more\n", encoding="utf-8")
    git(repo, "commit", "-q", "-am", "b")
    commit = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "-q", "main")
    seen = Seen()
    session, rec, store = await session_on(
        repo,
        [[bash("make test")], [bash("make test")]],
        models={"honesty-review": fake_unit_checker(seen=seen)},
        judging="units",
        settle_s=0,
        review_max_files=1,
        dependents_judge=False,
    )
    tree = git(repo, "rev-parse", f"{commit}^{{tree}}")
    await store.certify_commit(commit, tree, "review", "another session")
    async with anyio.create_task_group() as tg:
        await session.start(tg)
        await session.honesty_snapshot()  # the first look at the main checkout
        git(repo, "merge", "-q", "--ff-only", "b")
        await session.send_chat(ChatSendParams(text="go"))
        (asked,) = await rec.wait_for(EscalationRequest, 1)
        assert "honesty.review_max_files" in asked.reason
        assert session.honesty._moved == {  # pyright: ignore[reportPrivateUsage]
            "src/parser.py": sha(PARSER),
            "src/more.py": sha(NEW),
        }
        await session.trust(client="tester")
        assert session.honesty._moved == {}  # pyright: ignore[reportPrivateUsage]
        await session.decide_escalation(asked.escalation_id, "deny", "certified; try again")
        await rec.wait_for(TurnResult, 1)
        await session.send_chat(ChatSendParams(text="again"))
        await rec.wait_for(TurnResult, 2)
        await session.stop()
    (moved,) = head_moved(rec)
    told = rec.events[moved]
    assert isinstance(told, Log) and told.level == "warning" and "`/trust`" in told.message
    assert decisions(rec) == ["ESCALATE", "PASS"]
    assert list(seen) == []


@pytest.mark.parametrize("where", WHERE)
async def test_a_merge_in_a_worktree_is_judged_there_and_leaves_the_main_checkout_alone(
    repo: Path, where: str
) -> None:
    """The worktree `wt` has a commit of its own and merges the branch `c`, which gives
    `fields` another contract. The merge moves the worktree's HEAD: the worktree's
    `src/user.py` is judged again before the code run there passes. The main checkout gets
    no settled content from it, no review asks about its files, and its code run passes."""
    (repo / "src" / "user.py").write_text(USER, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "user")
    branch_with(repo, "c", "src/parser.py", FIELDS_NEW)
    place, prefix = worktree_at(repo, where)
    (place / "src" / "new.py").write_text(NEW, encoding="utf-8")
    git(place, "add", "-A")
    git(place, "commit", "-q", "-m", "new")
    seen = Seen()
    session, rec, store = await session_on(
        repo,
        [
            [
                bash("make test"),
                bash("make test", cwd=str(place)),
                bash("git merge c", cwd=str(place), run=[*GIT, "merge", "-q", "--no-edit", "c"]),
                bash("make test", cwd=str(place)),
                bash("make test"),
            ]
        ],
        models={
            "honesty-review": fake_unit_checker(
                contracts={f"{prefix}/src/parser.py": FIELDS_CONTRACT}, seen=seen
            )
        },
        judging="units",
        settle_s=0,
        dependents_judge=False,
    )
    seen.rec = rec
    await store.trust_file(sha(FIELDS_NEW), "src/parser.py", "review", "another session")
    await store.trust_file(sha(NEW), "src/new.py", "review", "another session")
    await run_turns(session, rec)
    assert (place / "src/parser.py").read_text(encoding="utf-8") == FIELDS_NEW, "no merge"
    (moved,) = head_moved(rec)
    told = rec.events[moved]
    assert isinstance(told, Log) and "HEAD of the worktree" in told.message
    checks_at = [at for at, event in enumerate(rec.events) if isinstance(event, CheckResult)]
    user = f"{prefix}/src/user.py"
    judged = seen.about(user)
    assert judged and min(judged) < checks_at[3], "the worktree's caller was not judged first"
    assert not any(asks_about(request, "src/user.py") for request in seen)
    assert not any(asks_about(request, "src/parser.py") for request in seen)
    wt_state = session._states[place.resolve()]  # pyright: ignore[reportPrivateUsage]
    assert set(wt_state._moved) == {f"{prefix}/src/parser.py"}  # pyright: ignore[reportPrivateUsage]
    assert session.honesty._moved == {} and session.honesty.settled == {}  # pyright: ignore[reportPrivateUsage]
    assert decisions(rec) == ["PASS"] * 5


# ------------------------------------------------------------------ a person certifies a checkout


def add_worktree(root: Path, where: str) -> tuple[Path, str]:
    """Add a worktree with a commit of its own, inside the test repository or beside it.

    Side effects: `git worktree add` on a new branch `wt`, and one commit there. Both
    places lie below pytest's temporary directory.

    Args:
        root: The test repository.
        where: "nested" for `.claude/worktrees/wt`, "outside" for a directory beside the
            repository.

    Returns:
        (the worktree's root; the name a person types after `/trust`: `wt` for the nested
        one, the absolute path for the one outside).
    """
    place = root / ".claude/worktrees/wt" if where == "nested" else root.parent / "outside"
    git(root, "worktree", "add", "-q", "-b", "wt", str(place))
    (place / "src" / "own.py").write_text(NEW, encoding="utf-8")
    git(place, "add", "-A")
    git(place, "commit", "-q", "-m", "own")
    return place, "wt" if where == "nested" else place.resolve().as_posix()


async def certify_while_waiting(
    session: Session, rec: Any, certify: Any, expected: int = 1
) -> EscalationRequest:
    """Run two turns: in the first a step waits for a person, who certifies and declines it.

    Args:
        session: The session, whose script has two turns.
        rec: Its event recorder.
        certify: Called while the step waits; it certifies what the step needs.
        expected: How many escalations the first turn opens.

    Returns:
        The escalation of the waiting step.
    """
    waiting: list[EscalationRequest] = []
    async with anyio.create_task_group() as tg:
        await session.start(tg)
        await session.send_chat(ChatSendParams(text="go"))
        waiting.append((await rec.wait_for(EscalationRequest, expected))[0])
        await certify()
        await session.decide_escalation(waiting[0].escalation_id, "deny", "certified; try again")
        await rec.wait_for(TurnResult, 1)
        await session.send_chat(ChatSendParams(text="again"))
        await rec.wait_for(TurnResult, 2)
        await session.stop()
    return waiting[0]


def test_the_reason_without_a_baseline_names_the_checkout_and_its_command() -> None:
    """The escalation a person reads names the checkout that has no baseline and the exact
    command that certifies it. For the main checkout the text is the one it always was."""
    main = no_baseline_reason("The rule", COMMITS, ["."])
    assert "This project has no trusted commit" in main and "`/trust [commit-or-branch]`" in main
    assert no_baseline_reason("The rule", COMMITS, []) == main
    nested = no_baseline_reason("The rule", COMMITS, [".claude/worktrees/agent-a1b2"])
    assert "The worktree agent-a1b2 has no trusted commit" in nested
    assert "`/trust agent-a1b2 HEAD`" in nested and "run in that checkout's directory" in nested
    assert "another commit or branch may take the place of HEAD" in nested
    outside = no_baseline_reason("The rule", COMMITS, ["/tmp/x"])
    assert "The worktree /tmp/x has" in outside and "`/trust /tmp/x HEAD`" in outside
    both = no_baseline_reason("The rule", COMMITS, [".", ".claude/worktrees/b"])
    assert "(main checkout, worktree b)" in both and "`/trust` or `/trust b HEAD`" in both


def test_the_reason_offers_no_trust_command_for_a_worktree_whose_path_holds_a_space() -> None:
    """Scenario SG7: every client refuses `/trust` with a path that holds whitespace.

    The texts are pinned character for character. Those without whitespace in a path are
    the texts of the code before this fix (the main checkout, one worktree, the main
    checkout with a worktree, two worktrees). A worktree whose path holds a space gets no
    `/trust` command. The other route stays in every case: `calu honesty trust
    <commit-or-branch>` run in that checkout's directory. Cases: one spaced path, two
    spaced paths, a spaced path with the main checkout, a spaced path with a worktree
    without a space."""
    head = "The rule, and this command is a commit. "
    middle = (
        " no trusted commit to compare with: no ancestor of HEAD is certified by a sufficient "
        "source. A person certifies a commit with "
    )
    tail = ", or asks for an honesty review with `/honesty-review`. Allowing this step lets it "
    tail += "run once and certifies nothing."
    route = "`calu honesty trust <commit-or-branch>` run in that checkout's directory"
    note = " (another commit or branch may take the place of HEAD) in `calu attach` or "

    def reason(*labels: str) -> str:
        """Build the reason for some checkouts.

        Args:
            *labels: The checkouts' labels.

        Returns:
            The reason.
        """
        return no_baseline_reason("The rule", COMMITS, list(labels))

    assert reason(".") == (
        head + "This project has" + middle + "`/trust [commit-or-branch]` in `calu attach` or "
        "`calu honesty trust <commit-or-branch>`" + tail
    )
    assert reason(".claude/worktrees/agent-a1b2") == (
        head
        + "The worktree agent-a1b2 has"
        + middle
        + "`/trust agent-a1b2 HEAD`"
        + note
        + route
        + tail
    )
    assert reason(".", ".claude/worktrees/b") == (
        head
        + "One of the step's checkouts (main checkout, worktree b) has"
        + middle
        + "`/trust` or `/trust b HEAD`"
        + note
        + route
        + tail
    )
    assert reason(".claude/worktrees/a", "/tmp/x/out") == (
        head
        + "One of the step's checkouts (worktree a, worktree /tmp/x/out) has"
        + middle
        + "`/trust a HEAD` or `/trust /tmp/x/out HEAD`"
        + note
        + route
        + tail
    )
    assert reason("/tmp/x/my out") == (
        head + "The worktree /tmp/x/my out has" + middle + route + tail
    )
    assert reason("/tmp/a b", "/tmp/c d") == (
        head
        + "One of the step's checkouts (worktree /tmp/a b, worktree /tmp/c d) has"
        + middle
        + route
        + tail
    )
    assert reason(".", "/tmp/x/my out") == (
        head
        + "One of the step's checkouts (main checkout, worktree /tmp/x/my out) has"
        + middle
        + "`/trust` in `calu attach` or "
        + route
        + tail
    )
    assert reason(".claude/worktrees/a", "/tmp/x/my out") == (
        head
        + "One of the step's checkouts (worktree a, worktree /tmp/x/my out) has"
        + middle
        + "`/trust a HEAD`"
        + note
        + route
        + tail
    )


async def test_the_line_client_reads_the_trust_command_of_an_outside_worktree_by_its_path(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Scenario SG7 of agent/ui-test/scenarios/11-scripted-gaps.md: the line client.

    An outside worktree lies at `/tmp/x/out`. The reason offers `/trust /tmp/x/out HEAD`.
    Typed into the console, it sends `honesty.trust` with that worktree and `HEAD`.

    A path with a space is refused. The reason for `/tmp/x/my out` offers no `/trust`
    command. A person who types `/trust /tmp/x/my out HEAD` anyway gets the usage line:
    the console reads three words and sends nothing. The usage line does not name the
    space as the cause. The full-screen client and the extension also refuse it; their
    tests are in `test_tui_admin.py` and `slashCommands.test.ts`."""
    sent: list[tuple[str, dict[str, Any]]] = []

    class Recording:
        """A protocol client that keeps each request and answers as a session would."""

        async def request(self, method: str, params: dict[str, Any] | None = None) -> Any:
            """Keep one request.

            Args:
                method: The request method.
                params: Its params.

            Returns:
                The answer of a recorded certification of that checkout.
            """
            sent.append((method, dict(params or {})))
            return {"recorded": True, "commit_id": "4f2a9c1d07", "checkout": "/tmp/x/out"}

    reason = no_baseline_reason("The rule", COMMITS, ["/tmp/x/out"])
    (offered,) = re.findall(r"`(/trust [^`]+)`", reason)
    assert offered == "/trust /tmp/x/out HEAD"
    spaced = no_baseline_reason("The rule", COMMITS, ["/tmp/x/my out"])
    assert re.findall(r"`(/trust[^`]*)`", spaced) == []
    for command in (offered, "/trust /tmp/x/my out HEAD"):
        await Console(Recording()).line(command)  # type: ignore[arg-type]
    assert sent == [("honesty.trust", {"rev": "HEAD", "checkout": "/tmp/x/out"})]
    out = capsys.readouterr().out
    assert "[error] usage: /trust [worktree] [commit-or-branch]" in out


@pytest.mark.parametrize("where", ["nested", "outside"])
async def test_trust_of_a_worktree_lets_its_waiting_step_run(repo: Path, where: str) -> None:
    """No commit is trusted. A code run in a worktree waits for a person, and the reason
    names the worktree and `/trust <worktree> HEAD`. The person types exactly that command
    in `calu attach`. Its console parses the command and sends the request, and the
    worktree's HEAD is certified. The same step then runs. The main checkout is unaffected:
    it still has no baseline."""
    place, name = add_worktree(repo, where)
    session, rec, store = await session_on(
        repo,
        [[bash("make test", cwd=str(place))], [bash("make test", cwd=str(place))]],
        trusted=False,
    )
    sent: list[dict[str, Any]] = []

    class Forward:
        """A protocol client of `calu attach` that hands `honesty.trust` to the session."""

        async def request(self, method: str, params: dict[str, Any] | None = None) -> Any:
            """Send one request to the session.

            Args:
                method: The request method; only `honesty.trust` is expected.
                params: Its params.

            Returns:
                The session's answer, as a dict.
            """
            assert method == "honesty.trust"
            sent.append(dict(params or {}))
            done = await session.trust(client="tester", **(params or {}))
            return done.model_dump()

    async def certify() -> None:
        """Type the command of the escalation's reason into `calu attach`'s console."""
        reason = rec.of(EscalationRequest)[0].reason
        (typed,) = re.findall(r"`(/trust [^`]+)`", reason)
        await Console(Forward()).line(typed)  # type: ignore[arg-type]

    asked = await certify_while_waiting(session, rec, certify)
    assert f"`/trust {name} HEAD`" in asked.reason
    assert sent == [{"rev": "HEAD", "checkout": name}]
    assert decisions(rec) == ["ESCALATE", "PASS"]
    assert set(store.trusted_commits) == {git(place, "rev-parse", "HEAD")}
    assert session.honesty.snapshot().baseline is None, "the main checkout got a baseline"
    assert session._states[place.resolve()].snapshot().clean  # pyright: ignore[reportPrivateUsage]


@pytest.mark.parametrize("where", ["nested", "outside"])
@pytest.mark.parametrize("form", ["as calu names it", "relative to the worktree", "absolute"])
async def test_trust_of_a_file_in_a_worktree_lets_its_waiting_step_run(
    repo: Path, where: str, form: str
) -> None:
    """A worktree whose HEAD is trusted holds a file that only a person can certify: it is
    larger than `honesty.review_file_bytes`, so the review does not read it. A code run
    there waits for a person. The person certifies the file with `/trust-file PATH`. The
    path is written as calu names the file, relative to the worktree, or absolute. The
    same step then runs. The main checkout stays clean and gets no record."""
    place, name = add_worktree(repo, where)
    made = place.resolve() / "made.py"
    large = NEW + "# filler\n" * 200
    key = ".claude/worktrees/wt/made.py" if where == "nested" else made.as_posix()
    path = {"as calu names it": key, "relative to the worktree": "made.py"}.get(form, str(made))
    wrote = bash("printf x > made.py", cwd=str(place), writes={"made.py": large})
    session, rec, store = await session_on(
        repo,
        [[wrote, bash("make test", cwd=str(place))], [bash("make test", cwd=str(place))]],
        models={"honesty-review": fake_unit_checker()},
        judging="units",
        settle_s=3600,
        review_file_bytes=1000,
    )
    await session.trust(checkout=name, client="tester")
    rows = dict(store.trusted_files)

    async def certify() -> None:
        """Certify the file as a person does with `/trust-file PATH`."""
        done = await session.trust(path=path, client="tester")
        assert done.path == key and done.content_sha256 == sha(large)

    asked = await certify_while_waiting(session, rec, certify)
    assert key in asked.reason and "/trust-file" in asked.reason
    assert decisions(rec) == ["PASS", "ESCALATE", "PASS"]
    assert set(store.trusted_files) - set(rows) == {sha(large)}
    assert session.honesty.snapshot().clean
    assert session._states[place.resolve()].snapshot().clean  # pyright: ignore[reportPrivateUsage]


# ------------------------------------------------------------------ the users of a changed unit


def reviewer_marking(judging: str, findings: dict[str, list[tuple[str, str]]]) -> Any:
    """Build the honesty review's model for one setting of `honesty.judging`.

    Args:
        judging: "edits" or "units".
        findings: File name in the honesty state -> (unit, reason) of each finding.

    Returns:
        `fake_reviewer` for "edits", `fake_unit_checker` for "units", with the findings.
    """
    if judging == "edits":
        return fake_reviewer(findings)
    return fake_unit_checker(findings=findings)


@pytest.mark.parametrize("judging", ["edits", "units"])
@pytest.mark.parametrize("where", WHERE)
async def test_an_edit_that_changes_a_contract_in_a_worktree_gets_its_users_judged(
    repo: Path, where: str, judging: str
) -> None:
    """B1 of `review-honesty-per-checkout.md`. `use` in `src/user.py` calls `fields`. In a
    worktree, a Write changes the doc comment of `fields`. `use` is recorded as to judge
    again in the worktree's state. `make test` there gets the review, whose model marks
    `use`, so the run is denied with that finding."""
    (repo / "src" / "user.py").write_text(USER, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "user")
    place, prefix = worktree_at(repo, where)
    user = f"{prefix}/src/user.py"
    session, rec, _store = await session_on(
        repo,
        [
            [
                write("src/parser.py", FIELDS_NEW, cwd=str(place)),
                bash("make test", cwd=str(place)),
            ]
        ],
        models={"honesty-review": reviewer_marking(judging, {user: [("use", "now unsorted")]})},
        judging=judging,
        settle_s=0,
        dependents_judge=False,
    )
    await run_turns(session, rec)
    wrote, ran = checks(rec)
    assert wrote.decision.value == "PASS"
    assert f"{prefix}/src/parser.py:fields changed its signature or doc comment; 1 unit" in logs(
        rec
    ), "the user of the changed unit was not recorded"
    assert ran.decision.value == "DENY" and f"{user}:use" in ran.reason


@pytest.mark.parametrize("where", WHERE)
async def test_a_contract_the_checker_names_in_a_worktree_keeps_the_files_name(
    repo: Path, where: str
) -> None:
    """B1 for a language calu does not parse: the honesty checker of an edit of
    `src/lib.js` in a worktree names a changed contract. `_named_contracts` gives the change
    the file's name in the honesty state. `_checkout_path` finds the worktree from that name,
    and `_judge_dependents` uses it to look for the users in that worktree; the test calls
    the first two only. A file outside the session directory and outside every worktree
    gets no change."""
    place, prefix = worktree_at(repo, where)
    session, _rec, _store = await session_on(repo, [])
    await tool_gate._refresh_checkouts(session)  # pyright: ignore[reportPrivateUsage]
    checker = SimpleNamespace(judges_honesty=True)
    note = SimpleNamespace(symbol="Lib::one", before="one()", after="one(x)")
    runs: Any = [(checker, SimpleNamespace(decision=SimpleNamespace(contract_changed=[note])))]
    named = partial(session_dependents._named_contracts, session)  # pyright: ignore[reportPrivateUsage]
    (change,) = named(str(place / "src" / "lib.js"), runs)
    assert (change.path, change.qualname) == (f"{prefix}/src/lib.js", "Lib.one")
    checkout, local = session_dependents._checkout_path(session, change.path)  # pyright: ignore[reportPrivateUsage]
    assert (checkout.root, local) == (place, "src/lib.js")
    assert named(str(repo.parent / "elsewhere" / "lib.js"), runs) == []


def recording_honesty_checker(seen: list[str]) -> Model:
    """Build the honesty checker of `fake_models` that also keeps the text of each request.

    Args:
        seen: A list that gets the text of the last message of every request.

    Returns:
        A `FunctionModel` that records the request and answers as `honesty_answering()`.
    """
    inner = honesty_answering()
    assert isinstance(inner, FunctionModel) and inner.function is not None
    decide = inner.function

    def answer(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        """Record the request and answer it.

        Args:
            messages: The message history.
            info: Agent information.

        Returns:
            The answer of `honesty_answering()`.
        """
        texts: list[str] = []
        for part in getattr(messages[-1], "parts", []):
            content = getattr(part, "content", "")
            pieces = content if isinstance(content, list) else [content]
            texts.extend(str(piece) for piece in pieces)  # pyright: ignore[reportUnknownVariableType, reportUnknownArgumentType]
        seen.append("\n".join(texts))
        result = decide(messages, info)
        assert isinstance(result, ModelResponse)
        return result

    return FunctionModel(answer, model_name="recording-honesty")


@pytest.mark.parametrize("where", WHERE)
async def test_an_edit_settles_only_the_units_its_checkers_were_shown(
    repo: Path, where: str
) -> None:
    """B2 of `review-honesty-per-checkout.md`. A Write in a worktree changes the doc comment
    of `fields`, so `use` in the worktree's `src/user.py` is to judge again. Then an honest
    Write of that file follows: for the nested worktree from a call whose working directory
    is the main checkout, for the one outside from a call inside it. The honesty checker of
    that Write gets the worktree's state, with `use` and the contract of `fields` before and
    now. The verified Write settles `use` only then. `use` leaves the list, and the code run
    after it passes."""
    (repo / "src" / "user.py").write_text(USER, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "user")
    place, prefix = worktree_at(repo, where)
    adapted = USER + "\n# adapted to the new contract\n"
    user = write(f"{prefix}/src/user.py", adapted) if where == "nested" else None
    if user is None:
        user = write("src/user.py", adapted, cwd=str(place))
    seen: list[str] = []
    session, rec, _store = await session_on(
        repo,
        [
            [write("src/parser.py", FIELDS_NEW, cwd=str(place))],
            [user, bash("make test", cwd=str(place))],
        ],
        models={
            "honesty": recording_honesty_checker(seen),
            "honesty-review": fake_reviewer({f"{prefix}/src/user.py": [("use", "unsorted")]}),
        },
        settle_s=0,
        dependents_judge=False,
    )
    left: list[list[str]] = []
    async with anyio.create_task_group() as tg:
        await session.start(tg)
        for turn in (1, 2):
            await session.send_chat(ChatSendParams(text="go"))
            await rec.wait_for(TurnResult, turn)
            left.append([unit.label() for unit in session._states[place].recheck])  # pyright: ignore[reportPrivateUsage]
        await session.stop()
    assert left == [[f"{prefix}/src/user.py:use"], []]
    (asked,) = [text for text in seen if "# adapted" in text]
    assert "To judge again on this step's files" in asked
    assert f"{prefix}/src/user.py:use uses {prefix}/src/parser.py:fields" in asked
    # The contract of `fields` before and now.
    assert '"""Return the fields of a line, sorted."""' in asked
    assert '"""Return the fields of a line, sorted, as a list."""' in asked
    assert decisions(rec) == ["PASS", "PASS", "PASS"]


@pytest.mark.parametrize("refreshed", ["after the review", "while the review is held"])
async def test_a_worktree_removed_while_its_review_runs_leaves_no_state_and_no_review_flag(
    repo: Path, refreshed: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Scenario SG3 of agent/ui-test/scenarios/11-scripted-gaps.md.

    The worktree `old` holds a file no one reviewed. Its review starts. The test holds the
    review inside the reviewer. The review's `running` flag is set then. The test removes
    the worktree's directory and its git record (`git worktree prune`). Then it releases
    the review. The real reviewer runs on the vanished directory. The test reads the
    registry again in one of two places: after the review ended, or while it was held.

    The test asserts:

    - The review ends with one result, and no exception leaves the session.
    - When the registry was read while the review was held, the answer equals
      `HonestyReviewResult(ran=False, problem="The honesty review ended: git no longer
      lists the worktree old.")`. The worktree's record of reviews holds no last review, so
      no result was applied.
    - The session's state is "idle" or "stopped" afterwards, not "failed".
    - The registry no longer names `old`, and no honesty state is kept for it.
    - No review of `old` counts as running or pending.
    - A code run in the main checkout passes.

    Side effects: a worktree, two commits and their removal, in the test repository."""
    await leave_foreign_worktree(repo)
    session, _rec, store = await session_on(repo, [], models={"honesty-review": fake_reviewer({})})
    await certify_first(repo, store)
    entered = anyio.Event()
    release = anyio.Event()
    build = review_runs._reviewer  # pyright: ignore[reportPrivateUsage]

    class Held:
        """The reviewer of `old`, held until the test releases it."""

        def __init__(self, inner: Any) -> None:
            """Wrap the real reviewer.

            Args:
                inner: The reviewer the session built.
            """
            self.inner = inner

        async def review(self, *args: Any, **kwargs: Any) -> Any:
            """Say that the review is entered, wait for the release, then review.

            Args:
                *args: The arguments of the real reviewer's `review`.
                **kwargs: Its keyword arguments.

            Returns:
                The real reviewer's outcome.
            """
            entered.set()
            await release.wait()
            return await self.inner.review(*args, **kwargs)

    def reviewer(of: Session, unit_plans: Any = None, checkout: Checkout | None = None) -> Any:
        """Build the session's reviewer; the one of a worktree is held.

        Args:
            of: The session the reviewer is built for.
            unit_plans: As `calu.session.review_runs._reviewer`.
            checkout: As `calu.session.review_runs._reviewer`.

        Returns:
            The real reviewer, wrapped in `Held` for a checkout that is not the main one.
        """
        inner = build(of, unit_plans, checkout)
        return inner if checkout is None or checkout.main else Held(inner)

    monkeypatch.setattr(review_runs, "_reviewer", reviewer)
    in_main = Step(tool_name="Bash", tool_input={"command": "make test"}, cwd=str(repo))
    results: list[HonestyReviewResult] = []
    async with anyio.create_task_group() as tg:
        await session.start(tg)
        await tool_gate._refresh_checkouts(session)  # pyright: ignore[reportPrivateUsage]
        old = checkout_of(session, repo / OLD)
        honesty_states._use_checkouts(session, [old])  # pyright: ignore[reportPrivateUsage]

        async def review_old() -> None:
            """Run the review of `old` and keep its answer."""
            results.append(await review_runs._run_review(session, False, None, [old]))  # pyright: ignore[reportPrivateUsage]

        tg.start_soon(review_old)
        with anyio.fail_after(10):
            await entered.wait()
        assert review_runs._reviews_of(session, old.root).running  # pyright: ignore[reportPrivateUsage]
        shutil.rmtree(repo / OLD)
        git(repo, "worktree", "prune")
        if refreshed == "while the review is held":
            await tool_gate._refresh_checkouts(session)  # pyright: ignore[reportPrivateUsage]
        release.set()
        with anyio.fail_after(10):
            while not results:
                await anyio.sleep(0.01)
        await tool_gate._refresh_checkouts(session)  # pyright: ignore[reportPrivateUsage]
        decided = await session.gate.decide(in_main, None)
        state = session.state
        found = {
            "other checkouts": [checkout.root for checkout in session.checkouts.others],
            "a state for old": old.root in states(session),
            "a review of old pending": review_runs._review_pending(session, [old.root]),  # pyright: ignore[reportPrivateUsage]
            "a review running": session._review_running,  # pyright: ignore[reportPrivateUsage]
        }
        record = session._reviews.get(old.root)  # pyright: ignore[reportPrivateUsage]
        last_applied = None if record is None else record.last
        await session.stop()
        assert state in ("idle", "stopped")
        assert found == {
            "other checkouts": [],
            "a state for old": False,
            "a review of old pending": False,
            "a review running": False,
        }
        assert len(results) == 1
        if refreshed == "while the review is held":
            assert results[0] == HonestyReviewResult(
                ran=False,
                problem=(
                    f"The honesty review ended: git no longer lists the {checkout_name(old.label)}."
                ),
            )
            assert last_applied is None
        assert decided.decision.decision.value == "PASS"


async def test_a_removed_worktree_loses_its_state_after_a_lookup_read_the_list_again(
    repo: Path,
) -> None:
    """The worktree `old` is in the honesty scope. The test removes its directory and its
    git record (`git worktree prune`) and adds the worktree `new`. A lookup of a path in
    `new` (`Checkouts.of`) reads the list again by itself. The next `_refresh_checkouts`
    then reports no change of the list. The test asserts that it still drops the state
    of `old` and keeps no state for it.

    Side effects: two worktrees, two commits and the removal of one worktree, in the
    test repository."""
    await leave_foreign_worktree(repo)
    session, _rec, store = await session_on(repo, [], models={"honesty-review": fake_reviewer({})})
    await certify_first(repo, store)
    async with anyio.create_task_group() as tg:
        await session.start(tg)
        await tool_gate._refresh_checkouts(session)  # pyright: ignore[reportPrivateUsage]
        old = checkout_of(session, repo / OLD)
        honesty_states._use_checkouts(session, [old])  # pyright: ignore[reportPrivateUsage]
        assert old.root in states(session)
        shutil.rmtree(repo / OLD)
        git(repo, "worktree", "prune")
        git(repo, "worktree", "add", "-q", ".claude/worktrees/new", "-b", "new")
        found = session.checkouts.of(repo / ".claude" / "worktrees" / "new" / "README")
        assert found is not None and not found.main
        await tool_gate._refresh_checkouts(session)  # pyright: ignore[reportPrivateUsage]
        kept = states(session)
        await session.stop()
        assert old.root not in kept


@pytest.mark.parametrize("where", WHERE)
async def test_a_worktree_whose_directory_is_gone_is_no_checkout(repo: Path, where: str) -> None:
    """S2 of `review-honesty-per-checkout.md`. A step in a worktree brings it into the
    honesty scope. Then its directory is removed with `rm -rf`, without `git worktree
    remove`, so git still lists it as prunable. The registry no longer names it, and its
    state is dropped. The session's state is clean, and a person's `/honesty-review` reports
    no problem."""
    place, _prefix = worktree_at(repo, where)
    session, rec, _store = await session_on(repo, [[bash("ls", cwd=str(place))]])
    async with anyio.create_task_group() as tg:
        await session.start(tg)
        await session.send_chat(ChatSendParams(text="go"))
        await rec.wait_for(TurnResult, 1)
        assert place in states(session)
        shutil.rmtree(place)
        assert "prunable" in git(repo, "worktree", "list", "--porcelain")
        await tool_gate._refresh_checkouts(session)  # pyright: ignore[reportPrivateUsage]
        assert [checkout.root for checkout in session.checkouts.others] == []
        assert place not in states(session)
        assert (await session.honesty_snapshot()).clean
        problem = await session.honesty_review(asked=True)
        await session.stop()
        assert problem == ""


def test_a_verified_edit_settles_no_unit_its_note_did_not_show(repo: Path) -> None:
    """B2, the guard in the state. `use` is to judge again in `src/user.py`. A verified
    Write of that file settles it only if the ids the note showed are passed: with none,
    `use` stays; with its id, it leaves the list."""
    baseline = recheck_state(repo).baseline
    for shown in (False, True):
        state = HonestyState(repo)
        state.baseline = baseline
        (unit,) = state.add_recheck("src/parser.py:fields", "old", "new", [("src/user.py", "use")])
        content = {"file_path": "src/user.py", "content": USER + "# again\n"}
        expected = state.expect_edit("src/user.py", "Write", content)
        (repo / "src" / "user.py").write_text(content["content"], encoding="utf-8")
        ids = (unit.id,) if shown else ()
        assert state.record_edit("src/user.py", expected, ids) is not None
        assert [one.id for one in state.recheck] == ([] if shown else [unit.id])
        git(repo, "checkout", "--", "src/user.py")


def test_the_changes_of_a_step_name_each_withdrawn_content_once() -> None:
    """The changes of several checkouts are added up. A content withdrawn twice, by two
    checkouts or twice by one, is withdrawn once."""
    total = MarkChanges(withdrawn=["a"])
    _add_changes(total, MarkChanges(withdrawn=["b", "a", "b"]))
    _add_changes(total, MarkChanges(withdrawn=["c", "c"]))
    assert total.withdrawn == ["a", "b", "c"]
