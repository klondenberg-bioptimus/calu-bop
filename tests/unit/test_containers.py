"""`calu container join` and `list` without Docker (dev-containers-design.md, section 5.2).

Every command goes to a fake runner that records the argument lists and the standard input
and answers from a scripted container; no docker, no network and no database is used.
Every key and password here is made up.
"""

import base64
import io
import json
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest

from calu import cli, container_registry, containers, logins
from calu.credentials import CredentialStore, decrypt_entry
from calu.db import local as local_db
from calu.db.target import Target
from calu.setup import user_login
from tests.conftest import TEST_KDF

HOST = containers.HostCalu(
    version="0.1.0", source="https://github.com/kadeng/calu", commit="abc123" * 6 + "abcd"
)
"""The host's calu: installed from GitHub at a commit."""

INSTALLER = "#!/usr/bin/env bash\necho fake installer\n"
"""A made-up `install.sh`."""

NAMES = local_db.names({})
"""The default Docker names."""


def login() -> Target:
    """Return a made-up user login of the local database, as the host stores it.

    Returns:
        The login of `calu_admin` at 127.0.0.1:5544.
    """
    return user_login(local_db.owner_target("owner-pw", 5544, "/srv/db"), "user-pw")


def container(**changes: object) -> containers.Container:
    """Return a running container with everything in place, changed as asked.

    Args:
        **changes: Fields of `Container` to set.

    Returns:
        The container.
    """
    fields: dict[str, object] = {
        "name": "mydev",
        "id": "f" * 64,
        "running": True,
        "networks": frozenset({"bridge", "calu"}),
        "calu": HOST.line(),
        "programs": frozenset({"claude", "socat", "bwrap", "curl", "bash"}),
        "package_manager": "apt-get",
        "userns": "yes",
        "users": ("dev",),
    }
    fields.update(changes)
    return containers.Container(**fields)  # type: ignore[arg-type]


def given(
    found: containers.Container,
    install_missing: bool = False,
    password: bool = True,
    env_file: str | None = None,
) -> containers.JoinInput:
    """Build the input of `plan_join` as `calu container join` does.

    Args:
        found: The container.
        install_missing: The answer of step 3a.
        password: Whether the host's store has a user password.
        env_file: The host's env file for a store without one.

    Returns:
        The input, with a login entry made with test cost parameters for the container's
        kind of network (`found.host_network`).
    """
    install = containers.calu_install(found, HOST)
    return containers.JoinInput(
        names=NAMES,
        install=install,
        installer=INSTALLER if install.needed else None,
        install_missing=install_missing,
        login_entry=containers.login_entry(
            login(), "user-pw" if password else None, TEST_KDF, host_network=found.host_network
        ),
        password=password,
        env_file=env_file,
    )


def numbers(plan: containers.Plan) -> list[str]:
    """Return the step numbers of a plan.

    Args:
        plan: The plan.

    Returns:
        The numbers in order.
    """
    return [step.number for step in plan.steps]


def test_a_container_that_is_joined_already_gets_only_its_login_and_the_check() -> None:
    """Connected, calu at the host's commit, nothing missing, keys in the database."""
    plan = containers.plan_join(container(), given(container()))
    assert numbers(plan) == ["4", "6"]
    login_step, check = plan.steps
    assert login_step.args == (
        "docker", "exec", "-i", "-u", "root", "mydev",
        "calu", "credential", "set", "user", "--entry",
    )  # fmt: skip
    assert check.args == ("docker", "exec", "-u", "root", "mydev", "calu", "doctor")
    assert not check.fatal
    text = "\n".join(plan.notes)
    assert "on the network calu already" in text
    assert "has the host's calu" in text
    assert "nothing copied" in text and "checker keys from the database" in text
    assert "the sandbox can run in the container; leave it on" in text


