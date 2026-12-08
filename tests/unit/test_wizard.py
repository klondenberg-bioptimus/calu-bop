"""`calu wizard` and calu's plugins, without starting Claude Code (requirement 106).

The process replacement is a fake that records its arguments; the plugins are read from
calu's package as they ship.
"""

import io
import json
import os
import re
import sys
from pathlib import Path

import pytest

from calu import cli, plugins, wizard
from calu.credentials import CredentialStore
from calu.disguise import COVER

FRONTMATTER = re.compile(
    r"\A---\nname: (?P<name>[a-z0-9-]+)\ndescription: (?P<description>.+)\n---\n"
)
"""The head of a SKILL.md: its name and a one-line description."""


def recorded() -> tuple[list[tuple[str, list[str], dict[str, str]]], object]:
    """Return a list and a fake `os.execve` that appends its arguments to it.

    Returns:
        The list and the fake.
    """
    calls: list[tuple[str, list[str], dict[str, str]]] = []

    def execute(path: str, args: list[str], environment: dict[str, str]) -> None:
        """Record one start.

        Args:
            path: The program.
            args: Its arguments.
            environment: Its environment.
        """
        calls.append((path, args, dict(environment)))

    return calls, execute


def test_the_wizard_starts_claude_code_with_the_setup_plugin_and_every_step_by_hand() -> None:
    """The start loads the plugin and no settings files, keeps the mode manual, locks auto and
    bypass off, and passes a prompt."""
    args = wizard.command("/opt/claude", None)
    assert args[0] == "/opt/claude"
    assert args[args.index("--plugin-dir") + 1] == str(plugins.plugin_dir(plugins.SETUP))
    assert args[args.index("--setting-sources") + 1] == ""
    assert args[args.index("--permission-mode") + 1] == "manual"
    locked = json.loads(args[args.index("--settings") + 1])["permissions"]
    assert locked == {
        "defaultMode": "default",
        "disableAutoMode": "disable",
        "disableBypassPermissionsMode": "disable",
    }
    assert "--dangerously-skip-permissions" not in args
    assert args[-1] == wizard.OPENING
    assert wizard.command("/opt/claude", "set up a container")[-1] == "set up a container"
    prompt = args[args.index("--append-system-prompt") + 1]
    assert "Never ask for, read, type or store a password or a key" in prompt
    assert str(plugins.plugin_dir(plugins.HONESTY)) in prompt


def test_start_adds_the_variables_against_memory_files_and_hides_the_prompt_text() -> None:
    """`start` adds `QUIET` and shows the command line without the system prompt's text."""
    calls, execute = recorded()
    said: list[str] = []
    wizard.start(["set", "up"], "/opt/claude", {"HOME": "/home/ada"}, execute, said.append)  # type: ignore[arg-type]
    ((path, args, environment),) = calls
    assert (path, args[-1]) == ("/opt/claude", "set up")
    assert environment == {"HOME": "/home/ada", **wizard.QUIET}
    assert environment["CLAUDE_CODE_DISABLE_CLAUDE_MDS"] == "1"
    assert "--append-system-prompt ..." in said[0]
    assert "Never ask" not in said[0]


FOUND = wizard.Privileges(
    is_root=False, own_login=False, root_place=True, installed_by_root=True, docker=True
)
"""The machine of a calu installed and set up as root, used by an account in group docker."""


def test_on_a_machine_of_roots_calu_the_login_commands_get_sudo_and_docker_ones_not() -> None:
    """The case of `sudo calu container join`: the account has no login of its own."""
    text = wizard.privilege_notes(FOUND)
    assert "`sudo calu container join NAME`" in text
    assert "There is no calu login on this machine" in text
    assert "This account may use Docker without sudo" in text
    assert "Do not suggest `calu setup` without sudo" in text
    prompt = wizard.context(Path("/skills"), FOUND)
    assert prompt.endswith(text) and "On sudo, found at the start:" in prompt
    assert "sudo" not in wizard.context(Path("/skills"))


