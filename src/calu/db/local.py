"""A local PostgreSQL in Docker: the variant `docker` of `calu setup`.

See agent/records/PLAN.md D14, D205.

The container runs from `local-compose.yml` (compose project `calu-db`) and listens on
127.0.0.1 only. Its files are in a host directory chosen at setup (default
`default_data_dir()`), or in the Docker volume `calu-db_data` for a database that an earlier
`calu db up` created. The database owner is `calu_owner`; its password is generated on the
first start and exists in plain text only in calu's memory and, during that first start, in the
container's environment.

`ensure_running` starts a stopped container when a calu command needs the database, so nobody
has to run `calu db up` before `calu run`.

The database is also on a Docker network of its own, `calu`, where it is called `calu-db` and
listens on port 5432 (`agent/records/notes/dev-containers-design.md`, section 3). A dev
container that joins that network reaches it there (`calu container join`). calu creates the
network itself (`ensure_network`), so that `calu db down` does not remove it while dev
containers are connected to it. A database created before the network existed gets it at its
next start: `docker compose up` then creates the container again; its files stay where they
are.

The Docker names come from one place, `names`. The environment variable `PROJECT_ENV` selects
another compose project, from which the network and the alias are derived, so that a second,
throwaway database can be tested beside a real one on the same machine.
"""

import json
import os
import re
import secrets
import socket
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from importlib import resources
from pathlib import Path

from calu.db.target import VOLUME_DATA, DockerBlock, PasswordAuth, Target, TargetError

PROJECT = "calu-db"
"""The compose project of the local database when `PROJECT_ENV` is not set."""
VOLUME = f"{PROJECT}_data"
"""The named volume an early `calu db up` created, of the default project."""
OWNER = "calu_owner"
DATABASE = "calu"
DEFAULT_PORT = 5433
"""The port on 127.0.0.1 of a new local database; `calu setup --port` chooses another one."""

NETWORK_PORT = 5432
"""The port the database listens on in its Docker network."""

PROJECT_ENV = "CALU_DB_PROJECT"
"""A testing aid: the compose project to use instead of `PROJECT`. It must end in `-db`; the
network is the name without `-db`, the alias the name itself (`names`)."""


@dataclass(frozen=True)
class DockerNames:
    """The Docker names of the local database."""

    project: str
    """The compose project, e.g. "calu-db"; its container is `<project>-postgres-1`."""
    network: str
    """The Docker network dev containers join, e.g. "calu"."""
    alias: str
    """The database's host name in that network, e.g. "calu-db"."""
    volume: str
    """The named volume of an early `calu db up`, e.g. "calu-db_data"."""


def names(environ: Mapping[str, str] | None = None) -> DockerNames:
    """Return the Docker names of the local database.

    Without `PROJECT_ENV`: the project "calu-db", the network "calu", the alias "calu-db".
    With it set to e.g. "calutest-db": the project "calutest-db", the network "calutest",
    the alias "calutest-db".

    Args:
        environ: The environment to read `PROJECT_ENV` from; None reads `os.environ`.

    Returns:
        The names.

    Raises:
        DockerError: If `PROJECT_ENV` is set to something else than lower-case letters,
            digits, `-` and `_` that starts with a letter or digit and ends in `-db`.
    """
    env = os.environ if environ is None else environ
    project = env.get(PROJECT_ENV) or PROJECT
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*-db", project) or project == "-db":
        raise DockerError(
            f"{PROJECT_ENV} must be a compose project name that ends in -db (e.g. calutest-db), "
            f"not {project!r}"
        )
    return DockerNames(
        project=project,
        network=project.removesuffix("-db"),
        alias=project,
        volume=f"{project}_data",
    )


class DockerError(Exception):
    """A docker command failed; the message holds its output."""


def compose_file() -> Path:
    """Return the path of the compose file shipped with calu.

    Returns:
        The path of `calu/db/local-compose.yml` inside the installed package.
    """
    return Path(str(resources.files("calu.db").joinpath("local-compose.yml")))


