"""`calu upgrade`: run `install.sh` again from the repository and branch calu came from.

`install.sh` writes `RECORD_NAME` into calu's tool environment (`sys.prefix`) after each
install: `source=URL` and `ref=REF`, one per line. `calu upgrade` reads it and runs the
`install.sh` of that branch with the same `--source` and `--ref`:

    install.sh --source S --ref R  ──►  <prefix>/calu-install-source  (source=S, ref=R)
    calu upgrade                   ──►  reads it, downloads install.sh of S at R, runs it

Where the source comes from, first found wins (`installed_source`):

    1. the record of `install.sh`
    2. `direct_url.json` of the installed distribution (installations made before the record
       existed: uv writes the repository and the requested branch there)
    3. `DEFAULT_SOURCE` at `DEFAULT_REF`

`--source` and `--ref` of `calu upgrade` override what was found, and `install.sh` then records
them. The installation's owner decides who may upgrade it (`check_rights`): root's needs root
(`sudo calu upgrade`), a user's needs that user. A calu that runs from a checkout (an editable
install) is not upgraded.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from importlib import metadata
from pathlib import Path

RECORD_NAME = "calu-install-source"
"""The file `install.sh` writes into calu's tool environment (`RECORD_NAME` there too)."""

DEFAULT_SOURCE = "https://github.com/kadeng/calu"
"""The repository when nothing is recorded; `install.sh`'s `CALU_SOURCE_DEFAULT`."""

DEFAULT_REF = "main"
"""The branch when nothing is recorded; `install.sh`'s default `--ref`."""


class UpgradeError(Exception):
    """`calu upgrade` cannot run, and nothing was changed."""


@dataclass(frozen=True)
class InstallSource:
    """Where calu is installed from."""

    source: str
    """The git repository."""
    ref: str
    """The branch, tag or commit."""
    origin: str
    """Where this was found: "recorded by install.sh", "from direct_url.json" or "the
    default"."""


def read_record(path: Path, owner: int | None) -> InstallSource | None:
    """Read the record `install.sh` wrote.

    Args:
        path: The record file.
        owner: The uid that must own it, and then no group or other may write it (the
            installation's owner, for a root installation 0); None checks neither.

    Returns:
        The source and ref; None if the file is missing.

    Raises:
        UpgradeError: If the file cannot be read, has the wrong owner or mode, or lacks a
            `source` or `ref` line.
    """
    try:
        info = path.stat()
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise UpgradeError(f"cannot read {path}: {exc}") from exc
    if owner is not None and (info.st_uid != owner or info.st_mode & (stat.S_IWGRP | stat.S_IWOTH)):
        raise UpgradeError(
            f"{path} is not uid {owner}'s alone to write; calu upgrade does not trust it. "
            "Run install.sh by hand (its --source and --ref) to write it again"
        )
    values: dict[str, str] = {}
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        if sep:
            values[key.strip()] = value.strip()
    if not values.get("source") or not values.get("ref"):
        raise UpgradeError(f"{path} names no source or no ref")
    return InstallSource(values["source"], values["ref"], "recorded by install.sh")


def direct_url() -> dict[str, object]:
    """Read `direct_url.json` (PEP 610) of the installed distribution `calu`.

    Returns:
        Its content; {} when there is none or it cannot be read.
    """
    try:
        text = metadata.distribution("calu").read_text("direct_url.json")
        found = json.loads(text) if text else {}
    except metadata.PackageNotFoundError, ValueError:
        return {}
    return found if isinstance(found, dict) else {}


def is_editable(recorded: dict[str, object]) -> bool:
    """Tell whether calu runs from a checkout (`pip install -e`, `uv sync`).

    Args:
        recorded: `direct_url()`.

    Returns:
        True if `direct_url.json` says the install is editable.
    """
    info = recorded.get("dir_info")
    return isinstance(info, dict) and bool(info.get("editable"))


def installed_source(prefix: Path, owner: int | None, recorded: dict[str, object]) -> InstallSource:
    """Find out where calu was installed from (the order of the module docstring).

    Side effect: reads the record below `prefix`.

    Args:
        prefix: calu's tool environment (`sys.prefix`).
        owner: The uid the record must belong to (`read_record`).
        recorded: `direct_url()`.

    Returns:
        The source, the ref and where they were found.

    Raises:
        UpgradeError: As `read_record`.
    """
    found = read_record(prefix / RECORD_NAME, owner)
    if found is not None:
        return found
    url = recorded.get("url")
    vcs = recorded.get("vcs_info")
    if isinstance(url, str) and url.startswith(("https://", "http://", "ssh://")):
        ref = vcs.get("requested_revision") if isinstance(vcs, dict) else None
        return InstallSource(
            url, ref if isinstance(ref, str) and ref else DEFAULT_REF, "from direct_url.json"
        )
    return InstallSource(DEFAULT_SOURCE, DEFAULT_REF, "the default")


def check_rights(installation_owner: int, euid: int) -> None:
    """Refuse an upgrade that would change the wrong installation.

    Args:
        installation_owner: The uid that owns calu's tool environment.
        euid: The uid of this process.

    Raises:
        UpgradeError: Root's installation without root (it needs `sudo calu upgrade`), or
            a user's installation as root or as another user (`install.sh` would then
            install a second calu).
    """
    if installation_owner == euid:
        return
    if installation_owner == 0:
        raise UpgradeError("calu is installed as root here: run `sudo calu upgrade`")
    raise UpgradeError(
        f"calu is installed for uid {installation_owner} here: run `calu upgrade` as that "
        "user, without sudo"
    )


def run_installer(
    script: str,
    chosen: InstallSource,
    run: Callable[[list[str]], int],
) -> int:
    """Run a downloaded `install.sh` with the chosen source and ref.

    Side effects: writes the script into a new temporary directory (mode 700), runs
    `bash <script> --source S --ref R` through `run`, and removes the directory. The
    script installs calu again and records the source; it may offer `calu setup`.

    Args:
        script: The text of `install.sh`.
        chosen: Its source and ref.
        run: Runs a command with this process's terminal and returns its exit code.

    Returns:
        The script's exit code.
    """
    with tempfile.TemporaryDirectory(prefix="calu-upgrade-") as folder:
        path = Path(folder) / "install.sh"
        path.write_text(script, encoding="utf-8")
        return run(["bash", str(path), "--source", chosen.source, "--ref", chosen.ref])


def run_command(args: list[str]) -> int:
    """Run a command with this process's terminal (the default runner of `run_installer`).

    Args:
        args: The command line.

    Returns:
        Its exit code.
    """
    return subprocess.run(args, check=False, env=dict(os.environ)).returncode
