"""`calu serve` runs one session per directory (`serve.one_session_per_directory`).

The owner, 2026-12-05: "When a new session starts for a project dir, all others in that
project dir (locally, handled by calu-serve) should get stopped." The server's `_host` runs
here with real sessions on scripted fake runners. A fake replaces `run_from`; it builds the
session as `calu.run` does, with the server's `on_session` and `on_event`.
"""

import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anyio
import pytest
from anyio.abc import TaskGroup

from calu import serve, session_requests
from calu.claude import FakeRunner, FakeScript
from calu.config import Config, ServeConfig
from calu.protocol.messages import Log
from calu.run import both
from calu.serve import Occupant, ServeOptions, Server
from calu.session import Session, lifecycle
from calu.session_requests import SessionRequest
from calu.store import MemorySessionStore
from calu.testing import fake_models
from tests.unit.helpers import Recorder, default_settings

pytestmark = pytest.mark.anyio


class NamedStore(MemorySessionStore):
    """An in-memory store whose session rows get ids of their own, "row-1", "row-2", ..."""

    rows = 0
    """How many rows the stores of this test module have created."""

    async def start(self, identity: Any) -> str:
        """Record the start as `MemorySessionStore` does, under a new id.

        Args:
            identity: What the session records about itself.

        Returns:
            The new id.
        """
        await super().start(identity)
        NamedStore.rows += 1
        self.session_id = f"row-{NamedStore.rows}"
        return self.session_id


def _runner(script: FakeScript, workspace: Path) -> FakeRunner:
    """Build a fake runner whose Claude session id is a new UUID, as Claude Code's are.

    `calu serve` refuses to resume an id that is no UUID; the fake's own id is not one.

    Args:
        script: The scripted turns.
        workspace: The session's directory.

    Returns:
        The runner.
    """
    runner = FakeRunner(script, workspace)
    runner.session_id = str(uuid.uuid4())
    return runner