def _run(args: list[str], env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    """Run a docker command and capture its output.

    Args:
        args: The command, starting with "docker".
        env: Extra environment variables for the command.

    Returns:
        The finished process (any exit code).

    Raises:
        DockerError: If docker is not installed.
    """
    try:
        return subprocess.run(
            args,
            capture_output=True,
            text=True,
            env={**os.environ, **(env or {})},
            check=False,
        )
    except FileNotFoundError as exc:
        raise DockerError("docker is not installed or not on PATH") from exc


def volume_exists() -> bool:
    """Tell whether the named data volume exists, i.e. a database was initialized in it.

    Returns:
        True if the volume `calu-db_data` (`DockerNames.volume`) exists.

    Raises:
        DockerError: If docker is not installed, or `PROJECT_ENV` is invalid.
    """
    return _run(["docker", "volume", "inspect", names().volume]).returncode == 0


def default_data_dir() -> Path:
    """Return where `calu setup` puts the files of a new local database unless told otherwise.

    Returns:
        `$XDG_STATE_HOME/calu/db` or `~/.local/state/calu/db`: inside the state directory
        that calu already keeps out of reach of the commands Claude runs (`calu.paths`).
    """
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base) / "calu" / "db"


def mount_of(data: str) -> Path | None:
    """Return the host directory the container mounts for a stored `DockerBlock.data`.

    The container's PostgreSQL runs under a user id of its own and has to traverse the mount,
    so the mounted directory cannot be private to the host user. calu therefore keeps the
    chosen directory itself private (mode 0700) and mounts its subdirectory `pg`.

    Args:
        data: An absolute directory, or `VOLUME_DATA`.

    Returns:
        `<data>/pg`, or None for the named volume.
    """
    return None if data == VOLUME_DATA else Path(data) / "pg"


def _unused(directory: Path) -> bool:
    """Tell whether a directory holds nothing but what `prepare_data_dir` itself creates.

    Args:
        directory: An existing directory.

    Returns:
        True if it is empty, or holds only an empty directory `pg` (a setup that stopped
        before the database was initialized, for example at a mistyped password).
    """
    entries = list(directory.iterdir())
    if not entries:
        return True
    mount = directory / "pg"
    return (
        entries == [mount]
        and mount.is_dir()
        and not mount.is_symlink()
        and not any(mount.iterdir())
    )


def prepare_data_dir(path: Path) -> Path:
    """Check and create the directory for the files of a new local database.

    Side effects: creates `path` with mode 0700 and `path/pg` with mode 0755 (`mount_of`).

    Args:
        path: The directory the user chose; `~` is expanded.

    Returns:
        The absolute directory.

    Raises:
        DockerError: If the path is not absolute after expansion, contains a colon (Docker
            reads one as a separator), is the root or the home directory or a directory above
            the home directory, or already holds something other than the empty `pg` that an
            unfinished setup left behind.
    """
    chosen = path.expanduser()
    if not chosen.is_absolute():
        raise DockerError(f"the data directory must be an absolute path, not {path}")
    chosen = Path(os.path.normpath(chosen))
    home = Path.home()
    if ":" in str(chosen):
        raise DockerError("the data directory must not contain a colon")
    if chosen == Path("/") or chosen == home or chosen in home.parents:
        raise DockerError(f"{chosen} cannot be the data directory of a database")
    if chosen.exists() and (not chosen.is_dir() or not _unused(chosen)):
        raise DockerError(
            f"{chosen} is not an empty directory; choose a new one for a new database"
        )
    chosen.mkdir(mode=0o700, parents=True, exist_ok=True)
    chosen.chmod(0o700)
    (chosen / "pg").mkdir(mode=0o755, exist_ok=True)
    (chosen / "pg").chmod(0o755)
    return chosen


def initialized(data: str = VOLUME_DATA) -> bool:
    """Tell whether a database was initialized at a stored location.

    Args:
        data: An absolute directory, or `VOLUME_DATA`.

    Returns:
        For the named volume: whether it exists. For a directory: whether its `pg`
        subdirectory holds anything.

    Raises:
        DockerError: If docker is not installed (named volume only).
    """
    mount = mount_of(data)
    if mount is None:
        return volume_exists()
    try:
        return any(mount.iterdir())
    except OSError:
        return False


def new_owner_password() -> str:
    """Generate a password for the database owner.

    Returns:
        43 URL-safe random characters (256 bits).
    """
    return secrets.token_urlsafe(32)


def owner_url(password: str, port: int = DEFAULT_PORT) -> str:
    """Build the connection URL of the database owner.

    Args:
        password: The owner password (URL-safe characters, see `new_owner_password`).
        port: The host port of the container.

    Returns:
        E.g. "postgresql://calu_owner:<password>@127.0.0.1:5433/calu".
    """
    return f"postgresql://{OWNER}:{password}@127.0.0.1:{port}/{DATABASE}"