def test_a_fresh_container_is_connected_given_calu_and_what_the_owner_agreed_to() -> None:
    """Steps 2, 3 and 3a with their exact commands; the installer and the login travel on
    standard input, never on a command line."""
    fresh = container(networks=frozenset({"bridge"}), calu="", programs=frozenset({"curl", "bash"}))
    plan = containers.plan_join(fresh, given(fresh, install_missing=True))
    assert numbers(plan) == ["2", "3", "3a", "4", "6"]
    connect, install, packages, store_login, _ = plan.steps
    assert connect.args == ("docker", "network", "connect", "calu", "mydev")
    assert install.args == (
        "docker", "exec", "-i", "-u", "root", "mydev",
        "env", "CALU_INSTALL_NONINTERACTIVE=1", "bash", "-s", "--",
        "--source", HOST.source, "--ref", HOST.commit,
    )  # fmt: skip
    assert install.stdin == INSTALLER and "network access" in install.hint
    assert packages.args[-1] == (
        "apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "
        "bubblewrap socat"
    )
    # Step 3 installs calu, which brings Claude Code: no installer of its own is run.
    assert not any(containers.CLAUDE_INSTALLER in " ".join(step.args) for step in plan.steps)
    assert any("calu brings its own copy" in note for note in plan.notes)
    entry = json.loads(store_login.stdin or "")
    for step in plan.steps:
        assert "user-pw" not in " ".join(step.args)
        assert entry["ciphertext"] not in " ".join(step.args)
        assert "< (standard input)" in step.shown() or step.stdin is None


def test_without_the_owners_yes_nothing_is_installed_and_the_commands_are_printed() -> None:
    """`--no-install`, or "no" at the question: step 3a prints, it does not run."""
    lacking = container(programs=frozenset({"bash"}), package_manager="dnf")
    plan = containers.plan_join(lacking, given(lacking, install_missing=False))
    assert "3a" not in numbers(plan)
    text = "\n".join(plan.notes)
    assert "not installed: bwrap, socat" in text
    assert "docker exec -u root mydev dnf install -y -q bubblewrap socat" in text
    assert containers.CLAUDE_INSTALLER not in text
    assert "the sandbox needs bubblewrap and socat" in text


def test_claude_code_counts_as_missing_only_where_calu_is_not() -> None:
    """Without calu in the container, Claude Code is named and its installer is the last
    command, with curl installed first. With calu there (`bundled`), it is never named."""
    bare = container(programs=frozenset({"bash"}), package_manager="apk")
    assert containers.missing_programs(bare) == ["claude", "bwrap", "socat"]
    assert containers.missing_programs(bare, bundled=True) == ["bwrap", "socat"]
    commands, note = containers.install_commands(bare, containers.missing_programs(bare))
    assert note == ""
    assert commands[0][-5:] == ["add", "--no-cache", "bubblewrap", "socat", "curl"]
    assert commands[-1][-1] == f"curl -fsSL {containers.CLAUDE_INSTALLER} | bash"


def test_a_container_without_a_package_manager_is_told_what_to_install_by_hand() -> None:
    lacking = container(programs=frozenset({"bash", "curl", "claude"}), package_manager=None)
    plan = containers.plan_join(lacking, given(lacking, install_missing=True))
    assert "3a" not in numbers(plan)
    assert any("has no apt-get, dnf or apk: install bubblewrap socat" in n for n in plan.notes)


def test_a_store_without_a_user_password_copies_the_env_file_with_mode_600() -> None:
    """Section 14.4: only then is the env file copied, on standard input."""
    env = "ANTHROPIC_API_KEY=sk-test-not-a-real-key\n"
    plan = containers.plan_join(container(), given(container(), password=False, env_file=env))
    assert numbers(plan) == ["4", "5", "6"]
    copy = plan.steps[1]
    assert copy.stdin == env and env.strip() not in " ".join(copy.args)
    assert copy.args[:6] == ("docker", "exec", "-i", "-u", "root", "mydev")
    assert "umask 077" in copy.args[-1] and "chmod 600" in copy.args[-1]
    assert copy.args[-1].endswith("/etc/calu/.env")
    entry = json.loads(plan.steps[0].stdin or "")
    assert entry["kdf"] == "none", "the container's login is as unprotected as the host's"
    none = containers.plan_join(container(), given(container(), password=False))
    assert "5" not in numbers(none)
    assert any("nothing to copy" in note for note in none.notes)


