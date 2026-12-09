"""Dev containers that use the host's calu database: `calu container join` and `list`.

See `agent/records/notes/dev-containers-design.md`, sections 3 and 5 (scenario 1: a
persistent container). The host owns the database; a running dev container joins its Docker
network and reaches it as `calu-db:5432`:

    host                                             container NAME
    ────                                             ──────────────
    1  the database runs, on the network `calu`      (the caller, as `calu db up`)
    2  docker network connect calu NAME         ──►  on the network
    3  install.sh of the host's calu commit     ──►  calu, as root (skipped when there)
    3a Claude Code, socat, bubblewrap           ──►  only what the owner agreed to
    4  the `user` login for calu-db:5432        ──►  calu credential set user --entry
       (encrypted with the same user password,       (standard input; never on a command
       never decrypted on the way)                    line, never in a file on the way)
    5  the env file, only for a store without   ──►  /etc/calu/.env, mode 600
       a user password (else: keys in the database)
    6  calu doctor                              ──►  its report
    7  a row of `containers`                         (the caller, with the user login)
       and an entry of the file registry             (the caller, `calu.container_registry`)

`calu upgrade` uses `survey` and `install_step` for the recorded containers: which still
exist with another calu than the host's new one, and the same step 3 for them.

A container on the host's network (`--network host`) cannot be connected to another network.
For it, step 2 is left out, and the login of step 4 is for 127.0.0.1 on the port the host
publishes (`calu.db.local.loopback_login`), the address the host's own calu uses.

`inspect` asks Docker and the container what is there. `plan_join` turns that into the steps
with the exact commands. `carry_out` runs them through a `Runner` the caller passes, so tests
run no command. Everything in the container runs as root (`docker exec -u root`), because
calu runs as root there in both arrangements of section 5.3.
"""

from __future__ import annotations

import json
import re
import shlex
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from importlib import metadata
from typing import Literal

from calu import logins
from calu.container_registry import Installed
from calu.credentials import KdfParams, encrypt_entry, plain_entry, wipe
from calu.db import Db
from calu.db.local import DockerNames, loopback_login, network_login
from calu.db.target import Target

Runner = Callable[[list[str], str | None], subprocess.CompletedProcess[str]]
"""Runs a command with an optional text on its standard input and returns it finished (any
exit code). Raises `ContainerError` if the program is missing."""

ROOT_ENV_FILE = "/etc/calu/.env"
"""calu's env file of root: calu's directory `calu` in `calu.asuser.SYSTEM_CONFIG`. Step 5
puts the copy there."""

CLAUDE_INSTALLER = "https://claude.ai/install.sh"
"""Claude Code's own installer, run in the container in step 3a."""

PACKAGES = {"socat": "socat", "bwrap": "bubblewrap", "curl": "curl", "tmux": "tmux"}
"""The distribution package of each program that calu installs in a container. The names are
the same in apt-get, dnf and apk. Step 3a installs them. tmux is there for `calu container
serve`, which runs the server in it."""

PROGRAM_NAMES = {"claude": "Claude Code", "bwrap": "bubblewrap", "socat": "socat"}
"""How step 3a names the programs of `missing_programs` to a person."""


class ContainerError(Exception):
    """A step of `calu container` cannot be done; the message says why and what to do."""


def run_command(args: list[str], stdin: str | None = None) -> subprocess.CompletedProcess[str]:
    """Run a command and capture its output (the default `Runner`).

    Args:
        args: The command, e.g. starting with "docker".
        stdin: Text for its standard input; None for none.

    Returns:
        The finished process (any exit code).

    Raises:
        ContainerError: If the program is not installed.
    """
    try:
        return subprocess.run(
            args,
            input=stdin,
            capture_output=True,
            text=True,
            check=False,
            stdin=None if stdin is not None else subprocess.DEVNULL,
        )
    except FileNotFoundError as exc:
        raise ContainerError(f"{args[0]} is not installed or not on PATH") from exc


@dataclass(frozen=True)
class HostCalu:
    """The calu installed on this machine, as `install.sh` can install it elsewhere."""

    version: str
    source: str | None
    """The git repository it was installed from, if that is reachable from elsewhere
    (https, http, ssh); None for a local checkout, an editable install or a wheel."""
    commit: str | None
    """The commit it was installed from; None if unknown."""

    def line(self) -> str:
        """Return what `calu --version` prints for this installation.

        Returns:
            "calu 0.1.0 (commit <sha>)", or "calu 0.1.0" when the commit is unknown.
        """
        return f"calu {self.version}" + (f" (commit {self.commit})" if self.commit else "")