def owner_target(
    password: str,
    port: int = DEFAULT_PORT,
    data: str = VOLUME_DATA,
    stop_with_server: bool = False,
) -> Target:
    """Build the stored record of the owner login of the local database.

    The record requires SCRAM authentication of the server: a session then refuses another
    program that listens on the port, or a cluster in a replaced data directory, because
    neither can prove that it knows the password (measured with postgres:18 and libpq 18).

    Args:
        password: The owner password.
        port: The host port of the container.
        data: An absolute directory, or `VOLUME_DATA`.
        stop_with_server: `DockerBlock.stop_with_server`.

    Returns:
        The target of the variant `docker` for the role `calu_owner`.
    """
    return Target(
        variant="docker",
        conninfo={
            "host": "127.0.0.1",
            "port": str(port),
            "dbname": DATABASE,
            "user": OWNER,
            "require_auth": "scram-sha-256",
        },
        auth=PasswordAuth(password=password),
        docker=DockerBlock(port=port, data=data, stop_with_server=stop_with_server),
    )


def container_data() -> str | None:
    """Say where the existing container of the local database keeps the cluster's files.

    Returns:
        The host directory that is mounted, or `volume:<name>` for a named volume; None if
        no container of the compose project exists, running or stopped, or docker cannot be
        asked (the start that follows reports that).
    """
    try:
        project = names().project
        found = _run(
            ["docker", "ps", "-a", "-q", "--filter", f"label=com.docker.compose.project={project}"]
        )
        ids = found.stdout.split()
        if found.returncode != 0 or not ids:
            return None
        # JSON, not a space-separated template: a bind source may contain spaces.
        shown = _run(["docker", "inspect", ids[0], "--format", "{{json .Mounts}}"])
    except DockerError:
        return None
    if shown.returncode != 0:
        return None
    try:
        mounts = json.loads(shown.stdout)
    except ValueError:
        return None
    if not isinstance(mounts, list):
        return None
    for mount in mounts:
        if not isinstance(mount, dict) or mount.get("Destination") != "/var/lib/postgresql":
            continue
        if mount.get("Type") == "volume":
            name = mount.get("Name")
            return f"volume:{name}" if isinstance(name, str) and name else None
        source = mount.get("Source")
        return source if isinstance(source, str) and source else None
    return None


def ensure_network() -> bool:
    """Create the Docker network of the local database if it does not exist.

    The network is calu's, not the compose project's: `calu db down` leaves it, so dev
    containers that joined it stay connected while the database is stopped.

    Side effect: `docker network create <network>` when `docker network inspect` does not
    find it.

    Returns:
        True if the network was created, False if it existed.

    Raises:
        DockerError: If docker is missing, refuses to create the network, or `PROJECT_ENV`
            is invalid.
    """
    network = names().network
    if _run(["docker", "network", "inspect", network]).returncode == 0:
        return False
    result = _run(["docker", "network", "create", network])
    if result.returncode != 0:
        raise DockerError(result.stderr.strip() or result.stdout.strip())
    return True


def compose_env(port: int, owner_password: str) -> dict[str, str]:
    """Return the variables the compose file reads.

    Args:
        port: Host port on 127.0.0.1.
        owner_password: The owner password for a first start; "" otherwise.

    Returns:
        `CALU_DB_PORT`, `CALU_DB_OWNER_PASSWORD`, and the network and the alias of `names`
        (`CALU_DB_NETWORK`, `CALU_DB_ALIAS`).

    Raises:
        DockerError: If `PROJECT_ENV` is invalid.
    """
    found = names()
    return {
        "CALU_DB_PORT": str(port),
        "CALU_DB_OWNER_PASSWORD": owner_password,
        "CALU_DB_NETWORK": found.network,
        "CALU_DB_ALIAS": found.alias,
    }


def network_login(login: Target) -> Target:
    """Describe the same password login as a dev container in the network reaches it.

    The role, the database and the password stay. The address becomes the database's alias
    in its network, port `NETWORK_PORT`. The login keeps `require_auth=scram-sha-256`, so a
    program that answers under that name without knowing the password is refused. It gets
    no TLS requirement: calu's container has no certificate, and the network does not
    leave the machine.

    Args:
        login: A login of the local database, as this machine stores it.

    Returns:
        The login of the variant `server` for `<alias>:5432`.

    Raises:
        TargetError: If the login does not use a password.
        DockerError: If `PROJECT_ENV` is invalid.
    """
    if not isinstance(login.auth, PasswordAuth):
        raise TargetError("only a password login can be handed to a dev container")
    conninfo = {
        "host": names().alias,
        "port": str(NETWORK_PORT),
        "dbname": login.conninfo.get("dbname", DATABASE),
        "user": login.user,
        "require_auth": "scram-sha-256",
    }
    return Target(variant="server", conninfo=conninfo, auth=login.auth)


