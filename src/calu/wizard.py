"""`calu wizard`: Claude Code's own terminal UI with calu's setup skills (requirement 106).

Every command and every write waits for the person's approval, unless the person selects
"accept edits" (below).

It is not a calu session. No checker runs, and it uses neither calu's database nor its
logins. Claude Code starts as the user who runs the command, with that user's own Claude
Code login, in the current directory. It gets:

- the plugin `calu-setup` (`--plugin-dir`): the skills for calu in a container and for
  calu's configuration, which name calu freely, since no supervised agent reads them;
- no settings file of the user or of the project (`--setting-sources ""`), so that no allow
  rule there approves a step by itself. This also keeps out the project's AGENTS.md and
  CLAUDE.md and the user's CLAUDE.md. `QUIET` keeps them and auto-memory out as well, should
  a later Claude Code load them otherwise. The wizard's instructions are then the only ones;
- the permission mode `manual`, and settings (`LOCKED`) that disable auto mode and the bypass
  of permission prompts, so that neither can be switched on during the session. Shift+Tab
  can still select "accept edits", which approves file edits, never commands.

Its environment is the person's, unfiltered: the manual approval of every step is what
secures the session. Only `BEDROCK_ENV` may be added, when the person chooses Bedrock at the
start (`should_ask_bedrock`).

Steps that need the calu user password, a key or sudo are the person's: the skills say so.
Whether a step needs sudo on this machine is decided before the start (`Privileges`,
`privilege_notes`) and told to the session in its system prompt, so that the session gives
the right command line from the first step on.
"""

from __future__ import annotations

import json
import os
import shlex
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

from calu import plugins

BEDROCK_ENV = "CLAUDE_CODE_USE_BEDROCK"
"""The variable that makes Claude Code use AWS Bedrock. Claude Code needs it in its process
environment: a Bedrock login made in its own login flow alone left it logged out (observed by
the owner)."""


def should_ask_bedrock(environment: Mapping[str, str], subscription: bool) -> bool:
    """Tell whether the start asks the person whether Claude Code uses AWS Bedrock.

    Claude Code prefers a subscription login, then `ANTHROPIC_API_KEY`, and decides between
    them itself; the wizard decides only whether `BEDROCK_ENV` is set.

    Args:
        environment: The environment Claude Code will get.
        subscription: Whether Claude Code has a subscription login for this user
            (`calu.ide.question.has_subscription`).

    Returns:
        False when there is a subscription, a non-empty `ANTHROPIC_API_KEY` or `BEDROCK_ENV`
        is set already; True otherwise.
    """
    if subscription or environment.get("ANTHROPIC_API_KEY") or environment.get(BEDROCK_ENV):
        return False
    return True


DOCKER_SOCKET = "/var/run/docker.sock"
"""Docker's socket when `DOCKER_HOST` is not set."""

LOGIN_COMMANDS = (
    "`calu setup`, `calu container join NAME`, `calu keys ...`, `calu db migrate`, "
    "`calu doctor --keys`, `calu doctor --db`, `calu config ...`, `calu checker ...`, "
    "`calu rules ...`, `calu honesty ...` and `calu project ...` on the host"
)
"""The commands of the skills that use calu's login or its database on the host."""

DOCKER_COMMANDS = "`calu container status|create|add-user|install|serve`, `docker ...`"
"""The commands of the skills that use only Docker."""


@dataclass(frozen=True)
class Privileges:
    """What the person's account may do with calu and Docker, found before the start."""

    is_root: bool
    """The wizard runs as root."""
    own_login: bool
    """This account's credential store holds calu's `user` login."""
    root_place: bool
    """Root's place file (`calu.db.place`) is there and trustworthy: calu's database was set
    up by root."""
    installed_by_root: bool
    """calu's installation belongs to root."""
    docker: bool | None
    """This account may use Docker's socket; None when `DOCKER_HOST` names no local socket,
    so it was not checked."""


def docker_access(environment: Mapping[str, str]) -> bool | None:
    """Tell whether this process may read and write Docker's local socket.

    Side effects: none; it asks the kernel with `os.access` and connects to nothing.

    Args:
        environment: The environment Docker's client would get (`DOCKER_HOST`).

    Returns:
        True or False for a local socket (`DOCKER_SOCKET`, or `unix://PATH` in
        `DOCKER_HOST`); None for another `DOCKER_HOST` (TCP, SSH), which is not checked.
    """
    host = environment.get("DOCKER_HOST", "")
    if not host:
        path = DOCKER_SOCKET
    elif host.startswith("unix://"):
        path = urlparse(host).path
    else:
        return None
    return os.access(path, os.R_OK | os.W_OK)