def host_calu() -> HostCalu:
    """Read where the running calu was installed from.

    `uv tool install git+URL@REF` (what `install.sh` runs) records the repository and the
    commit in the distribution's `direct_url.json` (PEP 610).

    Returns:
        The version, the source when it is a remote repository, and the commit when known.
    """
    from calu import __version__

    try:
        text = metadata.distribution("calu").read_text("direct_url.json")
    except metadata.PackageNotFoundError:
        text = None
    try:
        recorded = json.loads(text) if text else {}
    except ValueError:
        recorded = {}
    if not isinstance(recorded, dict):
        recorded = {}
    vcs = recorded.get("vcs_info")
    commit = vcs.get("commit_id") if isinstance(vcs, dict) else None
    url = recorded.get("url")
    remote = isinstance(url, str) and url.startswith(("https://", "http://", "ssh://"))
    return HostCalu(
        version=__version__,
        source=url if remote and isinstance(url, str) else None,
        commit=commit if isinstance(commit, str) and commit else None,
    )


def version_line() -> str:
    """Return the line `calu --version` prints.

    Returns:
        `HostCalu.line` of this installation.
    """
    return host_calu().line()


@dataclass(frozen=True)
class Container:
    """What `inspect` found about a container."""

    name: str
    id: str
    running: bool
    networks: frozenset[str] = frozenset()
    host_network: bool = False
    """Whether it runs on the host's network (`--network host`): it shares the host's
    127.0.0.1 and cannot be connected to another network."""
    calu: str = ""
    """What `calu --version` printed in it as root; "" for no calu."""
    programs: frozenset[str] = frozenset()
    """Which of claude, socat, bwrap, curl, bash and tmux root finds there."""
    package_manager: str | None = None
    """apt-get, dnf or apk; None for none of them."""
    userns: str = "unknown"
    """Whether an unprivileged user can create a user namespace there and map its uid in
    it: "yes", "no" or "unknown"."""
    host_restricts_userns: bool = False
    """Whether the host's kernel has `kernel.apparmor_restrict_unprivileged_userns` on, which
    leaves an unconfined process no capabilities in a user namespace it creates."""
    users: tuple[str, ...] = ()
    """The login names with a uid from 1000 to 59999: the unprivileged users."""


PROBE_SCRIPT = r"""
v=$(calu --version 2>/dev/null) && echo "calu=$v"
for t in claude socat bwrap curl bash tmux; do
  command -v "$t" >/dev/null 2>&1 && echo "has=$t"
done
[ -x "$HOME/.local/bin/claude" ] && echo has=claude
for p in apt-get dnf apk; do command -v "$p" >/dev/null 2>&1 && { echo "pkg=$p"; break; }; done
nobody=
command -v setpriv >/dev/null 2>&1 && nobody="setpriv --reuid=65534 --regid=65534 --clear-groups"
if command -v unshare >/dev/null 2>&1; then
  if (cd / && $nobody unshare --user --map-root-user true) 2>/dev/null
  then echo userns=yes; else echo userns=no; fi
elif command -v bwrap >/dev/null 2>&1; then
  if (cd / && $nobody bwrap --ro-bind / / true) 2>/dev/null
  then echo userns=yes; else echo userns=no; fi
fi
r=$(cat /proc/sys/kernel/apparmor_restrict_unprivileged_userns 2>/dev/null) && echo "restrict=$r"
awk -F: '$3 >= 1000 && $3 < 60000 {print "user=" $1}' /etc/passwd 2>/dev/null
true
"""
"""Run as root in the container by `inspect`: prints one `key=value` line per finding and
changes nothing. It shows whether user namespaces can be used, which Claude Code's sandbox
needs: `unshare --user --map-root-user true` (or, without unshare, the smallest bubblewrap
sandbox) as the user nobody, through `setpriv` where that exists, else as root. Mapping a
uid matters: under the host's AppArmor restriction (`restrict=1`, read from the kernel
setting the container shares with the host) a user namespace can be created, but its uid
map cannot be written."""