class Hosting:
    """A server whose sessions are real sessions on fake runners, without a database.

    `sessions` maps a request id to the session `run_from` built, and `events` maps it to
    the recorder of that session's events. `groups` maps it to the task group the session
    runs in. `ended` holds the request ids whose `run_from` has ended, by a return or a
    cancellation, and with it the session's task group.
    """

    def __init__(
        self, projects: Path, monkeypatch: pytest.MonkeyPatch, max_sessions: int = 10
    ) -> None:
        """Build the server and replace `run_from` and `session_requests.finish`.

        Args:
            projects: The server's projects directory.
            monkeypatch: Replaces the two functions for the test.
            max_sessions: The server's `ServeOptions.max_sessions`.
        """
        self.server = Server(
            source=None,  # type: ignore[arg-type]
            hidden=set(),
            options=ServeOptions(projects=projects.resolve(), max_sessions=max_sessions),
            hostname="h",
            user="u",
        )
        self.ended: set[int] = set()
        self.configs: dict[int, Config] = {}
        """Request id -> the configuration its session gets; the default if missing."""
        self.sessions: dict[int, Session] = {}
        self.events: dict[int, Recorder] = {}
        self.groups: dict[int, TaskGroup] = {}
        self._next = 0
        self._claimed = 0
        """The request whose session `_run_from` builds next (`host` hosts one at a time)."""
        monkeypatch.setattr(serve, "run_from", self._run_from)
        monkeypatch.setattr(session_requests, "finish", self._finish)

    async def _finish(self, *_args: Any, **_kwargs: Any) -> bool:
        """Stand in for `session_requests.finish`: write nothing and report success.

        Args:
            *_args: Ignored.
            **_kwargs: Ignored.

        Returns:
            True.
        """
        return True

    async def _run_from(
        self,
        _source: Any,
        _hidden: Any,
        options: Any,
        _runner_factory: Any,
        _checker_models: Any,
        *,
        on_serving: Any,
        on_ready: Any,
        on_event: Any,
        on_session: Any,
    ) -> int:
        """Run a real session in `options.workspace` as `calu.run` would, until cancelled.

        Args:
            _source: Ignored.
            _hidden: Ignored.
            options: The run's options; `workspace` and `resume_id` are used.
            _runner_factory: Ignored; a fake runner with an empty script runs.
            _checker_models: Ignored; fake models check.
            on_serving: The server's callback for the session's own token.
            on_ready: The server's callback once the session can be attached to.
            on_event: The server's event sink, after the test's recorder.
            on_session: The server's callback with the created session.

        Returns:
            0 once the session was stopped. The request id is in `ended` when the call ends,
            also by a cancellation.
        """
        key = self._claimed
        workspace = Path(options.workspace)
        recorder = Recorder()
        script = FakeScript(turns=[])
        session = Session(
            workspace,
            default_settings(workspace, self.configs.get(key)),
            NamedStore(),  # type: ignore[arg-type]  # its `session_id` is a str, not None
            lambda: _runner(script, workspace),
            both(recorder, on_event),
            checker_models=fake_models(),
            snapshot_root=workspace.parent / f"{workspace.name}-{key}-snapshots",
        )
        # `calu serve` runs its sessions with `stay`, which resumes a run that ended by
        # itself (D282). A stop calu asked for is never resumed.
        session.auto_resume = True
        self.sessions[key] = session
        self.events[key] = recorder
        on_session(session)
        try:
            async with anyio.create_task_group() as tg:
                self.groups[key] = tg
                try:
                    await session.start(tg, options.resume_id)
                    await on_serving("ws://127.0.0.1:1", "token")
                    await on_ready(session.store.session_id, "ws://127.0.0.1:1")
                    await anyio.sleep_forever()
                finally:
                    # End the session as `calu.run` does: stop it inside its task group, then
                    # cancel the group.
                    with anyio.CancelScope(shield=True):
                        await session.stop()
                    tg.cancel_scope.cancel()
        finally:
            # Also when a cancellation from outside ends the run.
            self.ended.add(key)
        return 0

    async def host(
        self,
        tg: TaskGroup,
        directory: Path,
        config: Config | None = None,
        resume: str | None = None,
    ) -> int:
        """Claim a request for `directory`, host it in `tg`, and wait until its session is idle.

        Args:
            tg: The task group the request's `_host` runs in.
            directory: The session's directory.
            config: The configuration of its session; None for the default.
            resume: The Claude session id the request resumes; None for a new conversation.

        Returns:
            The request id.
        """
        self._next += 1
        key = self._next
        request = SessionRequest(
            hostname="h",
            os_user="u",
            directory=str(directory),
            id=key,
            state="claimed",
            kind="resume" if resume is not None else "new",
            claude_session_id=resume,
        )
        self.server.sessions[key] = request
        if config is not None:
            self.configs[key] = config
        self._claimed = key
        tg.start_soon(self.server._host, None, request)  # type: ignore[arg-type]  # no database
        with anyio.fail_after(10):
            while key not in self.sessions or self.sessions[key].state != "idle":
                await anyio.sleep(0.02)
        return key


def _warnings(recorder: Recorder) -> list[str]:
    """Return the texts of the `log` warnings a session's clients got.

    Args:
        recorder: The session's recorder.

    Returns:
        The messages, in order.
    """
    return [event.message for event in recorder.of(Log) if event.level == "warning"]


