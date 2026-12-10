"""How calu starts a language server (`calu.refindex.launch`)."""

import os
import shutil
import socket
import subprocess
import sys
from pathlib import Path

import pytest

from calu.refindex import launch
from calu.refindex.launch import (
    Launch,
    clean_environment,
    confined,
    plain,
    sandbox_prefix,
)
from calu.refindex.lsp import LspNavigator
from calu.refindex.servers import kind_for, locate


def test_the_environment_of_a_started_program_has_no_keys_of_calu(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The checkers' provider keys, `ANTHROPIC_API_KEY` and calu's own secrets are left out;
    everything else stays."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k1")
    monkeypatch.setenv("FIREWORKS_API_KEY", "k2")
    monkeypatch.setenv("CALU_TOKEN", "t")
    monkeypatch.setenv("EDITOR", "vi")
    env = clean_environment()
    assert env["EDITOR"] == "vi" and "PATH" in env
    assert not {"ANTHROPIC_API_KEY", "FIREWORKS_API_KEY", "CALU_TOKEN"} & set(env)


def test_the_sandbox_hides_calus_directories_and_the_network(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The bubblewrap command line makes the file system read-only, gives an empty `/tmp`,
    puts an empty directory over each private directory of calu that exists, and shares no
    network. It does not use `--die-with-parent`, which would follow a worker thread."""
    private = tmp_path / "calu-config"
    private.mkdir()
    monkeypatch.setattr(
        launch, "calu_private_paths", lambda: [str(private), str(tmp_path / "missing")]
    )
    prefix = sandbox_prefix(tmp_path)
    text = " ".join(prefix)
    assert prefix[0] == "bwrap" and prefix[-1] == "--"
    assert "--ro-bind / /" in text and "--tmpfs /tmp" in text and "--unshare-net" in text
    assert f"--tmpfs {private}" in text and "missing" not in text
    assert f"--ro-bind {tmp_path} {tmp_path}" in text
    assert f"--chdir {tmp_path}" in text and "--die-with-parent" not in prefix


def test_the_sandbox_hides_calus_directories_written_with_a_tilde(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`calu_private_paths` writes the directories below the home with "~", which bubblewrap
    does not expand. The prefix names them as absolute paths below the home of the user the
    program runs as: calu's own home, or the home `asuser.enter` switched to."""
    from calu import asuser
    from calu.launch import RunAs

    own = tmp_path / "own"
    other = tmp_path / "ada"
    for home in (own, other):
        (home / ".local" / "state" / "calu").mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: own))
    monkeypatch.setattr(launch, "calu_private_paths", lambda: ["~/.local/state/calu", "~/none"])

    text = " ".join(sandbox_prefix(tmp_path))
    assert f"--tmpfs {own}/.local/state/calu" in text
    assert "~" not in text and "none" not in text

    monkeypatch.setattr(asuser, "_active", RunAs(uid=1000, gid=1000, home=str(other)))
    text = " ".join(sandbox_prefix(tmp_path))
    assert f"--tmpfs {other}/.local/state/calu" in text and str(own) not in text