def inspect(name: str, run: Runner) -> Container:
    """Find out what a container is and what it has, without changing anything.

    Side effects: runs `docker inspect NAME` and, for a running container, `PROBE_SCRIPT`
    in it as root (`docker exec`).

    Args:
        name: The container's name or id.
        run: Runs the commands.

    Returns:
        What was found; for a container that does not run, only its id, its networks and
        whether it runs on the host's network.

    Raises:
        ContainerError: If Docker does not know the container, its answer cannot be read,
            or docker is missing.
    """
    shown = run(["docker", "inspect", "--type", "container", name], None)
    if shown.returncode != 0:
        said = (shown.stderr or shown.stdout).strip()
        raise ContainerError(f"Docker has no container {name!r}: {said}")
    try:
        found = json.loads(shown.stdout)[0]
        ident = str(found["Id"])
        running = bool(found["State"]["Running"])
        networks = frozenset((found.get("NetworkSettings") or {}).get("Networks") or {})
        host_network = (found.get("HostConfig") or {}).get("NetworkMode") == "host"
    except (ValueError, LookupError, TypeError, AttributeError) as exc:
        raise ContainerError(f"cannot read what Docker says about {name!r}: {exc}") from exc
    if not running:
        return Container(
            name=name, id=ident, running=False, networks=networks, host_network=host_network
        )
    probed = run(["docker", "exec", "-u", "root", name, "sh", "-c", PROBE_SCRIPT], None)
    if probed.returncode != 0:
        said = (probed.stderr or probed.stdout).strip()
        raise ContainerError(f"cannot look into {name!r} with docker exec: {said}")
    values: dict[str, list[str]] = {}
    for line in probed.stdout.splitlines():
        key, sep, value = line.partition("=")
        if sep:
            values.setdefault(key.strip(), []).append(value.strip())
    userns = (values.get("userns") or ["unknown"])[0]
    return Container(
        name=name,
        id=ident,
        running=True,
        networks=networks,
        host_network=host_network,
        calu=(values.get("calu") or [""])[0],
        programs=frozenset(values.get("has", [])),
        package_manager=(values.get("pkg") or [None])[0],
        userns=userns if userns in ("yes", "no") else "unknown",
        host_restricts_userns=(values.get("restrict") or [""])[0] == "1",
        users=tuple(values.get("user", [])),
    )


@dataclass(frozen=True)
class CaluInstall:
    """What step 3 installs in the container, or why it installs nothing."""

    source: str | None = None
    ref: str | None = None
    note: str = ""
    """Why nothing is installed; "" when something is."""

    @property
    def needed(self) -> bool:
        """Whether step 3 runs the installer.

        Returns:
            True when a source and a ref are set.
        """
        return self.source is not None and self.ref is not None


def calu_install(
    container: Container, host: HostCalu, source: str | None = None, ref: str | None = None
) -> CaluInstall:
    """Decide step 3: install calu in the host's version, or leave the container's.

        container has the host's version line (same commit)      ──► nothing
        the host's commit is unknown, no REF, container has calu ──► nothing, with a note
        otherwise                                                ──► source and ref

    Args:
        container: What `inspect` found.
        host: This machine's calu (`host_calu`).
        source: `--calu-source`: the repository to install from instead of the host's.
        ref: `--calu-ref`: the branch, tag or commit to install instead of the host's commit.

    Returns:
        The decision.

    Raises:
        ContainerError: If calu has to be installed and no ref or no reachable source is
            known; the message names the option that supplies it (`--calu-ref`, or
            `--calu-source` for a source the container cannot reach).
    """
    if ref is None and host.commit is not None and container.calu == host.line():
        return CaluInstall(note=f"{container.name} has the host's calu ({container.calu})")
    if ref is None and host.commit is None and container.calu:
        return CaluInstall(
            note=f"the host's calu records no commit (an editable or local install), so "
            f"{container.name} keeps its {container.calu}; --calu-ref installs a given one"
        )
    chosen_ref = ref or host.commit
    chosen_source = source or host.source
    if chosen_ref is None:
        raise ContainerError(
            "the host's calu records no commit to install in the container (an editable or "
            "local install); name one with --calu-ref (and --calu-source for another "
            "repository than the host's)"
        )
    if chosen_source is None:
        raise ContainerError(
            "the host's calu was installed from a local checkout, which the container cannot "
            "reach; name a repository with --calu-source"
        )
    return CaluInstall(source=chosen_source, ref=chosen_ref)