def test_a_container_without_user_namespaces_is_told_that_only_a_new_one_helps() -> None:
    """Section 5.4: no bubblewrap or socat is offered, the two ways out are named, and
    with everything as root what then protects calu."""
    closed = container(programs=frozenset({"bash", "claude"}), userns="no", users=())
    assert containers.missing_programs(closed) == []
    plan = containers.plan_join(closed, given(closed, install_missing=True))
    assert "3a" not in numbers(plan)
    text = "\n".join(plan.notes)
    assert "has no user namespaces" in text and "seccomp=unconfined" in text
    assert "apparmor=unconfined" in text and "calu setup --no-sandbox" in text
    assert "only Claude Code's permission system and calu's built-in rules" in text
    assert "the container has no such user" in text


def test_the_hosts_user_namespace_restriction_is_named_with_its_fixes_on_the_host() -> None:
    """Under `kernel.apparmor_restrict_unprivileged_userns` the container's own options do
    not help: join names the host's setting and the AppArmor profile, and offers no
    bubblewrap. The probe line `restrict=1` sets the flag."""
    run, _ = scripted(PROBE + "restrict=1\n", INSPECTED)
    found = containers.inspect("mydev", run)
    assert found.host_restricts_userns and found.userns == "no"
    restricted = container(programs=frozenset({"bash"}), userns="no", host_restricts_userns=True)
    assert containers.missing_programs(restricted, bundled=True) == []
    text = "\n".join(containers.sandbox_notes(restricted, []))
    assert "apparmor_restrict_unprivileged_userns=0" in text and "userns," in text
    assert "seccomp=unconfined" not in text and "calu setup --no-sandbox" in text
    assert not containers.inspect("mydev", scripted(PROBE, INSPECTED)[0]).host_restricts_userns


def test_the_probe_maps_a_uid_as_an_unprivileged_user() -> None:
    """Creating a user namespace succeeds under the host's restriction; writing its uid map
    does not. So the probe maps one, as nobody where `setpriv` is there."""
    assert "unshare --user --map-root-user true" in containers.PROBE_SCRIPT
    assert "setpriv --reuid=65534" in containers.PROBE_SCRIPT
    assert "apparmor_restrict_unprivileged_userns" in containers.PROBE_SCRIPT


def test_join_run_a_second_time_changes_only_what_is_not_right() -> None:
    """After a first join the container is on the network and has calu; a second join
    renews the login (a new password, for one) and checks again."""
    fresh = container(networks=frozenset({"bridge"}), calu="calu 0.1.0")
    first = containers.plan_join(fresh, given(fresh))
    assert numbers(first) == ["2", "3", "4", "6"]
    after = container()
    assert numbers(containers.plan_join(after, given(after))) == ["4", "6"]


def test_calu_is_installed_at_the_hosts_commit_or_at_a_named_ref() -> None:
    same = container()
    assert not containers.calu_install(same, HOST).needed
    older = container(calu="calu 0.1.0 (commit 0000)")
    assert containers.calu_install(older, HOST) == containers.CaluInstall(
        source=HOST.source, ref=HOST.commit
    )
    named = containers.calu_install(same, HOST, ref="main")
    assert (named.source, named.ref) == (HOST.source, "main")
    local = containers.HostCalu(version="0.1.0", source=None, commit=None)
    kept = containers.calu_install(same, local)
    assert not kept.needed and "--calu-ref" in kept.note
    with pytest.raises(containers.ContainerError, match="--calu-ref"):
        containers.calu_install(container(calu=""), local)
    with pytest.raises(containers.ContainerError, match="--calu-source"):
        containers.calu_install(container(calu=""), local, ref="main")
    assert containers.calu_install(
        container(calu=""), local, source="https://github.com/x/y", ref="main"
    ).needed


def test_the_installer_comes_from_github_at_the_same_ref() -> None:
    assert containers.installer_url("https://github.com/kadeng/calu", "abc") == (
        "https://raw.githubusercontent.com/kadeng/calu/abc/install.sh"
    )
    assert containers.installer_url("https://github.com/kadeng/calu.git", "v1/x").endswith(
        "/kadeng/calu/v1/x/install.sh"
    )
    with pytest.raises(containers.ContainerError, match="no GitHub repository"):
        containers.installer_url("https://gitlab.com/a/b", "main")
    with pytest.raises(containers.ContainerError, match="no branch"):
        containers.installer_url("https://github.com/a/b", "-x;rm")