def loopback_login(login: Target) -> Target:
    """Describe the same password login as a container on the host's network reaches it.

    A container started with `--network host` shares the host's 127.0.0.1, so it reaches
    the database on the port the host publishes, as the host does. The role, the database
    and the password stay, and so does `require_auth=scram-sha-256`. The result is of the
    variant `server`, so the container's calu never tries to start the database itself.

    Args:
        login: A login of the local database, as this machine stores it (variant `docker`).

    Returns:
        The login of the variant `server` for `127.0.0.1:<the published port>`.

    Raises:
        TargetError: If the login does not use a password or is not of the variant `docker`.
    """
    if not isinstance(login.auth, PasswordAuth):
        raise TargetError("only a password login can be handed to a dev container")
    if login.docker is None:
        raise TargetError("only a login of the local Docker database has a port on 127.0.0.1")
    conninfo = {
        "host": "127.0.0.1",
        "port": str(login.docker.port),
        "dbname": login.conninfo.get("dbname", DATABASE),
        "user": login.user,
        "require_auth": "scram-sha-256",
    }
    return Target(variant="server", conninfo=conninfo, auth=login.auth)


def up(
    port: int = DEFAULT_PORT, owner_password: str | None = None, data: str = VOLUME_DATA
) -> None:
    """Start the container on its network and wait until PostgreSQL accepts connections.

    Side effects: creates the network (`ensure_network`) before the start. A container
    created before the network existed is created again by `docker compose up` to join it;
    its files stay. After a start with an owner password the container is created a second
    time without it, so the password is in the container's configuration only while the
    cluster is being initialized. Once the server accepts connections, `harden` edits the
    container's `pg_hba.conf` so that every login needs a password, and reloads the server.

    Args:
        port: Host port on 127.0.0.1.
        owner_password: Required on the first start (nothing initialized at `data` yet):
            becomes the owner password. Ignored by PostgreSQL once the cluster exists.
        data: Where the cluster's files are: an absolute directory prepared with
            `prepare_data_dir`, or `VOLUME_DATA` for the named volume.

    Raises:
        ValueError: If nothing is initialized at `data` and no owner password is given: a
            start without one never creates a new, empty database.
        DockerError: If docker is missing, `PROJECT_ENV` is invalid, the network cannot be
            created, `docker compose up` fails, or a container of the local database exists
            whose files are somewhere else than `data` (nothing is started or changed then).
    """
    if owner_password is None and not initialized(data):
        raise ValueError("the first start needs the owner password")
    env = compose_env(port, owner_password or "")
    mount = mount_of(data)
    wanted = str(mount) if mount is not None else VOLUME_DATA
    existing = container_data()
    if existing is not None and existing != wanted:
        # `docker compose up` would replace that container: a database that sessions may be
        # using would stop, and another one would answer on its port.
        raise DockerError(
            f"a local calu database already exists on this machine, with its files in "
            f"{existing}; starting one with its files in {wanted} would replace its "
            "container. One machine has one local calu database. To keep using the existing "
            "one, use the credentials that were set up for it (as another user: copy that "
            "user's credential store); to replace it, stop it first with `calu db down` as "
            "the user who set it up"
        )
    if mount is not None:
        env["CALU_DB_DATA"] = str(mount)
    # The compose file names the network as external: it has to exist before the start.
    ensure_network()
    project = names().project
    command = ["docker", "compose", "-f", str(compose_file()), "-p", project, "up", "-d", "--wait"]
    result = _run(command, env)
    if result.returncode != 0:
        raise DockerError(result.stderr.strip() or result.stdout.strip())
    if owner_password:
        # The cluster exists now and ignores the variable from here on. Start the container
        # once more without it, so that the owner password does not stay in the container's
        # configuration, where `docker inspect` shows it to every program that may use Docker.
        result = _run(command, {**env, "CALU_DB_OWNER_PASSWORD": ""})
        if result.returncode != 0:
            raise DockerError(result.stderr.strip() or result.stdout.strip())
    harden()


def listening(port: int, timeout_s: float = 0.5) -> bool:
    """Tell whether something accepts TCP connections on a port of this machine.

    Args:
        port: The port on 127.0.0.1.
        timeout_s: How long to wait for the answer.

    Returns:
        True if a connection was accepted.
    """
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout_s):
            return True
    except OSError:
        return False