def installer_url(source: str, ref: str) -> str:
    """Return where `install.sh` of a commit can be downloaded.

    Args:
        source: A GitHub repository, e.g. "https://github.com/kadeng/calu".
        ref: A branch, tag or commit.

    Returns:
        Its raw file on raw.githubusercontent.com.

    Raises:
        ContainerError: If the source is no GitHub repository, or the ref has characters
            that `install.sh` refuses.
    """
    found = re.fullmatch(r"https://github\.com/([\w.-]+)/([\w.-]+?)(?:\.git)?/?", source)
    if found is None:
        raise ContainerError(
            f"calu takes install.sh from GitHub, and {source} is no GitHub repository; install "
            "calu in the container yourself (`bash install.sh --source ... --ref ...` as root) "
            "and run `calu container join` again"
        )
    if not re.fullmatch(r"[A-Za-z0-9._/][A-Za-z0-9._/-]*", ref):
        raise ContainerError(f"{ref!r} is no branch, tag or commit")
    return f"https://raw.githubusercontent.com/{found[1]}/{found[2]}/{ref}/install.sh"


def fetch_installer(url: str) -> str:
    """Download `install.sh` (the default fetcher of `calu container join`).

    Side effect: one HTTPS request.

    Args:
        url: `installer_url`.

    Returns:
        The script's text.

    Raises:
        ContainerError: If the download fails or the text is no bash script.
    """
    import httpx

    try:
        answer = httpx.get(url, timeout=30, follow_redirects=True)
        answer.raise_for_status()
    except httpx.HTTPError as exc:
        raise ContainerError(f"install.sh could not be downloaded from {url}: {exc}") from exc
    if not answer.text.startswith("#!/usr/bin/env bash"):
        raise ContainerError(f"{url} is no bash script")
    return answer.text


def missing_programs(container: Container, bundled: bool = False) -> list[str]:
    """Name what step 3a offers to install.

    bubblewrap and socat are only for Claude Code's sandbox, so they are not offered for a
    container without user namespaces, where the sandbox cannot start anyway.

    With `bundled` true, Claude Code is never named. calu brings a copy of its own, the
    Agent SDK's. Its sessions use that copy, also when a `claude` is on the path.

    Args:
        container: What `inspect` found.
        bundled: True when the container has calu or step 3 installs it. Claude Code is
            then never named.

    Returns:
        Among "claude", "bwrap" and "socat", those that are missing, in that order.
    """
    wanted = ([] if bundled else ["claude"]) + (
        ["bwrap", "socat"] if container.userns != "no" else []
    )
    return [name for name in wanted if name not in container.programs]


def _exec(name: str, *command: str, stdin: bool = False) -> list[str]:
    """Build `docker exec` of a command as root in a container.

    Args:
        name: The container.
        *command: The command in the container.
        stdin: Whether the command reads standard input (`-i`).

    Returns:
        The argument list.
    """
    return ["docker", "exec", *(["-i"] if stdin else []), "-u", "root", name, *command]


def install_commands(container: Container, missing: Sequence[str]) -> tuple[list[list[str]], str]:
    """Build the commands of step 3a.

    Packages come from the container's package manager; Claude Code from its own installer,
    which needs curl (installed with the packages when it is missing).

    Args:
        container: What `inspect` found.
        missing: `missing_programs`.

    Returns:
        (the commands, in order; a note naming what cannot be installed for lack of a
        package manager, or "").
    """
    packages = [PACKAGES[name] for name in missing if name in PACKAGES]
    if "claude" in missing and "curl" not in container.programs:
        packages.append("curl")
    commands: list[list[str]] = []
    note = ""
    if packages:
        listed = " ".join(packages)
        manager = container.package_manager
        if manager == "apt-get":
            script = (
                "apt-get update -qq && DEBIAN_FRONTEND=noninteractive "
                f"apt-get install -y -qq {listed}"
            )
            commands.append(_exec(container.name, "sh", "-c", script))
        elif manager == "dnf":
            commands.append(_exec(container.name, "dnf", "install", "-y", "-q", *packages))
        elif manager == "apk":
            commands.append(_exec(container.name, "apk", "add", "--no-cache", *packages))
        else:
            note = f"{container.name} has no apt-get, dnf or apk: install {listed} in it yourself"
            if "claude" in missing and "curl" in packages:
                return commands, note
    if "claude" in missing:
        commands.append(
            _exec(container.name, "bash", "-c", f"curl -fsSL {CLAUDE_INSTALLER} | bash")
        )
    return commands, note