def privilege_notes(found: Privileges) -> str:
    """Say which of the person's command lines need sudo on this machine.

    Args:
        found: What the start found.

    Returns:
        The text for the system prompt: a statement about calu's login and one about
        Docker.
    """
    if found.is_root:
        return (
            "This session runs as root: the person's commands need no sudo. calu's login "
            "and database are root's."
        )
    if found.own_login:
        calu = "calu's login is this account's own: the person runs calu's commands without sudo."
    elif found.root_place:
        calu = (
            "calu's database and its login belong to root on this machine, and this account "
            'has no login of its own (`calu doctor` says "calu runs as root here"). The '
            f"person runs every command that uses the login or the database with sudo: "
            f"{LOGIN_COMMANDS}, e.g. `sudo calu container join NAME`. Without sudo they fail "
            f'with "There is no calu login on this machine". {DOCKER_COMMANDS} and plain '
            "`calu doctor` need no login. Do not suggest `calu setup` without sudo here: it "
            "would create a second database for this account."
        )
    elif found.installed_by_root:
        calu = (
            "calu is installed as root and has no database on this machine yet: the person "
            "sets it up with `sudo calu setup --database docker`, and afterwards runs the "
            f"commands that use the login with sudo too: {LOGIN_COMMANDS}."
        )
    else:
        calu = (
            "calu is installed for this account and has no database yet: the person runs "
            "`calu setup --database docker` without sudo, and calu's commands need no sudo."
        )
    if found.docker is None:
        docker = (
            "DOCKER_HOST names no local socket, so whether docker needs sudo was not "
            "checked; `docker info` shows it."
        )
    elif found.docker:
        docker = f"This account may use Docker without sudo ({DOCKER_COMMANDS})."
    else:
        docker = (
            f"This account may not use Docker's socket: {DOCKER_COMMANDS} need sudo too. You "
            "cannot run them; hand each to the person "
            "with sudo, or the person adds the account to the group docker (which gives it "
            "root's power on this machine) and logs in again."
        )
    return f"{calu} {docker} You cannot run sudo yourself: every such line is the person's."


LOCKED = {
    "permissions": {
        "defaultMode": "default",
        "disableAutoMode": "disable",
        "disableBypassPermissionsMode": "disable",
    }
}
"""Settings given with `--settings`. They apply even with no setting sources. They keep auto
mode and the bypass of permission prompts off for the whole session. Measured with Claude
Code 2.1.319: a start in "auto" or "bypassPermissions" came up in "default"."""

QUIET = {"CLAUDE_CODE_DISABLE_CLAUDE_MDS": "1", "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1"}
"""Variables added to Claude Code's environment: no CLAUDE.md, AGENTS.md or auto-memory of
the user or the project, so that the wizard's own instructions are the only ones. Measured
with Claude Code 2.1.319: `--setting-sources ""` alone already kept the project's AGENTS.md
and CLAUDE.md and the user's CLAUDE.md out of the requests; these keep them out if a later
version loads them otherwise."""

OPENING = (
    "Ask me what I want to set up with calu (calu in a container, or calu's configuration), "
    "then follow the matching skill of the plugin calu-setup."
)
"""The first message when the person gives none."""


def context(honesty_skill: Path, found: Privileges | None = None) -> str:
    """Write what the session's system prompt is told about this session.

    Args:
        honesty_skill: The directory of the code-honesty skill that calu's sessions get.
        found: What the start found about sudo (`privilege_notes`); None leaves it out.

    Returns:
        The text appended to Claude Code's system prompt.
    """
    text = (
        "This session was started with `calu wizard`, to set up or configure calu with the "
        "person. It is not a calu session and calu does not check its steps: the person "
        "approves every command and every write. Never ask for, read, type or store a "
        "password or a key; hand every step that needs one to the person. "
        f"The code-honesty skill that calu gives its sessions is in {honesty_skill}."
    )
    if found is not None:
        text += f" On sudo, found at the start: {privilege_notes(found)}"
    return text


def command(claude: str, request: str | None, found: Privileges | None = None) -> list[str]:
    """Build the command line of Claude Code for `calu wizard`.

    Args:
        claude: The Claude Code executable.
        request: The first message; None for `OPENING`.
        found: What the start found about sudo, for the system prompt; None leaves it out.

    Returns:
        The argument list, with the program first.

    Raises:
        FileNotFoundError: If calu's package lacks one of its plugins.
    """
    setup = plugins.plugin_dir(plugins.SETUP)
    honesty = plugins.plugin_dir(plugins.HONESTY) / "skills" / "honest-code"
    return [
        claude,
        "--plugin-dir",
        str(setup),
        "--setting-sources",
        "",
        "--permission-mode",
        "manual",
        "--settings",
        json.dumps(LOCKED),
        "--append-system-prompt",
        context(honesty, found),
        request or OPENING,
    ]


def start(
    words: Sequence[str],
    claude: str,
    environment: Mapping[str, str],
    execute: Callable[[str, list[str], Mapping[str, str]], object] = os.execve,
    say: Callable[[str], None] = print,
    found: Privileges | None = None,
) -> None:
    """Replace this process with Claude Code as `calu wizard` starts it.

    Side effects: prints the command line (the appended system prompt's text shown as
    "..."), then `execute` replaces the process.

    Args:
        words: The first message as words of the command line; empty for `OPENING`.
        claude: The Claude Code executable.
        environment: The environment Claude Code gets, with `QUIET` added.
        execute: Replaces the process (`os.execve`; tests pass a fake that returns).
        say: Prints a line.
        found: What the caller found about sudo, for the system prompt; None leaves it out.

    Raises:
        FileNotFoundError: If calu's package lacks one of its plugins.
        OSError: If Claude Code cannot be started.
    """
    args = command(claude, " ".join(words) or None, found)
    hidden = args.index("--append-system-prompt") + 1
    shown = [*args[:hidden], "...", *args[hidden + 1 :]]
    say(f"calu wizard: {shlex.join(shown)}")
    execute(claude, args, {**environment, **QUIET})