def test_without_bubblewrap_the_server_starts_bare_and_says_why(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No `bwrap` on the path: the command is started as it is, with the clean environment,
    and the note names the reason. The same when bubblewrap cannot start a sandbox."""
    monkeypatch.setenv("MISTRAL_API_KEY", "k")
    monkeypatch.setattr(shutil, "which", lambda name: None)
    bare = confined(("server", "--stdio"), tmp_path)
    assert bare.command == ("server", "--stdio") and not bare.sandboxed
    assert "not installed" in bare.note and "MISTRAL_API_KEY" not in bare.options["env"]

    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/bwrap")
    failed = subprocess.CompletedProcess(
        [], 1, b"", b"bwrap: No permissions to create new namespace\n"
    )
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: failed)
    refused = confined(("server", "--stdio"), tmp_path)
    assert refused.command == ("server", "--stdio") and not refused.sandboxed
    assert "No permissions to create new namespace" in refused.note

    worked = subprocess.CompletedProcess([], 0, b"", b"")
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: worked)
    inside = confined(("server", "--stdio"), tmp_path)
    assert inside.sandboxed and inside.note == ""
    assert inside.command[0] == "bwrap" and inside.command[-2:] == ("server", "--stdio")


def test_the_remedy_names_what_keeps_the_sandbox_from_starting(tmp_path: Path) -> None:
    """The remedy for a missing bubblewrap is to install it. For one that is there and fails
    under the host's AppArmor restriction it is a change on the host, for any other failure
    `calu doctor`. The kernel setting is read from its file, 1 meaning on."""
    assert launch.sandbox_remedy(launch.NOT_INSTALLED, lambda: True) == "Install bubblewrap"
    failed = "bubblewrap could not start a sandbox (setting up uid map: Permission denied)"
    assert launch.sandbox_remedy(failed, lambda: True) == launch.HOST_USERNS_REMEDY
    assert "calu doctor" in launch.sandbox_remedy(failed, lambda: False)
    setting = tmp_path / "apparmor_restrict_unprivileged_userns"
    assert not launch.userns_restricted(setting)
    setting.write_text("1\n", encoding="ascii")
    assert launch.userns_restricted(setting)
    setting.write_text("0\n", encoding="ascii")
    assert not launch.userns_restricted(setting)


@pytest.mark.skipif(shutil.which("bwrap") is None, reason="bubblewrap is not installed")
def test_a_program_in_the_sandbox_cannot_write_or_reach_the_network(tmp_path: Path) -> None:
    """Runs a shell inside the real sandbox, if bubblewrap can start one on this machine.

    The shell reads a file of the project directory, also when that lies below `/tmp`. It
    cannot create one there, and it sees in `/tmp` only the way to the project directory. It
    cannot connect to a socket that the test listens on at 127.0.0.1, which the same probe
    reaches outside the sandbox. Creates one file in `tmp_path` beforehand. Opens a loopback
    listener for the test's duration. Runs this test's Python interpreter inside and outside
    the sandbox."""
    (tmp_path / "seen.py").write_text("x = 1\n", encoding="utf-8")
    with socket.create_server(("127.0.0.1", 0)) as listener:
        port = listener.getsockname()[1]
        probe = (
            "import socket\n"
            "try:\n"
            f"    socket.create_connection(('127.0.0.1', {port}), timeout=2).close()\n"
            "    print('net:open')\n"
            "except OSError:\n"
            "    print('net:closed')\n"
        )
        outside = subprocess.run(
            [sys.executable, "-I", "-c", probe], capture_output=True, text=True, check=False
        )
        assert outside.stdout.strip() == "net:open"
        script = (
            'touch here 2>/dev/null; cat seen.py; ls; echo "-- /tmp"; ls -A /tmp; "$1" -I -c "$2"'
        )
        start = confined(("sh", "-c", script, "sh", sys.executable, probe), tmp_path)
        if not start.sandboxed:
            pytest.skip(f"no sandbox here: {start.note}")
        done = subprocess.run(
            start.command,
            cwd=tmp_path,
            capture_output=True,
            text=True,
            check=False,
            **start.options,
        )
    in_tmp = Path("/tmp") in tmp_path.parents
    way = [tmp_path.relative_to("/tmp").parts[0]] if in_tmp else []
    assert done.stdout.split() == ["x", "=", "1", "seen.py", "--", "/tmp", *way, "net:closed"]
    assert [path.name for path in tmp_path.iterdir()] == ["seen.py"]


def test_a_sandboxed_server_is_not_told_a_process_to_watch(tmp_path: Path) -> None:
    """A language server ends when the process its client names is gone. Inside its own
    process namespace it cannot see calu, so the navigator names none there."""
    navigator = LspNavigator(tmp_path)
    navigator.launched = plain(("server",), tmp_path)
    assert isinstance(navigator._initialize()["processId"], int)
    navigator.launched = Launch(("bwrap", "--", "server"), sandboxed=True)
    assert navigator._initialize()["processId"] is None


def test_a_server_of_another_user_is_not_told_a_process_to_watch(tmp_path: Path) -> None:
    """A language server finds out whether its client's process is gone by sending it signal
    0, and ends on any error. A server that runs as another user than calu's process may not
    signal it, so the navigator names no process then (basedpyright ended within 6 s under
    `calu serve --user`, 2026-12-10). A server started as calu's own user is told calu's
    process. No process is started."""
    navigator = LspNavigator(tmp_path)
    navigator.launched = Launch(("server",), {"user": os.getuid() + 1, "env": {}})
    assert navigator._initialize()["processId"] is None
    navigator.launched = Launch(("server",), {"user": os.getuid(), "env": {}})
    assert navigator._initialize()["processId"] == os.getpid()


def test_a_server_from_the_projects_tools_gets_that_directory_first_on_its_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A server that lies in the project's own tool directory is started with that directory
    first on its path. For the `bin` of a Python environment `VIRTUAL_ENV` is set as well;
    for another directory (`node_modules/.bin`) it is not. Creates files in `tmp_path`."""
    monkeypatch.delenv("VIRTUAL_ENV", raising=False)
    monkeypatch.setattr(shutil, "which", lambda name: None)
    python_bin = tmp_path / ".venv" / "bin"
    python_bin.mkdir(parents=True)
    (tmp_path / ".venv" / "pyvenv.cfg").write_text("", encoding="utf-8")
    env = confined(("server",), tmp_path, own_bin=python_bin).options["env"]
    assert env["VIRTUAL_ENV"] == str(tmp_path / ".venv")
    assert env["PATH"].split(":")[0] == str(python_bin)
    node_bin = tmp_path / "node_modules" / ".bin"
    node_bin.mkdir(parents=True)
    env = confined(("server",), tmp_path, own_bin=node_bin).options["env"]
    assert env["PATH"].split(":")[0] == str(node_bin) and "VIRTUAL_ENV" not in env
    assert "VIRTUAL_ENV" not in confined(("server",), tmp_path).options["env"]


def test_each_language_has_its_server_and_a_setting_can_name_another(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The server is chosen by the file's ending. calu knows the usual server of a language;
    a configured ending replaces its command, adds a language calu does not know, or, with an
    empty command, switches the server off. `locate` finds the program in the project's own
    tools before the path. typescript-language-server counts as installed only with a
    TypeScript that has `tsserver.js` (it cannot start without one). Creates two files in
    `tmp_path`."""
    assert kind_for("src/main.rs", {}).command == ("rust-analyzer",)  # type: ignore[union-attr]
    assert kind_for("a/b.tsx", {}).language == "typescript"  # type: ignore[union-attr]
    assert kind_for("lib/x.cpp", {}).command == ("clangd",)  # type: ignore[union-attr]
    assert kind_for("notes.txt", {}) is None
    other = kind_for("src/main.rs", {".rs": ["ra-multiplex", "client"]})
    assert other is not None and other.command == ("ra-multiplex", "client")
    assert other.language == "rust" and other.project_bins == ()
    new = kind_for("a.nim", {".nim": ["nimlangserver"]})
    assert new is not None and (new.language, new.suffixes) == ("nim", (".nim",))
    assert kind_for("src/main.rs", {".rs": []}) is None

    typescript = kind_for("a.ts", {})
    assert typescript is not None
    monkeypatch.setattr(shutil, "which", lambda name: None)
    assert locate(typescript, tmp_path) == ((), False)
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")
    assert locate(typescript, tmp_path) == ((), False)
    tsserver = tmp_path / "node_modules" / "typescript" / "lib" / "tsserver.js"
    tsserver.parent.mkdir(parents=True)
    tsserver.write_text("", encoding="utf-8")
    assert locate(typescript, tmp_path) == (("typescript-language-server", "--stdio"), False)
    program = tmp_path / "node_modules" / ".bin" / "typescript-language-server"
    program.parent.mkdir(parents=True)
    program.write_text("", encoding="utf-8")
    assert locate(typescript, tmp_path) == ((str(program), "--stdio"), True)