@dataclass(frozen=True)
class Step:
    """One command of `calu container join`."""

    number: str
    """The step of section 5.2, e.g. "2" or "3a"."""
    why: str
    args: tuple[str, ...]
    stdin: str | None = None
    """Text for the command's standard input; never printed (it may hold the login)."""
    fatal: bool = True
    """Whether a failure stops the join; the report of `calu doctor` does not."""
    hint: str = ""
    """What to do when the command fails."""

    def shown(self) -> str:
        """Render the command for a person, without the standard input's text.

        Returns:
            The quoted command line, with "< (standard input)" when it reads one.
        """
        text = shlex.join(self.args)
        return f"{text} < (standard input)" if self.stdin is not None else text


@dataclass(frozen=True)
class Plan:
    """What `calu container join` runs, and what it says besides."""

    steps: tuple[Step, ...]
    notes: tuple[str, ...] = ()
    """The lines to print cover skipped steps, commands to run by hand, the arrangements and
    the sandbox (sections 5.3 and 5.4)."""


@dataclass(frozen=True)
class JoinInput:
    """What `plan_join` needs besides the container."""

    names: DockerNames
    install: CaluInstall
    installer: str | None
    """The text of `install.sh` when `install.needed`; else None."""
    install_missing: bool
    """Whether step 3a installs what is missing (`--yes`, or the owner's yes)."""
    login_entry: dict[str, object]
    """The `user` entry for the container (`login_entry`)."""
    password: bool
    """Whether the host's store has a user password (then the keys are in the database)."""
    env_file: str | None = None
    """The host's env file, to copy when there is no user password; None for no copy."""
    notes: tuple[str, ...] = field(default=())
    """Notes of the caller, printed first."""


def login_entry(
    login: Target, password: str | None, kdf: KdfParams, host_network: bool = False
) -> dict[str, object]:
    """Build the container's `user` entry from the host's user login.

    The login is the same role with the same password at the address the container reaches
    the database at: its alias in calu's network (`calu.db.local.network_login`), or for a
    container on the host's network 127.0.0.1 on the published port
    (`calu.db.local.loopback_login`). It is encrypted with the host's user password, so the
    container's calu asks for the same password.

    Args:
        login: The host's `user` login.
        password: The host's user password; None for a store without one (the entry is then
            stored unprotected, as on the host).
        kdf: The Argon2id cost parameters.
        host_network: Whether the container runs on the host's network
            (`Container.host_network`).

    Returns:
        The store entry (`calu.credentials`), as JSON values.

    Raises:
        TargetError: If the login does not use a password, or, with `host_network`, is not
            a login of the local Docker database.
    """
    target = loopback_login(login) if host_network else network_login(login)
    secret = bytearray(target.dump())
    try:
        if password is None:
            return plain_entry(secret)
        return encrypt_entry(logins.USER, secret, password, kdf)
    finally:
        wipe(secret)


def arrangement_notes(container: Container) -> list[str]:
    """Say which arrangements of section 5.3 a container allows.

    Args:
        container: What `inspect` found.

    Returns:
        One line for everything as root, and one for root and an unprivileged user, with
        what that needs for files VSCode and Claude both write.
    """
    notes = [
        "everything as root: `calu serve --user root` in the container; Claude Code's "
        "sandbox and permission system and calu's rules and checkers keep an agent from "
        "calu's login and keys"
    ]
    if container.users:
        user = container.users[0]
        notes.append(
            f"root and an unprivileged user ({', '.join(container.users)}): `calu serve "
            f"--user {user}` as root; the operating system keeps {user} from calu's files. "
            f"For files that VSCode (as root) and Claude (as {user}) both write: attach VSCode "
            f"as {user} too, or give {user} the checkout through a shared group and a default "
            "ACL"
        )
    else:
        notes.append(
            "root and an unprivileged user: the container has no such user; create one (with "
            "a checkout it may write) for the higher level of protection"
        )
    return notes


