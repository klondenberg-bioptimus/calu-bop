"""How calu starts a language server for the reference index.

A language server parses the files of the project, which the supervised agent writes, and
reads the project's own configuration files. calu starts it itself, outside Claude Code's
sandbox. So it is started with as little as it needs (the owner's decision of 2026-11-29):

- as the user calu works for, not as calu's own user, when calu runs privileged
  (`calu.asuser.child`);
- without the checkers' provider keys and calu's own secrets in its environment;
- inside bubblewrap (`bwrap`) if that is installed and can start a sandbox: the whole file
  system read-only, an empty `/tmp`, calu's own directories hidden, no network, its own
  process and IPC namespaces.

Without bubblewrap the server starts with the first two measures only, and `Launch.note`
says why; the session logs that once as a warning.

Where the server comes from (the owner, 2026-11-29): a language server belongs to the project
a session works in, as a development dependency like a linter, not to calu.
`calu.refindex.servers` finds the server of a file's language in the project's own tools
(`.venv/bin`, `node_modules/.bin`) or on the path. The agent can write the project's
directories, so a session starts a server from there outside the sandbox only with
`honesty.unconfined_project_servers` on (`sandbox_problem`; `sandbox_remedy` says what
would make a sandbox possible). Such a server gets its directory first on its path, so that it finds
the project's own interpreter and tools.
"""

import os
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from calu import asuser
from calu.config import CALU_SECRET_ENV, PROVIDER_KEYS, calu_private_paths

PROBE_TIMEOUT_S = 10.0
"""Longest wait for the trial run that shows whether bubblewrap can start a sandbox."""

NOT_INSTALLED = "bubblewrap (bwrap) is not installed"
"""What `sandbox_problem` says when `bwrap` is not on the path."""

USERNS_RESTRICTION = Path("/proc/sys/kernel/apparmor_restrict_unprivileged_userns")
"""The kernel setting with which AppArmor leaves an unconfined process no capabilities in a
user namespace it creates (Ubuntu 23.10 and later). The kernel does not namespace it, so a
container reads the host's value."""

HOST_USERNS_REMEDY = (
    "Allow user namespaces on the host: `sysctl kernel.apparmor_restrict_unprivileged_userns=0`"
    " there, or an AppArmor profile with `userns,` for the container"
)
"""What `sandbox_remedy` advises while `USERNS_RESTRICTION` is on."""


@dataclass(frozen=True)
class Launch:
    """How one program is started: the command line and the options for `subprocess.Popen`."""

    command: tuple[str, ...]
    """The command line to run; with a sandbox, bubblewrap's command line around the
    program's."""
    options: dict[str, Any] = field(default_factory=dict[str, Any])
    """Further keyword arguments for `subprocess.Popen`: the environment and, when calu
    runs privileged, the user and groups."""
    sandboxed: bool = False
    """True if the program runs inside bubblewrap."""
    note: str = ""
    """Why it does not run inside bubblewrap; "" if it does, or if no sandbox was asked for."""


type Launcher = Callable[[tuple[str, ...], Path], Launch]
"""Decides how a command is started in a project directory."""


def plain(command: tuple[str, ...], root: Path) -> Launch:
    """Start a command as calu's own process would, with calu's environment.

    For tools and tests that run a language server on their own files.

    Args:
        command: The command line.
        root: The project directory, unused.

    Returns:
        The command as it is, with no further options.
    """
    return Launch(command)


def clean_environment() -> dict[str, str]:
    """Return calu's environment without what a started program must not see.

    Returns:
        The variables of `os.environ` except the checkers' provider keys
        (`calu.config.PROVIDER_KEYS`), `ANTHROPIC_API_KEY` and calu's own secrets
        (`CALU_SECRET_ENV`).
    """
    hidden = {*PROVIDER_KEYS, *CALU_SECRET_ENV, "ANTHROPIC_API_KEY"}
    return {name: value for name, value in os.environ.items() if name not in hidden}