def ensure_running(block: DockerBlock) -> bool:
    """Start the local database if it does not answer: the on-demand start.

    See agent/records/PLAN.md D205.

    Nothing is done, and docker is not called, while the port answers. Otherwise the container
    is started as `up` does. A location without an initialized cluster is an error and not a
    reason to create one: that is `calu setup`'s job, with a password.

    Blocking (a container start takes seconds): call it outside the event loop or in a worker
    thread.

    Args:
        block: Port and data location from the stored record.

    Side effect: after a start, the container's restart policy follows
    `block.stop_with_server` (`set_restart`).

    Returns:
        True if the container was started; False if the port answered already, or if the
        record names the old Docker volume and no such volume exists (also when docker is
        not installed).

    Raises:
        DockerError: If the start fails (also because docker is missing while the stored
            data directory holds a database), or nothing is initialized in the stored data
            directory.
    """
    if listening(block.port):
        return False
    if mount_of(block.data) is None:
        # A record of the old form (a plain connection string to this machine) is read as
        # the named volume. Without that volume, or without docker at all, this may be
        # somebody's own local server or a tunnel that only looks like calu's container:
        # start nothing and let the connection attempt say what is wrong.
        try:
            if not volume_exists():
                return False
        except DockerError:
            return False
    elif not initialized(block.data):
        raise DockerError(
            f"the local database does not answer on port {block.port} and {block.data} holds "
            "no database yet; `calu db up` creates it with the stored owner login"
        )
    up(block.port, None, block.data)
    set_restart(block.stop_with_server)
    return True


def set_restart(stop_with_server: bool) -> None:
    """Give the local database's container the restart policy that fits its setting.

    `unless-stopped` (the compose file's) brings the container back when Docker or the
    machine restarts; `no` leaves it stopped until a calu command starts it
    (`DockerBlock.stop_with_server`, PLAN.md D269). The container keeps running either way.

    Side effect: `docker update --restart` on the compose project's containers.

    Args:
        stop_with_server: The setting.

    Raises:
        DockerError: If docker is missing or refuses the update, or `PROJECT_ENV` is invalid.
    """
    project = names().project
    found = _run(
        ["docker", "ps", "-a", "-q", "--filter", f"label=com.docker.compose.project={project}"]
    )
    ids = found.stdout.split()
    if found.returncode != 0 or not ids:
        return
    policy = "no" if stop_with_server else "unless-stopped"
    result = _run(["docker", "update", f"--restart={policy}", *ids])
    if result.returncode != 0:
        raise DockerError(result.stderr.strip() or result.stdout.strip())


HARDEN_SCRIPT = (
    'grep -qE "[[:space:]]trust$" "$PGDATA/pg_hba.conf" || exit 0; '
    'sed -i -E "s/[[:space:]]trust$/ scram-sha-256/" "$PGDATA/pg_hba.conf" && '
    'gosu postgres pg_ctl reload -D "$PGDATA" >/dev/null'
)
"""Replace every `trust` line of the container's pg_hba.conf with `scram-sha-256` and reload;
does nothing when none is left (D163)."""


def harden() -> None:
    """Make PostgreSQL in the container ask every connection for a password.

    See agent/records/PLAN.md D163.

    The official image trusts connections from inside the container, so `docker exec <container>
    psql -U calu_owner` gets in without a password. Any program of the user that may use Docker,
    Claude's included, can do that, with the owner's rights. New volumes are created without
    trust (`POSTGRES_INITDB_ARGS` in the compose file); this converts a volume created before,
    in place, and is a no-op afterwards. calu's own connections come through the published port,
    which already uses `scram-sha-256`, so nothing of calu's changes. Measured on postgres:18:
    afterwards `psql` inside the container fails without a password, works with it, and the
    healthcheck (`pg_isready`) is unaffected.

    Side effects: edits pg_hba.conf in the container's data directory and reloads the server.

    Raises:
        DockerError: If the edit or the reload fails, or `PROJECT_ENV` is invalid.
    """
    result = _run(
        [
            "docker",
            "compose",
            "-f",
            str(compose_file()),
            "-p",
            names().project,
            "exec",
            "-T",
            "postgres",
            "sh",
            "-c",
            HARDEN_SCRIPT,
        ]
    )
    if result.returncode != 0:
        raise DockerError(result.stderr.strip() or result.stdout.strip())


def down() -> None:
    """Stop and remove the container; the data volume and the network are kept.

    The network is external to the compose project (`ensure_network`), so dev containers
    connected to it stay connected.

    Raises:
        DockerError: If docker is missing, `docker compose down` fails, or `PROJECT_ENV` is
            invalid.
    """
    command = ["docker", "compose", "-f", str(compose_file()), "-p", names().project, "down"]
    result = _run(command)
    if result.returncode != 0:
        raise DockerError(result.stderr.strip() or result.stdout.strip())