def sandbox_notes(container: Container, installing: Sequence[str]) -> list[str]:
    """Say what the container means for Claude Code's sandbox (section 5.4).

    `join` never changes the sandbox setting; it says what the container allows.

    Args:
        container: What `inspect` found.
        installing: The programs step 3a installs.

    Returns:
        The lines to print.
    """
    have = container.programs | set(installing)
    if container.userns == "no":
        if container.host_restricts_userns:
            first = (
                f"{container.name} has no usable user namespaces, so Claude Code's sandbox "
                "cannot start in it: the host's kernel has "
                "`kernel.apparmor_restrict_unprivileged_userns` on, which no option of the "
                "container lifts. On the host, set it to 0 (`sysctl "
                "kernel.apparmor_restrict_unprivileged_userns=0`, for the whole host), or load "
                "an AppArmor profile that allows `userns,` and create the container again with "
                "`--security-opt apparmor=PROFILE`. Or switch the sandbox off (`calu setup "
                "--no-sandbox`, or `calu config set claude.sandbox.enabled false --project NAME`)"
            )
        else:
            first = (
                f"{container.name} has no user namespaces, so Claude Code's sandbox cannot "
                "start in it. Only a new container changes that: create it again with "
                "`--security-opt seccomp=unconfined` (on a host with AppArmor also "
                "`--security-opt apparmor=unconfined`), or switch the sandbox off (`calu setup "
                "--no-sandbox`, or `calu config set claude.sandbox.enabled false --project NAME`)"
            )
        lines = [first]
        if not container.users:
            lines.append(
                "with everything as root and the sandbox off, only Claude Code's permission "
                "system and calu's built-in rules and checkers keep an agent from calu's login "
                "and keys"
            )
        return lines
    if {"bwrap", "socat"} <= have:
        if container.userns == "yes":
            return ["the sandbox can run in the container; leave it on (recommended)"]
        return [
            "bubblewrap and socat are there; whether the sandbox can start was not measured "
            "(no unshare and no bubblewrap to try with); `calu doctor` in the container says"
        ]
    return [
        "the sandbox needs bubblewrap and socat, which are missing; install them "
        "(`calu container join --yes`) or switch the sandbox off"
    ]


def install_step(name: str, source: str, ref: str, installer: str) -> Step:
    """Build step 3: `install.sh` run as root in the container, from standard input.

    Args:
        name: The container.
        source: The repository to install calu from.
        ref: The branch, tag or commit.
        installer: The text of `install.sh`.

    Returns:
        The step; nothing is run.
    """
    args = _exec(
        name,
        "env",
        "CALU_INSTALL_NONINTERACTIVE=1",
        "bash",
        "-s",
        "--",
        "--source",
        source,
        "--ref",
        ref,
        stdin=True,
    )
    return Step(
        "3",
        f"install calu ({source} at {ref}) in {name} as root; this takes a few minutes",
        tuple(args),
        stdin=installer,
        hint="the installer needs network access to GitHub and PyPI in the container; "
        "without it, install calu there yourself in the host's version and run "
        "`calu container join` again",
    )


def installed_line(name: str, run: Runner) -> str:
    """Ask a running container which calu it has.

    Side effect: runs `calu --version` in the container as root (`docker exec`).

    Args:
        name: The container.
        run: Runs the command.

    Returns:
        The line `calu --version` printed; "" when it failed or printed nothing.
    """
    done = run(_exec(name, "calu", "--version"), None)
    lines = done.stdout.strip().splitlines() if done.returncode == 0 else []
    return lines[-1].strip() if lines else ""


COMMIT_PATTERN = re.compile(r"\(commit ([0-9a-f]{7,40})\)")
"""The commit in a line of `calu --version`."""


def commit_of(line: str) -> str | None:
    """Read the commit from a line of `calu --version`.

    Args:
        line: The line, e.g. "calu 0.1.0 (commit 533d5d5b...)".

    Returns:
        The commit, or None when the line names none.
    """
    found = COMMIT_PATTERN.search(line)
    return found[1] if found else None