def test_the_login_entry_opens_with_the_same_password_at_the_network_address() -> None:
    """Section 5.2 step 4: the container's calu asks the same user password."""
    entry = containers.login_entry(login(), "user-pw", TEST_KDF)
    target = Target.parse(decrypt_entry(logins.USER, entry, "user-pw"))
    assert target.conninfo["host"] == "calu-db" and target.conninfo["port"] == "5432"
    assert target.auth == login().auth
    plain = containers.login_entry(login(), None, TEST_KDF)
    assert Target.parse(base64.b64decode(str(plain["secret"]))) == target


def test_a_container_on_the_hosts_network_is_not_connected_and_gets_the_loopback_login() -> None:
    """`--network host`: no step 2, which Docker would refuse; the login is for 127.0.0.1 on
    the host's published port (5544 here), of the variant `server`, with the same password."""
    on_host = container(networks=frozenset({"host"}), host_network=True)
    plan = containers.plan_join(on_host, given(on_host))
    assert numbers(plan) == ["4", "6"]
    assert "127.0.0.1" in plan.steps[0].why
    assert "runs on the host's network" in "\n".join(plan.notes)
    stdin = plan.steps[0].stdin or ""
    target = Target.parse(decrypt_entry(logins.USER, json.loads(stdin), "user-pw"))
    assert target.variant == "server" and target.docker is None
    assert target.conninfo["host"] == "127.0.0.1" and target.conninfo["port"] == "5544"
    assert target.conninfo["require_auth"] == "scram-sha-256"
    assert target.auth == login().auth


def scripted(
    probe: str, inspect: object | None = None, failing: str = ""
) -> tuple[containers.Runner, list[tuple[list[str], str | None]]]:
    """Return a fake runner that answers as a container would, and its record.

    Args:
        probe: What the probe script prints in the container.
        inspect: What `docker inspect` prints (as JSON); None for "no such container".
        failing: A word; a command that contains it exits with 1.

    Returns:
        The runner and the list it appends (arguments, standard input) to; no command runs.
    """
    seen: list[tuple[list[str], str | None]] = []

    def run(args: list[str], stdin: str | None) -> subprocess.CompletedProcess[str]:
        seen.append((args, stdin))
        if args[:2] == ["docker", "inspect"]:
            if inspect is None:
                return subprocess.CompletedProcess(args, 1, "", "No such object: mydev")
            return subprocess.CompletedProcess(args, 0, json.dumps([inspect]), "")
        if args[-2:] == ["-c", containers.PROBE_SCRIPT]:
            return subprocess.CompletedProcess(args, 0, probe, "")
        if failing and failing in args:
            return subprocess.CompletedProcess(args, 1, "", f"{failing} went wrong")
        return subprocess.CompletedProcess(args, 0, "", "")

    return run, seen


INSPECTED = {
    "Id": "f" * 64,
    "State": {"Running": True},
    "NetworkSettings": {"Networks": {"bridge": {}}},
}
"""What `docker inspect` says about a running container on the default network."""

PROBE = "calu=calu 0.1.0\nhas=bash\nhas=curl\npkg=apt-get\nuserns=no\nuser=dev\nuser=ada\n"
"""What the probe prints in a container with an old calu and no user namespaces."""


def test_inspect_reads_dockers_answer_and_the_probe() -> None:
    run, seen = scripted(PROBE, INSPECTED)
    found = containers.inspect("mydev", run)
    assert found == containers.Container(
        name="mydev",
        id="f" * 64,
        running=True,
        networks=frozenset({"bridge"}),
        calu="calu 0.1.0",
        programs=frozenset({"bash", "curl"}),
        package_manager="apt-get",
        userns="no",
        users=("dev", "ada"),
    )
    assert seen[1][0][:5] == ["docker", "exec", "-u", "root", "mydev"]
    on_host, _ = scripted(PROBE, {**INSPECTED, "HostConfig": {"NetworkMode": "host"}})
    assert containers.inspect("mydev", on_host).host_network
    stopped, seen = scripted(PROBE, {**INSPECTED, "State": {"Running": False}})
    assert not containers.inspect("mydev", stopped).running and len(seen) == 1
    missing, _ = scripted(PROBE, None)
    with pytest.raises(containers.ContainerError, match="no container 'mydev'"):
        containers.inspect("mydev", missing)


