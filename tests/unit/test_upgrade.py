"""`calu upgrade` and the install record of `install.sh`, without a download or an install.

The record step of `install.sh` runs for real in bash, with a fake `uv` that names a folder
below the test's directory as its tool directory. Everything else uses fakes; no network is
used and nothing is installed.
"""

import os
import subprocess
from pathlib import Path

import pytest

from calu import cli, upgrade

SCRIPT = Path(__file__).resolve().parents[2] / "install.sh"
"""The repository's `install.sh`."""

FORK = "https://github.com/someone/calu-fork"
"""A made-up fork."""


def record_with_install_sh(tmp_path: Path, *options: str) -> subprocess.CompletedProcess[str]:
    """Run `check_system` and `record_source` of `install.sh` as this (non-root) user.

    Side effects: runs bash with the script's functions (its last line, `main "$@"`, is left
    out, so nothing is installed); a fake `uv` below `tmp_path` answers `uv tool dir` with
    `tmp_path/tools`, and the record is written to `tmp_path/tools/calu`.

    Args:
        tmp_path: The test's directory.
        *options: The script's options.

    Returns:
        The finished bash process.
    """
    (tmp_path / "tools" / "calu").mkdir(parents=True)
    fake_uv = tmp_path / "uv"
    fake_uv.write_text(f'#!/bin/sh\necho "{tmp_path / "tools"}"\n')
    fake_uv.chmod(0o755)
    functions = SCRIPT.read_text().replace('\nmain "$@"\n', "\n")
    body = f'{functions}\nUV="{fake_uv}"\ncheck_system "$@"\nrecord_source\n'
    return subprocess.run(
        ["bash", "-c", body, "install.sh", *options],
        capture_output=True,
        text=True,
        check=False,
    )


def choose_with_install_sh(script: str, *options: str) -> subprocess.CompletedProcess[str]:
    """Run `check_system` and `choose_source` of `install.sh` without a terminal.

    Side effects: runs bash with the script's functions (its last line, `main "$@"`, is left
    out, so nothing is installed), `CALU_INSTALL_NONINTERACTIVE` set and no standard input; it
    runs git in the checkout around `script` and prints `SOURCE REF` at the end.

    Args:
        script: The path `choose_source` gets ("" for a script read from a pipe).
        *options: The script's options.

    Returns:
        The finished bash process.
    """
    functions = SCRIPT.read_text().replace('\nmain "$@"\n', "\n")
    body = f'{functions}\ncheck_system "$@"\nchoose_source "{script}"\necho "$SOURCE $REF"\n'
    return subprocess.run(
        ["bash", "-c", body, "install.sh", *options],
        capture_output=True,
        text=True,
        check=False,
        stdin=subprocess.DEVNULL,
        env={**os.environ, "CALU_INSTALL_NONINTERACTIVE": "1"},
    )


def checkout(tmp_path: Path, origin: str | None) -> Path:
    """Create a git checkout with one commit on the branch `feature/x` and an `install.sh`.

    Side effects: runs git below `tmp_path` (`git init`, a commit with a made-up author, and
    `git remote add origin` when `origin` is given).

    Args:
        tmp_path: The test's directory.
        origin: The origin URL, or None for none.

    Returns:
        The path of the checkout's `install.sh`.
    """
    repo = tmp_path / "fork"
    repo.mkdir()
    script = repo / "install.sh"
    script.write_text("#!/usr/bin/env bash\n")

    def git(*args: str) -> None:
        """Run git in the checkout, failing the test on an error."""
        subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
            cwd=repo,
            check=True,
            capture_output=True,
        )

    git("init", "-q", "-b", "feature/x")
    git("add", "install.sh")
    git("commit", "-q", "-m", "x")
    if origin is not None:
        git("remote", "add", "origin", origin)
    return script


def test_install_sh_from_a_checkout_takes_its_origin_at_the_current_branch(
    tmp_path: Path,
) -> None:
    """Without a terminal the first choice is taken; an SSH origin becomes https."""
    script = checkout(tmp_path, "git@github.com:someone/calu-fork.git")
    done = choose_with_install_sh(str(script))
    assert done.returncode == 0, done.stderr
    assert done.stdout.split() == [FORK, "feature/x"]
    assert "1) https://github.com/someone/calu-fork at feature/x" in done.stderr
    assert "no upstream branch" in done.stderr


def test_install_sh_from_a_checkout_without_origin_takes_the_checkout(tmp_path: Path) -> None:
    """The checkout itself at its HEAD commit, as file://."""
    script = checkout(tmp_path, None)
    done = choose_with_install_sh(str(script))
    assert done.returncode == 0, done.stderr
    source, ref = done.stdout.split()
    assert source == f"file://{script.parent}" and len(ref) == 40
    assert "1)" not in done.stderr


def test_install_sh_asks_nothing_with_a_source_and_warns_when_piped(tmp_path: Path) -> None:
    """--source given: the checkout is not looked at. Read from a pipe: the default, said."""
    script = checkout(tmp_path, FORK)
    given = choose_with_install_sh(str(script), "--source", "https://github.com/a/b")
    assert given.stdout.split() == ["https://github.com/a/b", "main"]
    assert "This script runs from" not in given.stderr
    piped = choose_with_install_sh("")
    assert piped.stdout.split() == [upgrade.DEFAULT_SOURCE, "main"]
    assert "cannot tell where it came from" in piped.stderr