@dataclass(frozen=True)
class Recorded:
    """What `survey` found about one container of the registry."""

    entry: Installed
    state: Literal["outdated", "current", "stopped", "gone", "replaced"]
    """`outdated`: it runs, and its calu is not the given version; `current`: it is;
    `stopped`: it does not run; `gone`: Docker has no container of that name; `replaced`:
    the name belongs to a container with another id."""
    calu: str = ""
    """`calu --version` in it now, for a running container; "" otherwise."""

    def line(self) -> str:
        """Describe the container for `calu upgrade`, named as a Docker container.

        Returns:
            "Docker container NAME" and its state in a few words. Nothing here tells the
            person to stop, start or remove a container.
        """
        name = f"Docker container {self.entry.name}"
        if self.state == "outdated":
            return f"{name}: {self.calu or 'no calu'}"
        if self.state == "current":
            return f"{name}: up to date ({self.calu})"
        if self.state == "stopped":
            return (
                f"{name}: not running, left as it is; once it runs, `calu upgrade --containers` "
                "installs calu there"
            )
        if self.state == "gone":
            return f"{name}: no longer exists; forgotten"
        return (
            f"{name}: the name belongs to another container now; forgotten "
            f"(`calu container join {self.entry.name}` records it)"
        )


def survey(found: Sequence[Installed], wanted: str, run: Runner) -> list[Recorded]:
    """Find which recorded containers still exist, run, and have another calu than `wanted`.

    Side effects: runs `docker inspect` for each entry and `calu --version` as root in each
    one that runs and is still the recorded container.

    Args:
        found: The registry's entries (`calu.container_registry.entries`).
        wanted: The line `calu --version` prints for the version they should have.
        run: Runs the commands.

    Returns:
        One result per entry, in their order.

    Raises:
        ContainerError: If docker is missing, or a running container cannot be inspected or
            looked into (`inspect`).
    """
    results: list[Recorded] = []
    for entry in found:
        try:
            container = inspect(entry.name, run)
        except ContainerError as exc:
            if not str(exc).startswith("Docker has no container"):
                raise
            results.append(Recorded(entry, "gone"))
            continue
        if container.id != entry.id:
            results.append(Recorded(entry, "replaced"))
        elif not container.running:
            results.append(Recorded(entry, "stopped"))
        else:
            line = installed_line(entry.name, run)
            results.append(Recorded(entry, "current" if line == wanted else "outdated", line))
    return results


def plan_join(container: Container, given: JoinInput) -> Plan:
    """Build steps 2 to 6 of `calu container join` (section 5.2).

    Step 1 (the database runs on its network) and step 7 (the row) are the caller's. Step 2
    (`docker network connect`) acts on the host's Docker; it is left out for a container on
    the network already and for one on the host's network, which reaches the database at
    127.0.0.1 (its `given.login_entry` must then come from `login_entry(...,
    host_network=True)`). Steps 3 to 6 run as root in the
    container (`docker exec -u root`). Nothing is run here.

    Args:
        container: What `inspect` found; it must run.
        given: The decisions and the data the steps carry.

    Returns:
        The steps, in order, and the notes.

    Raises:
        ContainerError: If the container does not run, or calu is to be installed without
            the installer's text or without bash in the container.
    """
    name = container.name
    if not container.running:
        raise ContainerError(f"{name} does not run; start it (`docker start {name}`) first")
    steps: list[Step] = []
    notes = list(given.notes)
    network = given.names.network
    if container.host_network:
        notes.append(
            f"step 2: {name} runs on the host's network; it reaches the database at 127.0.0.1 "
            f"without the network {network}"
        )
    elif network in container.networks:
        notes.append(f"step 2: {name} is on the network {network} already")
    else:
        steps.append(
            Step(
                "2",
                f"connect {name} to the network {network}",
                ("docker", "network", "connect", network, name),
            )
        )
    if given.install.needed:
        if given.installer is None:
            raise ContainerError("calu is to be installed, and install.sh was not given")
        if "bash" not in container.programs:
            raise ContainerError(
                f"{name} has no bash, which calu's installer needs; install bash in it first"
            )
        steps.append(
            install_step(name, str(given.install.source), str(given.install.ref), given.installer)
        )
    else:
        notes.append(f"step 3: {given.install.note}")
    # calu is in the container after step 3 in every case that gets here, and with it
    # Claude Code.
    bundled = bool(container.calu) or given.install.needed
    missing = missing_programs(container, bundled)
    commands, note = install_commands(container, missing)
    if bundled and "claude" not in container.programs:
        notes.append(
            "step 3a: Claude Code is not installed separately; calu brings its own copy, "
            "and its sessions use that one"
        )
    if note:
        notes.append(f"step 3a: {note}")
    if missing and given.install_missing:
        for command in commands:
            steps.append(Step("3a", f"install what is missing in {name}", tuple(command)))
    elif missing:
        notes.append(
            f"step 3a: not installed: {', '.join(missing)}; to install them later, run on the host:"
        )
        notes.extend(f"  {shlex.join(command)}" for command in commands)
    address = (
        "127.0.0.1 (the host's port)" if container.host_network else f"{given.names.alias}:5432"
    )
    steps.append(
        Step(
            "4",
            f"store the user login for {address} in {name}",
            tuple(_exec(name, "calu", "credential", "set", logins.USER, "--entry", stdin=True)),
            stdin=json.dumps(given.login_entry) + "\n",
        )
    )
    if given.password:
        notes.append(
            "step 5: nothing copied; the container reads the checker keys from the database "
            "with its login and the user password (`calu keys list`)"
        )
    elif given.env_file is not None:
        script = (
            "umask 077 && mkdir -p /etc/calu && cat > /etc/calu/.env.join && "
            f"chmod 600 /etc/calu/.env.join && mv /etc/calu/.env.join {ROOT_ENV_FILE}"
        )
        steps.append(
            Step(
                "5",
                f"copy calu's env file (the checker keys) to {ROOT_ENV_FILE} in {name}, mode 600",
                tuple(_exec(name, "sh", "-c", script, stdin=True)),
                stdin=given.env_file,
            )
        )
    else:
        notes.append("step 5: no user password and no env file on the host: nothing to copy")
    steps.append(
        Step(
            "6",
            f"check {name} with `calu doctor`",
            tuple(_exec(name, "calu", "doctor")),
            fatal=False,
        )
    )
    notes.extend(arrangement_notes(container))
    installing = missing if given.install_missing and not note else []
    notes.extend(sandbox_notes(container, installing))
    return Plan(steps=tuple(steps), notes=tuple(notes))