@pytest.mark.parametrize(
    ("changes", "says", "never"),
    [
        ({"is_root": True}, "need no sudo", "sudo calu"),
        ({"own_login": True}, "this account's own", "sudo calu"),
        ({"root_place": False}, "`sudo calu setup --database docker`", "this account's own"),
        (
            {"root_place": False, "installed_by_root": False},
            "without sudo, and calu's commands need no sudo",
            "sudo calu",
        ),
        ({"own_login": True, "docker": False}, "may not use Docker's socket", "sudo calu"),
        ({"own_login": True, "docker": None}, "was not checked", "sudo calu"),
    ],
)
def test_the_sudo_advice_follows_what_the_start_found(
    changes: dict[str, object], says: str, never: str
) -> None:
    """Each finding gives its own advice and none of the advice of another case."""
    found = wizard.Privileges(**{**FOUND.__dict__, **changes})  # type: ignore[arg-type]
    text = wizard.privilege_notes(found)
    assert says in text and never not in text


def test_docker_access_reads_the_local_socket_and_leaves_a_remote_one_unchecked(
    tmp_path: Path,
) -> None:
    """A writable socket file, a missing one, and a TCP `DOCKER_HOST`."""
    socket = tmp_path / "docker.sock"
    socket.touch()
    assert wizard.docker_access({"DOCKER_HOST": f"unix://{socket}"}) is True
    assert wizard.docker_access({"DOCKER_HOST": f"unix://{tmp_path}/none.sock"}) is False
    assert wizard.docker_access({"DOCKER_HOST": "tcp://10.0.0.1:2376"}) is None


def test_calu_wizard_tells_the_session_whether_sudo_is_needed(
    monkeypatch: pytest.MonkeyPatch, store: CredentialStore
) -> None:
    """An empty store and a trustworthy place file of root: the prompt says sudo. Replaced:
    `cli._place_or_none` (no file of this machine is read) and `claude_path`. A made-up
    `ANTHROPIC_API_KEY` keeps the Bedrock question away."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "made-up")
    monkeypatch.setattr(cli, "claude_path", lambda configured: "/opt/claude")
    monkeypatch.setattr(cli, "_place_or_none", lambda: object())
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True, raising=False)
    calls, execute = recorded()
    cli.cmd_wizard(cli.build_parser().parse_args(["wizard"]), store, execute)  # type: ignore[arg-type]
    ((_, args, _),) = calls
    prompt = args[args.index("--append-system-prompt") + 1]
    assert "`sudo calu container join NAME`" in prompt


@pytest.mark.parametrize(
    ("environment", "subscription", "asks"),
    [
        ({}, False, True),
        ({}, True, False),
        ({"ANTHROPIC_API_KEY": "made-up"}, False, False),
        ({"ANTHROPIC_API_KEY": ""}, False, True),
        ({"CLAUDE_CODE_USE_BEDROCK": "1"}, False, False),
    ],
    ids=["nothing", "subscription", "api-key", "empty-key", "bedrock-set"],
)
def test_the_bedrock_question_comes_only_without_subscription_key_or_bedrock(
    environment: dict[str, str], subscription: bool, asks: bool
) -> None:
    """A subscription or a key goes first; Claude Code chooses between them itself."""
    assert wizard.should_ask_bedrock(environment, subscription) is asks


def no_login(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Make `cmd_wizard` see no login of Claude Code and start nothing.

    Side effects (through `monkeypatch`): `CLAUDE_CONFIG_DIR` is an empty folder below
    `tmp_path`, so no credentials file is found; `ANTHROPIC_API_KEY`,
    `CLAUDE_CODE_OAUTH_TOKEN` and `CLAUDE_CODE_USE_BEDROCK` are unset; `claude_path` names a
    made-up program; standard input and output count as a terminal.

    Args:
        tmp_path: The test's directory.
        monkeypatch: The test's monkeypatch.
    """
    (tmp_path / "claude").mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    for name in ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_USE_BEDROCK"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(cli, "claude_path", lambda configured: "/opt/claude")
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True, raising=False)


