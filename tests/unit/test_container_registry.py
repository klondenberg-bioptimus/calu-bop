"""The registry of containers calu installed itself in, and `calu upgrade` offering them.

Every test works on a registry file below the test's temporary directory (the autouse
fixture `isolated_container_registry`). Docker, the download and the installers are fakes
that record their arguments; no command runs and nothing is printed when a test passes.
"""

import io
import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest

from calu import cli, container_registry, containers, upgrade
from calu.container_registry import RegistryError, entries, forget, record

FORK = "https://github.com/someone/calu-fork"
OLD = "calu 0.1.0 (commit " + "a" * 40 + ")"
NEW_COMMIT = "b" * 40
NEW = f"calu 0.1.0 (commit {NEW_COMMIT})"
WHEN = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)


def test_record_replaces_by_name_and_forget_removes(tmp_path: Path) -> None:
    """A second record of a name replaces the first in its place; forget drops named ones."""
    path = tmp_path / "state" / "containers.json"
    assert entries(path) == []
    record(path, "a", "1" * 64, FORK, "main", OLD, WHEN)
    record(path, "b", "2" * 64, FORK, "main", OLD, WHEN)
    record(path, "a", "3" * 64, FORK, NEW_COMMIT, NEW, WHEN)
    found = entries(path)
    assert [(item.name, item.id[0], item.calu) for item in found] == [
        ("b", "2", OLD),
        ("a", "3", NEW),
    ]
    assert found[1].recorded_at == "2026-12-09T12:00:00+00:00"
    assert path.stat().st_mode & 0o777 == 0o600
    forget(path, ["b", "unknown"])
    assert [item.name for item in entries(path)] == ["a"]


def test_a_registry_others_may_write_or_a_broken_one_is_refused(tmp_path: Path) -> None:
    """Root runs an installer in the containers the file names, so it must be the reader's alone."""
    path = tmp_path / "containers.json"
    record(path, "a", "1" * 64, FORK, "main", OLD, WHEN)
    path.chmod(0o620)
    with pytest.raises(RegistryError, match="alone to write"):
        entries(path)
    path.chmod(0o600)
    path.write_text("{}")
    with pytest.raises(RegistryError, match="no registry"):
        entries(path)


def test_commit_of_reads_the_version_line() -> None:
    """The commit in parentheses; None for a line without one."""
    assert containers.commit_of(NEW) == NEW_COMMIT
    assert containers.commit_of("calu 0.1.0") is None


class FakeDocker:
    """Docker with three containers: `up` runs, `down` is stopped, `other` has a new id.

    `calu --version` in `up` prints OLD until an installer ran there, then NEW. Every other
    name is unknown to Docker.
    """

    def __init__(self) -> None:
        """Start with nothing installed; `seen` records (arguments, standard input)."""
        self.seen: list[tuple[list[str], str | None]] = []
        self.installed = False

    def __call__(self, args: list[str], stdin: str | None) -> subprocess.CompletedProcess[str]:
        """Answer one docker command as the containers would."""
        self.seen.append((args, stdin))
        if args[:2] == ["docker", "inspect"]:
            name = args[-1]
            known = {"up": ("1" * 64, True), "down": ("2" * 64, False), "other": ("9" * 64, True)}
            if name not in known:
                return subprocess.CompletedProcess(args, 1, "", f"No such object: {name}")
            ident, running = known[name]
            shown = {"Id": ident, "State": {"Running": running}, "NetworkSettings": {}}
            return subprocess.CompletedProcess(args, 0, json.dumps([shown]), "")
        if args[-2:] == ["-c", containers.PROBE_SCRIPT]:
            return subprocess.CompletedProcess(args, 0, "has=bash\n", "")
        if args[-2:] == ["calu", "--version"]:
            return subprocess.CompletedProcess(args, 0, (NEW if self.installed else OLD) + "\n", "")
        if "--source" in args:
            self.installed = True
        return subprocess.CompletedProcess(args, 0, "", "")


def registry_of_four() -> Path:
    """Record `up`, `down`, `other` (recorded with an old id) and `gone`; return the file."""
    path = container_registry.default_path()
    for name, ident in (("up", "1"), ("down", "2"), ("other", "3"), ("gone", "4")):
        record(path, name, ident * 64, FORK, "a" * 40, OLD, WHEN)
    return path