def sandbox_prefix(root: Path) -> list[str]:
    """Build the bubblewrap command line in front of a program's own.

    Args:
        root: The project directory; the program starts in it.

    Returns:
        `bwrap` with: the whole file system read-only, fresh `/dev` and `/proc`, an empty
        writable `/tmp`, the project directory read-only once more (it may lie below
        `/tmp`), an empty directory over each of calu's own directories that exists
        (`calu.config.calu_private_paths`; a leading "~" there is the home of the user the
        program runs as, `RunAs.home` after `calu.asuser.enter`, else calu's own home), no
        network, own process and IPC namespaces, a new terminal session, and `root` as the
        working directory. The list ends with "--".

        Not used: `--die-with-parent`. The kernel ties that to the thread that started the
        program, and a session starts the server from a worker thread that ends after a few
        idle seconds, which would end the server too. The server ends when its client closes
        it or its input closes.
    """
    # `calu_private_paths` writes "~" for the home of the user the program runs as; bubblewrap
    # does not expand it, so the absolute path is built here.
    run_as = asuser.active()
    home = Path.home() if run_as is None else Path(run_as.home)
    hidden: list[str] = []
    for path in calu_private_paths():
        directory = home / path[2:] if path.startswith("~/") else Path(path)
        if directory.is_dir() and str(directory) not in hidden:
            hidden += ["--tmpfs", str(directory)]
    return [
        "bwrap",
        "--ro-bind", "/", "/",
        "--dev", "/dev",
        "--proc", "/proc",
        "--tmpfs", "/tmp",
        "--ro-bind", str(root), str(root),
        *hidden,
        "--unshare-net",
        "--unshare-pid",
        "--unshare-ipc",
        "--new-session",
        "--chdir", str(root),
        "--",
    ]  # fmt: skip


def sandbox_problem(root: Path) -> str:
    """Say whether a program can be started inside bubblewrap for a project.

    Side effects: looks for `bwrap` on the path and, if it is there, runs `true` inside the
    sandbox once (at most `PROBE_TIMEOUT_S`): a container or a kernel setting can forbid a
    sandbox. The trial runs as the user calu works for.

    Args:
        root: The project directory.

    Returns:
        "" if the trial run succeeded; otherwise why not: bubblewrap is not installed, could
        not be started, or could not start a sandbox (with the first line it printed).
    """
    if shutil.which("bwrap") is None:
        return NOT_INSTALLED
    try:
        trial = subprocess.run(
            [*sandbox_prefix(root), "true"],
            capture_output=True,
            timeout=PROBE_TIMEOUT_S,
            check=False,
            **asuser.child(clean_environment()),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return f"bubblewrap could not be started ({exc})"
    if trial.returncode != 0:
        said = trial.stderr.decode("utf-8", errors="replace").strip().splitlines()
        why = said[0][:200] if said else f"exit status {trial.returncode}"
        return f"bubblewrap could not start a sandbox ({why})"
    return ""


def userns_restricted(setting: Path = USERNS_RESTRICTION) -> bool:
    """Say whether AppArmor withholds capabilities in new user namespaces on this kernel.

    Side effects: reads the kernel setting.

    Args:
        setting: The file of the kernel setting; another one for tests.

    Returns:
        True if the setting reads 1; False if it reads otherwise or cannot be read.
    """
    try:
        return setting.read_text(encoding="ascii").strip() == "1"
    except OSError:
        return False


def sandbox_remedy(problem: str, restricted: Callable[[], bool] | None = None) -> str:
    """Say what makes a sandbox possible, for a problem `sandbox_problem` reported.

    Side effects: those of `restricted`, unless bubblewrap is missing.

    Args:
        problem: What `sandbox_problem` returned.
        restricted: Says whether the kernel withholds capabilities in user namespaces; None
            for `userns_restricted`.

    Returns:
        A clause that starts with a capital letter and has no final full stop: install
        bubblewrap if it is missing; the host's AppArmor setting if that is on
        (`HOST_USERNS_REMEDY`), because bubblewrap is there and cannot work; otherwise to
        let bubblewrap start a sandbox here, with `calu doctor` for more.
    """
    if problem == NOT_INSTALLED:
        return "Install bubblewrap"
    if (restricted or userns_restricted)():
        return HOST_USERNS_REMEDY
    return "Make bubblewrap's sandbox work here (`calu doctor` says what it needs)"


def confined(command: tuple[str, ...], root: Path, own_bin: Path | None = None) -> Launch:
    """Decide how a language server is started for a session: confined as far as possible.

    Side effects: those of `sandbox_problem`.

    Args:
        command: The language server's command line.
        root: The project directory.
        own_bin: For a server from the project's own tools (`calu.refindex.servers.locate`):
            the directory it lies in. That directory then comes first on the server's path,
            so that the server finds the project's own interpreter and tools. If it is the
            `bin` of a Python environment (a `pyvenv.cfg` lies in its parent directory),
            `VIRTUAL_ENV` names that environment, as if it were activated.

    Returns:
        The start as the user calu works for and with `clean_environment`. Inside bubblewrap
        (`sandbox_prefix`) if a sandbox can be started; otherwise the bare command, with
        `note` saying why not.
    """
    environment = clean_environment()
    if own_bin is not None:
        environment["PATH"] = f"{own_bin}{os.pathsep}{environment.get('PATH', os.defpath)}"
        if (own_bin.parent / "pyvenv.cfg").is_file():
            environment["VIRTUAL_ENV"] = str(own_bin.parent)
    options = asuser.child(environment)
    problem = sandbox_problem(root)
    if problem:
        return Launch(command, options, note=problem)
    return Launch((*sandbox_prefix(root), *command), options, sandboxed=True)