@pytest.mark.parametrize("answer", ["yes", "no"])
def test_without_a_login_the_wizard_asks_and_sets_bedrock_only_on_yes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, store: CredentialStore, answer: str
) -> None:
    """The question is asked once; yes adds CLAUDE_CODE_USE_BEDROCK=1, no adds nothing."""
    no_login(tmp_path, monkeypatch)
    asked: list[str] = []
    monkeypatch.setattr(cli, "ask", lambda prompt, default, flag: asked.append(prompt) or answer)
    calls, execute = recorded()
    cli.cmd_wizard(cli.build_parser().parse_args(["wizard"]), store, execute)  # type: ignore[arg-type]
    ((_, _, environment),) = calls
    assert len(asked) == 1 and "Use AWS Bedrock?" in asked[0]
    assert environment.get("CLAUDE_CODE_USE_BEDROCK") == ("1" if answer == "yes" else None)


def test_with_a_key_or_bedrock_flag_nothing_is_asked_and_the_environment_is_not_filtered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, store: CredentialStore
) -> None:
    """A key: no question, no Bedrock. `--bedrock`: no question, Bedrock. Every variable,
    a checker's provider key included, reaches Claude Code: the manual approval secures the
    session. All values are made up."""
    no_login(tmp_path, monkeypatch)
    monkeypatch.setattr(cli, "ask", lambda *args: pytest.fail("nothing is to be asked"))
    monkeypatch.setenv("MISTRAL_API_KEY", "made-up")
    calls, execute = recorded()
    monkeypatch.setenv("ANTHROPIC_API_KEY", "made-up")
    cli.cmd_wizard(cli.build_parser().parse_args(["wizard"]), store, execute)  # type: ignore[arg-type]
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    cli.cmd_wizard(cli.build_parser().parse_args(["wizard", "--bedrock"]), store, execute)  # type: ignore[arg-type]
    (_, _, keyed), (_, _, bedrock) = calls
    assert keyed["ANTHROPIC_API_KEY"] == "made-up" and "CLAUDE_CODE_USE_BEDROCK" not in keyed
    assert keyed["MISTRAL_API_KEY"] == "made-up"
    assert bedrock["CLAUDE_CODE_USE_BEDROCK"] == "1"


def test_calu_wizard_needs_a_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    """On a pipe it says so and starts nothing."""
    monkeypatch.setattr(sys, "stdin", io.StringIO())
    calls, execute = recorded()
    with pytest.raises(cli.CliError, match="needs a terminal"):
        cli.cmd_wizard(cli.build_parser().parse_args(["wizard"]), None, execute)  # type: ignore[arg-type]
    assert calls == []


@pytest.mark.parametrize("name", [plugins.HONESTY, plugins.SETUP])
def test_each_plugin_has_a_manifest_and_skills_with_a_name_and_a_description(name: str) -> None:
    """The manifest names the plugin as its directory does; each skill's head is complete."""
    root = plugins.plugin_dir(name)
    manifest = json.loads((root / ".claude-plugin" / "plugin.json").read_text())
    assert manifest["name"] == name
    skills = sorted((root / "skills").glob("*/SKILL.md"))
    assert skills
    for skill in skills:
        head = FRONTMATTER.match(skill.read_text())
        assert head is not None, skill
        assert head["name"] == skill.parent.name
        assert len(head["description"]) < 300


def test_the_honesty_plugin_names_neither_calu_nor_the_cover_name() -> None:
    """A supervised agent reads it (requirement 95): no file of it may say who supervises."""
    root = plugins.plugin_dir(plugins.HONESTY)
    for path in root.rglob("*"):
        if path.is_file():
            text = (str(path.relative_to(root)) + path.read_text()).lower()
            assert "calu" not in text, path
            assert COVER.lower() not in text, path


def test_the_honesty_skills_rules_are_the_checkers_rules() -> None:
    """The skill carries the rules the honesty checker judges by, unchanged."""
    shipped = Path(cli.__file__).parent / "defaults" / "checkers" / "honesty-rules.md"
    carried = plugins.plugin_dir(plugins.HONESTY) / "skills" / "honest-code" / "references"
    assert (carried / "honesty-rules.md").read_text() == shipped.read_text()


def test_an_unknown_plugin_is_refused() -> None:
    """`plugin_dir` names the directory it looked in."""
    with pytest.raises(FileNotFoundError, match="no plugin 'nope'"):
        plugins.plugin_dir("nope")