def test_survey_tells_the_four_states_apart() -> None:
    """Outdated when it runs with another calu, stopped, replaced by a new id, gone."""
    docker = FakeDocker()
    found = containers.survey(entries(registry_of_four()), NEW, docker)
    assert [(item.entry.name, item.state) for item in found] == [
        ("up", "outdated"),
        ("down", "stopped"),
        ("other", "replaced"),
        ("gone", "gone"),
    ]
    assert (
        containers.survey(entries(container_registry.default_path())[:1], OLD, docker)[0].state
        == "current"
    )


def upgrade_with(
    argv: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[FakeDocker, list[str]]:
    """Run `calu upgrade` with fakes: this machine's install record names the fork at main,
    the new calu reports NEW, the download returns a made-up script.

    Returns:
        The fake Docker and the downloaded addresses.
    """
    monkeypatch.setattr("sys.prefix", str(tmp_path))
    monkeypatch.setattr(upgrade, "direct_url", lambda: {})
    (tmp_path / upgrade.RECORD_NAME).write_text(f"source={FORK}\nref=main\n")
    (tmp_path / upgrade.RECORD_NAME).chmod(0o644)
    monkeypatch.setattr(cli, "_installed_version_line", lambda: NEW)
    fetched: list[str] = []

    def fetch(url: str) -> str:
        """Record the address; return a made-up script."""
        fetched.append(url)
        return "#!/usr/bin/env bash\necho fake\n"

    docker = FakeDocker()
    args = cli.build_parser().parse_args(["upgrade", *argv])
    cli.cmd_upgrade(args, None, fetch, lambda command: 0, docker)  # type: ignore[arg-type]
    return docker, fetched


def test_upgrade_installs_the_new_commit_in_the_running_recorded_container(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """With `--containers`: `up` gets install.sh of the new commit; the gone and replaced
    ones are forgotten, the stopped one is kept and named."""
    path = registry_of_four()
    docker, fetched = upgrade_with(["--containers"], tmp_path, monkeypatch)
    assert (
        fetched[-1]
        == f"https://raw.githubusercontent.com/someone/calu-fork/{NEW_COMMIT}/install.sh"
    )
    installs = [(args, stdin) for args, stdin in docker.seen if "--source" in args]
    assert len(installs) == 1
    args, stdin = installs[0]
    assert args[:6] == ["docker", "exec", "-i", "-u", "root", "up"]
    assert args[-4:] == ["--source", FORK, "--ref", NEW_COMMIT]
    assert stdin == "#!/usr/bin/env bash\necho fake\n"
    found = {item.name: item for item in entries(path)}
    assert sorted(found) == ["down", "up"]
    assert (found["up"].ref, found["up"].calu) == (NEW_COMMIT, NEW)
    out = capsys.readouterr().out
    assert "Docker container down: not running, left as it is" in out
    assert "Docker container up has " + NEW in out and "container keeps running" in out
    assert "--stop" not in out and "docker st" not in out


def test_upgrade_without_a_terminal_or_with_no_containers_installs_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Without a terminal the question is answered no; `--no-containers` asks Docker nothing."""
    registry_of_four()
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    docker, _ = upgrade_with([], tmp_path, monkeypatch)
    assert not any("--source" in args for args, _ in docker.seen)
    assert "upgrade --containers" in capsys.readouterr().out
    docker, _ = upgrade_with(["--no-containers"], tmp_path, monkeypatch)
    assert docker.seen == []


def test_the_question_names_a_docker_container(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A container's name alone could be anything; the question says it is a Docker container.

    Standard input claims to be a terminal, so the question is asked; `ask` is a fake that
    records it and answers no.
    """
    registry_of_four()
    asked: list[str] = []

    def answer(prompt: str, default: str | None, flag: str) -> str:
        """Record the question and answer no."""
        asked.append(prompt)
        return "no"

    monkeypatch.setattr(cli, "ask", answer)
    monkeypatch.setattr("sys.stdin", Terminal(""))
    upgrade_with([], tmp_path, monkeypatch)
    assert asked == [f"Install calu at {NEW_COMMIT[:12]} in the Docker container up too? yes/no"]


class Terminal(io.StringIO):
    """Standard input that claims to be a terminal, holding the given text."""

    def isatty(self) -> bool:
        """Claim to be a terminal.

        Returns:
            True.
        """
        return True


def test_an_empty_answer_on_a_terminal_installs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Enter alone at the question means yes: `up` gets the installer."""
    registry_of_four()
    monkeypatch.setattr("sys.stdin", Terminal("\n"))
    monkeypatch.setattr("builtins.input", lambda shown: "")
    docker, _ = upgrade_with([], tmp_path, monkeypatch)
    assert [args[5] for args, _ in docker.seen if "--source" in args] == ["up"]