def test_carry_out_stops_at_a_failing_step_but_not_at_the_check() -> None:
    """A failed step names its command and what to do; its standard input is never said."""
    fresh = container(networks=frozenset({"bridge"}), calu="")
    plan = containers.plan_join(fresh, given(fresh))
    said: list[str] = []
    run, seen = scripted("", failing="bash")
    with pytest.raises(containers.ContainerError, match="step 3 failed") as caught:
        containers.carry_out(plan, run, said.append)
    assert "network access to GitHub and PyPI" in str(caught.value)
    assert [args[:3] for args, _ in seen] == [
        ["docker", "network", "connect"],
        ["docker", "exec", "-i"],
    ]
    said.clear()
    run, seen = scripted("", failing="doctor")
    containers.carry_out(plan, run, said.append)
    assert said[-1] == "doctor went wrong", "the check's report is printed, not fatal"
    assert not any(INSTALLER.strip() in line or "ciphertext" in line for line in said)


@pytest.mark.parametrize("host_network", [False, True], ids=["bridge", "host-network"])
def test_join_from_the_command_line_asks_and_records(
    monkeypatch: pytest.MonkeyPatch,
    store: CredentialStore,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    host_network: bool,
    isolated_container_registry: Path,
) -> None:
    """The whole command with a fake Docker, a fake download and a fake database.

    On the default network the container is connected to calu's network and gets the login
    for calu-db:5432; on the host's network it is not connected and gets the login for
    127.0.0.1 on the host's port. Replaced for the test: `local_db.up`, `set_restart` and
    `initialized` (nothing starts), `containers.host_calu`, `cli._with_admin` (no
    connection; it records the call).
    `XDG_CONFIG_HOME` points at `tmp_path`, so the env file read is the test's own. Without a
    terminal the question of step 3a is answered "no".
    """
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.delenv(local_db.PROJECT_ENV, raising=False)
    owner = local_db.owner_target("owner-pw", 5544, "/srv/db")
    store.save(logins.DB_ADMIN, owner.dump(), "user-pw")
    store.save(logins.USER, user_login(owner, "user-pw").dump(), "user-pw")
    started: list[tuple[object, ...]] = []
    monkeypatch.setattr(local_db, "initialized", lambda data: True)
    monkeypatch.setattr(local_db, "up", lambda *args: started.append(args))
    monkeypatch.setattr(local_db, "set_restart", lambda stops: None)
    monkeypatch.setattr(containers, "host_calu", lambda: HOST)
    recorded: list[str] = []

    async def with_admin(url: object, work: Callable[..., object]) -> str:
        """Stand in for the database step: record that it was reached."""
        recorded.append(str(url))
        return "step 7: recorded"

    monkeypatch.setattr(cli, "_with_admin", with_admin)
    inspected = {**INSPECTED, "HostConfig": {"NetworkMode": "host" if host_network else "bridge"}}
    run, seen = scripted(PROBE, inspected)
    fetched: list[str] = []

    def fetch(url: str) -> str:
        """Return the made-up installer and record the address."""
        fetched.append(url)
        return INSTALLER

    monkeypatch.setattr("sys.stdin", io.StringIO("user-pw\n"))
    args = cli.build_parser().parse_args(["container", "join", "mydev"])
    cli._typed.clear()
    cli.cmd_container(args, store, run, fetch)
    out = capsys.readouterr().out
    assert started == [(5544, None, "/srv/db")]
    assert fetched == [f"https://raw.githubusercontent.com/kadeng/calu/{HOST.commit}/install.sh"]
    commands = [args for args, _ in seen]
    connected = ["docker", "network", "connect", "calu", "mydev"] in commands
    assert connected != host_network
    # The probe names apt-get too; step 3a's commands are the package install and Claude
    # Code's installer, and neither may run after a "no".
    joined = [" ".join(args) for args in commands]
    assert not any("apt-get update" in line or "apt-get install" in line for line in joined)
    assert not any(containers.CLAUDE_INSTALLER in line for line in joined), "the answer was no"
    entry = json.loads(next(stdin for args, stdin in seen if "--entry" in args) or "")
    conninfo = Target.parse(decrypt_entry(logins.USER, entry, "user-pw")).conninfo
    assert (conninfo["host"], conninfo["port"]) == (
        ("127.0.0.1", "5544") if host_network else ("calu-db", "5432")
    )
    assert recorded and "step 7: recorded" in out
    assert "has no user namespaces" in out and "calu serve --user dev" in out
    # The file registry for `calu upgrade`: the commit installed, from the host's source.
    (entry,) = container_registry.entries(isolated_container_registry)
    assert (entry.name, entry.id, entry.source, entry.ref) == (
        "mydev",
        INSPECTED["Id"],
        HOST.source,
        HOST.commit,
    )