def carry_out(plan: Plan, run: Runner, say: Callable[[str], None]) -> None:
    """Run the steps of a plan in order.

    Side effects: everything the steps do. Prints, through `say`, one line per step, and the
    output of each step that does not stop the join on failure (`calu doctor`), whether it
    failed or not. It never prints the standard input of a step.

    Args:
        plan: `plan_join`.
        run: Runs the commands.
        say: Prints a line.

    Raises:
        ContainerError: If a fatal step fails; the steps before it stay done, and `join` can
            be run again.
    """
    for step in plan.steps:
        say(f"step {step.number}: {step.why}")
        done = run(list(step.args), step.stdin)
        output = (done.stdout + done.stderr).strip()
        if done.returncode != 0 and step.fatal:
            tail = "\n".join(output.splitlines()[-15:])
            hint = f"\n{step.hint}" if step.hint else ""
            raise ContainerError(
                f"step {step.number} failed (exit {done.returncode}): {step.shown()}\n{tail}{hint}"
            )
        if not step.fatal and output:
            say(output)


@dataclass(frozen=True)
class ContainerRow:
    """A row of the table `containers`."""

    host: str
    name: str
    id: str
    joined_at: datetime

    def line(self) -> str:
        """Render the row for `calu container list`.

        Returns:
            Host, name, the short id and when it joined.
        """
        joined = f"{self.joined_at:%Y-%m-%d %H:%M %Z}"
        return f"{self.host}  {self.name}  {self.id[:12]}  joined {joined}"


async def record(db: Db, host: str, name: str, ident: str) -> None:
    """Record that a container joined (step 7); a second join updates the row.

    Side effects: inserts or updates the row (host, name) of `containers`; the audit trigger
    records it and announces `config_changed`.

    Args:
        db: A connection with the user login.
        host: The machine whose Docker runs the container.
        name: The container's name.
        ident: Docker's container id.
    """
    await db.execute(
        "INSERT INTO containers (host, name, id) VALUES (%s, %s, %s)"
        " ON CONFLICT (host, name) DO UPDATE SET id = excluded.id, joined_at = now()",
        (host, name, ident),
    )


async def listed(db: Db) -> list[ContainerRow]:
    """Read the joined containers.

    Args:
        db: A connection with the user login.

    Returns:
        The rows, by host and name.
    """
    rows = await db.all("SELECT host, name, id, joined_at FROM containers ORDER BY host, name")
    return [ContainerRow(*row) for row in rows]