async def test_a_second_session_in_a_directory_stops_the_first_and_says_why(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    project = tmp_path / "project"
    project.mkdir()
    hosting = Hosting(tmp_path, monkeypatch)
    async with anyio.create_task_group() as tg:
        first = await hosting.host(tg, project)
        second = await hosting.host(tg, project)
        old, new = hosting.sessions[first], hosting.sessions[second]
        assert old.state == "stopped"
        assert new.state == "idle"
        (warning,) = _warnings(hosting.events[first])
        assert f"Session {new.store.session_id} started in the same directory" in warning
        assert f"`/start {old.session_id}` in a client takes this conversation up again" in warning
        # A stop calu asked for is not resumed by the session itself (D282).
        await anyio.sleep(0.5)
        assert old.state == "stopped"
        # The second session heard nothing of it.
        assert _warnings(hosting.events[second]) == []
        out = capsys.readouterr().out
        assert out.count("[serve] stopped session") == 1
        assert f"[serve] stopped session {old.store.session_id} in {project.resolve()}" in out
        tg.cancel_scope.cancel()


async def test_stopped_sessions_do_not_count_against_the_limit_and_the_oldest_ends_for_good(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Eleven starts in one directory with a limit of ten: all start, one runs.

    The server keeps at most ten sessions. The eleventh start ends the oldest stopped one for
    good: its task ends, its row stays as "stopped", and its conversation can be resumed.
    """
    project = tmp_path / "project"
    project.mkdir()
    hosting = Hosting(tmp_path, monkeypatch, max_sessions=10)
    async with anyio.create_task_group() as tg:
        keys = [await hosting.host(tg, project) for _ in range(11)]
        states = [hosting.sessions[key].state for key in keys]
        assert states == ["stopped"] * 10 + ["idle"]
        assert len(hosting.server.sessions) == 10
        first = keys[0]
        with anyio.fail_after(10):
            while first not in hosting.ended:
                await anyio.sleep(0.02)
        assert first not in hosting.server.sessions
        assert first not in hosting.server.occupants
        assert hosting.ended == {first}
        # Its row is closed as stopped, not removed; the conversation stays resumable.
        old = hosting.sessions[first]
        assert isinstance(old.store, MemorySessionStore)
        assert old.store.ended == "stopped"
        assert old.session_id is not None
        resumed = await hosting.host(tg, project, resume=old.session_id)
        assert hosting.sessions[resumed].state == "idle"
        assert len(hosting.server.sessions) == 10
        tg.cancel_scope.cancel()


async def test_a_full_server_of_running_sessions_still_refuses_a_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    directories = [tmp_path / name for name in ("a", "b", "c")]
    for directory in directories:
        directory.mkdir()
    hosting = Hosting(tmp_path, monkeypatch, max_sessions=2)
    async with anyio.create_task_group() as tg:
        running = [await hosting.host(tg, directory) for directory in directories[:2]]
        request = SessionRequest(
            hostname="h", os_user="u", directory=str(directories[2]), id=99, state="claimed"
        )
        hosting.server.sessions[99] = request
        with anyio.fail_after(10):
            await hosting.server._host(None, request)  # type: ignore[arg-type]  # no database
        captured = capsys.readouterr()
        out = captured.out + captured.err
        assert (
            "[serve] refused: this server already runs 2 sessions, its limit (`calu serve "
            "--max-sessions`); shut one down first" in out
        )
        assert sorted(hosting.server.sessions) == running
        assert [hosting.sessions[key].state for key in running] == ["idle", "idle"]
        tg.cancel_scope.cancel()


async def test_a_stopped_sessions_conversation_can_be_resumed_but_a_running_ones_cannot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    """A session resumes conversation X. Another start in its directory stops it. A new
    resume of X is accepted: the stopped session ends for good and leaves the server, and
    one session holds X. A further resume of X, while that session runs, is refused with
    the server's text."""
    project = tmp_path / "project"
    project.mkdir()
    conversation = str(uuid.uuid4())
    hosting = Hosting(tmp_path, monkeypatch)
    async with anyio.create_task_group() as tg:
        first = await hosting.host(tg, project, resume=conversation)
        await hosting.host(tg, project)
        assert hosting.sessions[first].state == "stopped"
        resumed = await hosting.host(tg, project, resume=conversation)
        assert hosting.sessions[resumed].state == "idle"
        with anyio.fail_after(10):
            while first not in hosting.ended:
                await anyio.sleep(0.02)
        assert first not in hosting.server.sessions
        assert first not in hosting.server.occupants
        holders = [
            key
            for key, request in hosting.server.sessions.items()
            if request.claude_session_id == conversation
        ]
        assert holders == [resumed]
        capsys.readouterr()
        request = SessionRequest(
            hostname="h",
            os_user="u",
            directory=str(project),
            id=99,
            state="claimed",
            kind="resume",
            claude_session_id=conversation,
        )
        hosting.server.sessions[99] = request
        with anyio.fail_after(10):
            await hosting.server._host(None, request)  # type: ignore[arg-type]  # no database
        captured = capsys.readouterr()
        assert (
            f"[serve] refused: this server already runs the conversation {conversation}; "
            "attach to it, or fork it" in captured.out + captured.err
        )
        assert hosting.sessions[resumed].state == "idle"
        tg.cancel_scope.cancel()


async def test_sessions_in_other_directories_and_in_a_worktree_below_keep_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """A subagent's worktree is another directory, even inside the project."""
    project, other = tmp_path / "project", tmp_path / "other"
    # `calu serve` starts no session in a hidden directory, so not below `.claude/worktrees`.
    worktree = project / "worktrees" / "agent-1"
    for directory in (project, other, worktree):
        directory.mkdir(parents=True)
    hosting = Hosting(tmp_path, monkeypatch)
    async with anyio.create_task_group() as tg:
        keys = [await hosting.host(tg, directory) for directory in (project, other, worktree)]
        assert [hosting.sessions[key].state for key in keys] == ["idle"] * 3
        assert all(_warnings(hosting.events[key]) == [] for key in keys)
        tg.cancel_scope.cancel()


async def test_a_symlink_to_the_directory_counts_as_the_same_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    project = tmp_path / "project"
    project.mkdir()
    (tmp_path / "link").symlink_to(project)
    hosting = Hosting(tmp_path, monkeypatch)
    async with anyio.create_task_group() as tg:
        first = await hosting.host(tg, project)
        await hosting.host(tg, tmp_path / "link")
        assert hosting.sessions[first].state == "stopped"
        tg.cancel_scope.cancel()


async def test_with_the_setting_off_both_sessions_keep_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """The starting session's setting decides."""
    project = tmp_path / "project"
    project.mkdir()
    hosting = Hosting(tmp_path, monkeypatch)
    off = Config(serve=ServeConfig(one_session_per_directory=False))
    async with anyio.create_task_group() as tg:
        first = await hosting.host(tg, project)
        second = await hosting.host(tg, project, off)
        assert hosting.sessions[first].state == "idle"
        assert hosting.sessions[second].state == "idle"
        assert _warnings(hosting.events[first]) == []
        tg.cancel_scope.cancel()


async def test_a_person_who_starts_the_stopped_session_again_stops_the_other(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Only a person's start brings the stopped session back; the newest start wins."""
    project = tmp_path / "project"
    project.mkdir()
    hosting = Hosting(tmp_path, monkeypatch)
    async with anyio.create_task_group() as tg:
        first = await hosting.host(tg, project)
        second = await hosting.host(tg, project)
        old, new = hosting.sessions[first], hosting.sessions[second]
        assert old.state == "stopped"
        # `/start <id>` in a client of the stopped session does this (`session.start`).
        await old.start(hosting.groups[first], old.session_id)
        assert old.state == "idle"
        assert new.state == "stopped"
        (warning,) = _warnings(hosting.events[second])
        assert f"Session {old.store.session_id} started in the same directory" in warning
        tg.cancel_scope.cancel()


async def test_a_session_whose_claude_code_ended_does_not_resume_over_a_new_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    """A resume that is pending when the new session starts does not happen.

    The first session's Claude Code ends by itself, and its automatic resume (D282) is
    held until the second session runs. Without the stop of the ended session, the resume
    would start the first session again, and that start would stop the second.
    """
    project = tmp_path / "project"
    project.mkdir()
    hosting = Hosting(tmp_path, monkeypatch)
    async with anyio.create_task_group() as tg:
        first = await hosting.host(tg, project)
        old = hosting.sessions[first]
        resume = lifecycle._resume_after_end  # pyright: ignore[reportPrivateUsage]
        pending, release, decided = anyio.Event(), anyio.Event(), anyio.Event()

        async def held(*args: Any) -> None:
            """Run the session's automatic resume once `release` is set.

            Args:
                *args: The arguments of `calu.session.lifecycle._resume_after_end`, the
                    session first.
            """
            pending.set()
            await release.wait()
            await resume(*args)
            decided.set()

        monkeypatch.setattr(lifecycle, "_resume_after_end", held)
        assert old.runner is not None
        await old.runner.stop()  # the runner ends without `Session.stop`
        with anyio.fail_after(10):
            await pending.wait()
        assert old.state == "stopped"
        second = await hosting.host(tg, project)
        new = hosting.sessions[second]
        release.set()
        with anyio.fail_after(10):
            await decided.wait()
        await anyio.sleep(0.2)
        assert old.state == "stopped"
        assert new.state == "idle"
        # The session had ended by itself: nobody is told that calu stopped it.
        assert _warnings(hosting.events[first]) == []
        assert _warnings(hosting.events[second]) == []
        assert "[serve] stopped session" not in capsys.readouterr().out
        tg.cancel_scope.cancel()


async def test_a_stop_that_hangs_is_given_up_and_the_new_session_starts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    project = tmp_path / "project"
    project.mkdir()
    hosting = Hosting(tmp_path, monkeypatch)
    monkeypatch.setattr(serve, "STOP_WAIT_S", 0.2)
    async with anyio.create_task_group() as tg:
        first = await hosting.host(tg, project)
        old = hosting.sessions[first]
        stop, release = old.stop, anyio.Event()

        async def hanging() -> None:
            """Stop the session only once `release` is set."""
            await release.wait()
            await stop()

        monkeypatch.setattr(old, "stop", hanging)
        with caplog.at_level("WARNING", logger="calu.serve"):
            second = await hosting.host(tg, project)  # fails if the start waits for the stop
        assert hosting.sessions[second].state == "idle"
        assert old.state == "idle", "the stop was given up, so the session still runs"
        (record,) = [r for r in caplog.records if "did not stop within" in r.getMessage()]
        assert f"session {old.store.session_id} in {project.resolve()}" in record.getMessage()
        # Its clients were told before the stop began.
        assert len(_warnings(hosting.events[first])) == 1
        release.set()  # the test's own end stops the session
        tg.cancel_scope.cancel()


async def test_the_end_of_the_server_does_not_wait_for_a_stop_that_hangs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    """`_serve` calls `_abandon_stops` when it ends; here the test calls it."""
    project = tmp_path / "project"
    project.mkdir()
    hosting = Hosting(tmp_path, monkeypatch)
    async with anyio.create_task_group() as tg:
        first = await hosting.host(tg, project)
        old = hosting.sessions[first]
        stop, release, begun = old.stop, anyio.Event(), anyio.Event()

        async def hanging() -> None:
            """Stop the session only once `release` is set."""
            begun.set()
            await release.wait()
            await stop()

        monkeypatch.setattr(old, "stop", hanging)
        ended = anyio.Event()

        async def supersede() -> None:
            """Stop the first session for a second one, as `_starting` does."""
            occupant = hosting.server.occupants[first]
            await hosting.server._supersede(occupant, occupant)
            ended.set()

        with caplog.at_level("WARNING", logger="calu.serve"):
            tg.start_soon(supersede)
            with anyio.fail_after(10):
                await begun.wait()
            await anyio.sleep(0.1)
            assert not ended.is_set(), "it waits for the stop, up to STOP_WAIT_S"
            hosting.server._abandon_stops()
            with anyio.fail_after(10):
                await ended.wait()
        assert hosting.server._stops_open == set()
        assert not [r for r in caplog.records if "did not stop within" in r.getMessage()]
        release.set()  # the test's own end stops the session
        tg.cancel_scope.cancel()


async def test_an_occupant_that_has_not_begun_its_start_is_left_alone(tmp_path: Path):
    """Two sessions start at once. The later start stops the earlier one; the two never stop
    each other."""
    server = Server(
        source=None,  # type: ignore[arg-type]
        hidden=set(),
        options=ServeOptions(projects=tmp_path.resolve()),
        hostname="h",
        user="u",
    )
    stopped: list[str] = []

    def stub(name: str) -> Any:
        """Build a stand-in for a session that records its stop.

        Args:
            name: Its name in `stopped`.

        Returns:
            The stand-in, running ("idle") with the default settings.
        """

        async def stop() -> None:
            """Record the stop."""
            stopped.append(name)

        async def emit(_event: Any) -> None:
            """Drop the event.

            Args:
                _event: Ignored.
            """

        return SimpleNamespace(
            state="idle",
            config=Config(),
            store=SimpleNamespace(session_id=name),
            session_id=None,
            emit=emit,
            stop=stop,
        )

    directory = str(tmp_path)
    server.occupants[1] = Occupant(stub("a"), directory)
    server.occupants[2] = Occupant(stub("b"), directory)
    # `b` begins its start before `a` has begun its own: `a` is not touched.
    await server._starting(2)
    assert stopped == []
    # `a` begins later and wins.
    await server._starting(1)
    assert stopped == ["b"]