def test_join_refuses_contradicting_options_and_list_takes_no_name(
    monkeypatch: pytest.MonkeyPatch, store: CredentialStore, capsys: pytest.CaptureFixture[str]
) -> None:
    """`--yes` with `--no-install` is refused by the command; a missing NAME for `join` and a
    NAME given to `list` by the parser of their subcommands (exit code 2)."""
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    argv = ["container", "join", "mydev", "--yes", "--no-install"]
    assert cli.main(argv, store_factory=lambda: store) == 1
    assert "contradict" in capsys.readouterr().err
    for argv, message in (
        (["container", "join"], "the following arguments are required: name"),
        (["container", "list", "mydev"], "unrecognized arguments: mydev"),
    ):
        with pytest.raises(SystemExit) as stopped:
            cli.main(argv, store_factory=lambda: store)
        assert stopped.value.code == 2
        assert message in capsys.readouterr().err


def test_credential_set_entry_stores_what_another_machine_encrypted(
    monkeypatch: pytest.MonkeyPatch, store: CredentialStore, capsys: pytest.CaptureFixture[str]
) -> None:
    """Section 5.2 step 4, the receiving side: nothing is asked, nothing decrypted."""
    entry = containers.login_entry(login(), "user-pw", TEST_KDF)
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(entry) + "\n"))
    assert cli.main(["credential", "set", "user", "--entry"], store_factory=lambda: store) == 0
    assert "protected by its password" in capsys.readouterr().out
    assert Target.parse(store.load("user", "user-pw")).conninfo["host"] == "calu-db"
    for bad in ("not json", json.dumps({"kdf": "argon2id"}), json.dumps({"kdf": "x"})):
        monkeypatch.setattr("sys.stdin", io.StringIO(bad + "\n"))
        assert cli.main(["credential", "set", "user", "--entry"], store_factory=lambda: store) == 1
        assert "not stored" in capsys.readouterr().err
    plain = containers.login_entry(login(), None, TEST_KDF)
    plain["secret"] = base64.b64encode(b"{not a login").decode()
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(plain) + "\n"))
    assert cli.main(["credential", "set", "user", "--entry"], store_factory=lambda: store) == 1


def test_the_version_line_names_the_commit_when_it_is_known(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """`calu --version` is what join compares with the container's."""
    monkeypatch.setattr(containers, "host_calu", lambda: HOST)
    with pytest.raises(SystemExit):
        cli.main(["--version"])
    assert capsys.readouterr().out.strip() == f"calu 0.1.0 (commit {HOST.commit})"
    assert containers.HostCalu("0.1.0", None, None).line() == "calu 0.1.0"


def test_the_default_runner_cannot_reach_the_machines_docker_in_a_test() -> None:
    """The guard of `tests/conftest.py` covers `containers.run_command`, the runner
    `calu container join` uses when no fake is passed. A command that would change a
    container or a network raises and starts no process. The container and network named
    here cannot exist, so a broken guard would change nothing."""
    name = "calu-test-guard-no-such-container"
    with pytest.raises(AssertionError, match="machine's own Docker"):
        containers.run_command(["docker", "exec", "-u", "root", name, "true"], None)
    with pytest.raises(AssertionError, match="machine's own Docker"):
        containers.run_command(["docker", "network", "connect", "calu-test-guard-none", name])
    # A command that changes nothing passes through to the real `subprocess.run`.
    assert containers.run_command(["true"]).returncode == 0
