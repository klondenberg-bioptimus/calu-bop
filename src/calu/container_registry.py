"""The containers calu installed itself in, and the revision it installed there (requirement 111).

`calu container join` records each container after its steps ran: Docker's id, the
repository and ref the join installed from, and the line `calu --version` printed in the
container afterwards. `calu upgrade` reads the records after it upgraded this machine's calu
and offers to install the same commit in every recorded container that still exists.

    join NAME ──► record(NAME, id, source, ref, "calu 0.1.0 (commit X)")
    upgrade   ──► this machine: install.sh ──► entries() ──► still there, same id?
                                                 ├─ yes, other commit ──► offered
                                                 ├─ yes, same commit  ──► up to date
                                                 ├─ stopped           ──► named, kept
                                                 └─ gone or replaced  ──► forgotten

The file is `$XDG_STATE_HOME/calu/containers.json` (`~/.local/state/calu` without the
variable). calu as root sets the variable to `/var/lib` (`calu.asuser.use_system_directories`),
so the root installation's file is `/var/lib/calu/containers.json`, next to the place file
of the database. It holds no secret, but it names containers that root runs an installer in,
so it is read only when the reading user owns it and nobody else may write it.

No database and no password: `calu upgrade` uses neither.
"""

import json
import os
import stat
import tempfile
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path

FILE_NAME = "containers.json"
VERSION = 1


class RegistryError(Exception):
    """The registry file cannot be read, is not trusted, or cannot be written."""


@dataclass(frozen=True)
class Installed:
    """One container calu installed itself in."""

    name: str
    """The container's name, as `calu container join` was given it."""
    id: str
    """Docker's container id at the join; a container of the same name with another id is
    another container."""
    source: str
    """The git repository calu was installed from."""
    ref: str
    """The branch, tag or commit the join installed."""
    calu: str
    """What `calu --version` printed in the container after the join; "" if it printed
    nothing."""
    recorded_at: str
    """When it was recorded, ISO 8601 in UTC."""


def default_path() -> Path:
    """Return where the registry of this calu is.

    Returns:
        `$XDG_STATE_HOME/calu/containers.json`, else `~/.local/state/calu/containers.json`.
    """
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base) / "calu" / FILE_NAME


def entries(path: Path) -> list[Installed]:
    """Read the recorded containers.

    Args:
        path: The registry file.

    Returns:
        The entries, in the order they were first recorded; empty when the file is missing.

    Raises:
        RegistryError: If the file cannot be read or parsed, is not owned by this process's
            effective uid, or its group or others may write it.
    """
    try:
        info = path.stat()
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise RegistryError(f"cannot read {path}: {exc}") from exc
    if info.st_uid != os.geteuid() or info.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        raise RegistryError(
            f"{path} is not uid {os.geteuid()}'s alone to write, so calu does not trust the "
            "containers it names; remove it, and `calu container join NAME` records them again"
        )
    try:
        data = json.loads(text)
        found = [Installed(**item) for item in data["containers"]]
    except (ValueError, LookupError, TypeError) as exc:
        raise RegistryError(f"{path} is no registry of containers: {exc}") from exc
    return found


def _write(path: Path, found: list[Installed]) -> None:
    """Replace the registry file with these entries.

    Side effects: creates the directory (mode 700) when it is missing; writes a temporary
    file next to the registry, mode 600, and renames it over the registry.

    Args:
        path: The registry file.
        found: The entries.

    Raises:
        RegistryError: If the file cannot be written.
    """
    text = json.dumps(
        {"version": VERSION, "containers": [asdict(item) for item in found]}, indent=2
    )
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        handle, temporary = tempfile.mkstemp(dir=path.parent, prefix=".containers.")
        try:
            with os.fdopen(handle, "w", encoding="utf-8") as stream:
                stream.write(text + "\n")
            os.chmod(temporary, 0o600)
            os.replace(temporary, path)
        except BaseException:
            Path(temporary).unlink(missing_ok=True)
            raise
    except OSError as exc:
        raise RegistryError(f"cannot write {path}: {exc}") from exc


def record(
    path: Path, name: str, ident: str, source: str, ref: str, calu: str, now: datetime | None = None
) -> Installed:
    """Record that calu was installed in a container, replacing an entry of the same name.

    Side effects: rewrites the registry file (`_write`).

    Args:
        path: The registry file.
        name: The container's name.
        ident: Docker's container id.
        source: The repository installed from.
        ref: The branch, tag or commit installed.
        calu: `calu --version` in the container afterwards; "" if unknown.
        now: The time to record; None for now.

    Returns:
        The new entry.

    Raises:
        RegistryError: If the file cannot be read (`entries`) or written.
    """
    when = (now or datetime.now(UTC)).astimezone(UTC).isoformat(timespec="seconds")
    entry = Installed(name, ident, source, ref, calu, when)
    kept = [item for item in entries(path) if item.name != name]
    _write(path, [*kept, entry])
    return entry


def forget(path: Path, names: list[str]) -> None:
    """Remove the entries of these containers; nothing happens for a name not recorded.

    Side effects: rewrites the registry file when an entry is removed.

    Args:
        path: The registry file.
        names: The containers' names.

    Raises:
        RegistryError: If the file cannot be read or written.
    """
    found = entries(path)
    kept = [item for item in found if item.name not in names]
    if len(kept) != len(found):
        _write(path, kept)