@pytest.mark.skipif(os.geteuid() == 0, reason="the record step as a user")
def test_install_sh_records_the_source_and_ref_it_installed(tmp_path: Path) -> None:
    """The default, and a fork at a branch; a source with white space is refused."""
    done = record_with_install_sh(tmp_path, "--source", FORK, "--ref", "feature/x")
    assert done.returncode == 0, done.stderr
    record = tmp_path / "tools" / "calu" / upgrade.RECORD_NAME
    assert record.read_text() == f"source={FORK}\nref=feature/x\n"
    assert not record.stat().st_mode & 0o022, "nobody but the owner may change it"
    found = upgrade.read_record(record, os.geteuid())
    assert found == upgrade.InstallSource(FORK, "feature/x", "recorded by install.sh")
    refused = record_with_install_sh(tmp_path / "b", "--source", "https://x y")
    assert refused.returncode != 0 and "--source takes a git repository URL" in refused.stderr


def test_the_source_comes_from_the_record_then_direct_url_then_the_default(
    tmp_path: Path,
) -> None:
    """An installation made before the record existed takes uv's direct_url.json."""
    old = {
        "url": FORK,
        "vcs_info": {"vcs": "git", "commit_id": "a" * 40, "requested_revision": "dev"},
    }
    assert upgrade.installed_source(tmp_path, None, old) == upgrade.InstallSource(
        FORK, "dev", "from direct_url.json"
    )
    assert upgrade.installed_source(tmp_path, None, {"url": "file:///src/calu"}) == (
        upgrade.InstallSource(upgrade.DEFAULT_SOURCE, upgrade.DEFAULT_REF, "the default")
    )
    (tmp_path / upgrade.RECORD_NAME).write_text("source=https://github.com/a/b\nref=v1\n")
    assert upgrade.installed_source(tmp_path, None, old).source == "https://github.com/a/b"


def test_a_record_others_may_write_or_without_a_ref_is_refused(tmp_path: Path) -> None:
    """Root runs what the record names, so only the installation's owner may write it."""
    record = tmp_path / upgrade.RECORD_NAME
    record.write_text(f"source={FORK}\nref=main\n")
    record.chmod(0o666)
    with pytest.raises(upgrade.UpgradeError, match="alone to write"):
        upgrade.read_record(record, os.geteuid())
    with pytest.raises(upgrade.UpgradeError, match="alone to write"):
        upgrade.read_record(record, os.geteuid() + 1)
    record.chmod(0o644)
    record.write_text(f"source={FORK}\n")
    with pytest.raises(upgrade.UpgradeError, match="no source or no ref"):
        upgrade.read_record(record, None)
    assert upgrade.read_record(tmp_path / "missing", None) is None


def test_only_the_installations_owner_may_upgrade_it() -> None:
    """Root's needs sudo; a user's must not be upgraded with sudo."""
    upgrade.check_rights(0, 0)
    upgrade.check_rights(1000, 1000)
    with pytest.raises(upgrade.UpgradeError, match="sudo calu upgrade"):
        upgrade.check_rights(0, 1000)
    with pytest.raises(upgrade.UpgradeError, match="without sudo"):
        upgrade.check_rights(1000, 0)


def test_calu_upgrade_downloads_the_recorded_branchs_script_and_runs_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The fork's recorded branch: install.sh comes from that branch and gets the same
    --source and --ref. `sys.prefix` is a folder below `tmp_path` owned by this user;
    the download and the run are fakes that record their arguments."""
    monkeypatch.setattr("sys.prefix", str(tmp_path))
    monkeypatch.setattr(upgrade, "direct_url", lambda: {})
    (tmp_path / upgrade.RECORD_NAME).write_text(f"source={FORK}\nref=feature/x\n")
    (tmp_path / upgrade.RECORD_NAME).chmod(0o644)
    fetched: list[str] = []
    ran: list[list[str]] = []

    def fetch(url: str) -> str:
        """Return a made-up script and record the address."""
        fetched.append(url)
        return "#!/usr/bin/env bash\necho fake\n"

    def run(args: list[str]) -> int:
        """Record the command and check that the script is there while it runs."""
        ran.append(args)
        assert Path(args[1]).read_text().startswith("#!/usr/bin/env bash")
        return 0

    args = cli.build_parser().parse_args(["upgrade"])
    cli.cmd_upgrade(args, None, fetch, run)  # type: ignore[arg-type]
    assert fetched == ["https://raw.githubusercontent.com/someone/calu-fork/feature/x/install.sh"]
    assert ran[0][0] == "bash" and ran[0][2:] == ["--source", FORK, "--ref", "feature/x"]
    assert not Path(ran[0][1]).exists(), "the downloaded script is removed afterwards"
    assert "recorded by install.sh" in capsys.readouterr().out
    other = cli.build_parser().parse_args(["upgrade", "--ref", "main", "--dry-run"])
    cli.cmd_upgrade(other, None, fetch, run)  # type: ignore[arg-type]
    assert len(fetched) == 1 and len(ran) == 1, "a dry run downloads and runs nothing"
    assert "at main (given on the command line)" in capsys.readouterr().out


def test_calu_upgrade_refuses_a_checkout_and_a_failed_script(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An editable install is updated with git; a script's failure is reported."""
    monkeypatch.setattr("sys.prefix", str(tmp_path))
    monkeypatch.setattr(upgrade, "direct_url", lambda: {"dir_info": {"editable": True}})
    args = cli.build_parser().parse_args(["upgrade"])
    with pytest.raises(cli.CliError, match="runs from a checkout"):
        cli.cmd_upgrade(args, None, lambda url: "", lambda a: 0)  # type: ignore[arg-type]
    monkeypatch.setattr(upgrade, "direct_url", lambda: {})
    with pytest.raises(cli.CliError, match="exit code 3"):
        cli.cmd_upgrade(args, None, lambda url: "#!/usr/bin/env bash\n", lambda a: 3)  # type: ignore[arg-type]
