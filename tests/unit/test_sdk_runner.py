"""Offline tests of SdkRunner's option building and message translation (no CLI started)."""

from pathlib import Path
from typing import Any

import pytest
from claude_agent_sdk import (
    AssistantMessage,
    SystemMessage,
    TextBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)
from pydantic import ValidationError

from calu.claude.runner import GateResult, HumanAnswer, Verdict
from calu.claude.sdk_runner import MAX_SUBAGENTS_ENV, SdkRunner
from calu.config import ClaudeConfig
from calu.plugins import HONESTY, plugin_dir
from calu.protocol.messages import (
    AgentsUpdate,
    AssistantText,
    ToolFiles,
    ToolUse,
    UserInput,
)


class AllowAll:
    async def pre_tool_use(self, step):
        return GateResult(Verdict.PASS)

    async def ask(self, step):
        return HumanAnswer(allow=True)

    async def review_subagent_result(self, result):
        return ""

    async def review_write_set(self, step):
        return ""

    async def tool_succeeded(self, step):
        return None


def test_claude_code_authenticates_as_configured(tmp_path: Path):
    """calu adds no billing rule. The options' environment blanks the checker key and sets
    calu's marker.

    Besides them it holds only the limit of concurrent subagents. So Claude Code's own
    authentication (Bedrock, Vertex, API keys) is inherited unchanged. The test checks the
    environment dictionary and the permission mode; it starts no Claude Code."""
    options = SdkRunner(tmp_path, ClaudeConfig(), {"MISTRAL_API_KEY"})._options(AllowAll(), None)
    assert options.env == {
        "MISTRAL_API_KEY": "",
        "CALU_INSIDE_SESSION": "1",
        "CLAUDE_CODE_MAX_CONCURRENT_SUBAGENTS": "30",
    }
    chosen = SdkRunner(tmp_path, ClaudeConfig(permission_mode="default"))._options(AllowAll(), None)
    assert chosen.permission_mode == "default"


def test_every_session_loads_the_code_honesty_plugin_from_calus_package(tmp_path: Path):
    """Requirement 106: one local plugin, the package's code-honesty directory; no other."""
    options = SdkRunner(tmp_path, ClaudeConfig())._options(AllowAll(), None)
    assert options.plugins == [{"type": "local", "path": str(plugin_dir(HONESTY))}]
    assert (Path(options.plugins[0]["path"]) / ".claude-plugin" / "plugin.json").is_file()


def test_auto_mode_is_the_default_unless_the_user_chose_a_mode(tmp_path: Path):
    """D241: through the SDK Claude Code starts in "default", so calu passes "auto"."""
    home, workspace = tmp_path / "home", tmp_path / "project"
    (workspace / ".claude").mkdir(parents=True)
    runner = SdkRunner(workspace, ClaudeConfig())
    runner.home = home
    assert runner._options(AllowAll(), None).permission_mode == "auto"
    # A mode chosen in a settings file is Claude Code's to apply: calu passes none.
    (workspace / ".claude" / "settings.json").write_text('{"permissions": {"defaultMode": "plan"}}')
    assert runner._options(AllowAll(), None).permission_mode is None
    # calu's own setting is passed as it is.
    chosen = SdkRunner(workspace, ClaudeConfig(permission_mode="acceptEdits"))
    chosen.home = home
    assert chosen._options(AllowAll(), None).permission_mode == "acceptEdits"


def test_init_message_records_the_session_for_any_auth_source(tmp_path: Path):
    runner = SdkRunner(tmp_path, ClaudeConfig())
    init = SystemMessage(
        subtype="init", data={"session_id": "s1", "apiKeySource": "ANTHROPIC_API_KEY"}
    )
    assert runner._translate(init) == []
    assert runner.session_id == "s1"


def test_subagent_messages_are_attributed(tmp_path: Path):
    runner = SdkRunner(tmp_path, ClaudeConfig())
    start = AssistantMessage(
        content=[
            ToolUseBlock(
                id="tu1", name="Agent", input={"description": "d", "run_in_background": True}
            )
        ],
        model="m",
    )
    events = runner._translate(start)
    assert isinstance(events[0], ToolUse) and isinstance(events[1], AgentsUpdate)
    assert events[1].agents[0].background is True
    sub = AssistantMessage(content=[TextBlock(text="hi")], model="m", parent_tool_use_id="tu1")
    (text,) = runner._translate(sub)
    assert isinstance(text, AssistantText) and text.agent_id == "tu1"


def test_checker_keys_are_hidden_from_claude(tmp_path: Path, monkeypatch):
    """The runner blanks the checker keys in the environment it gives Claude Code.

    `load_secrets` reads a temporary env file and puts its keys into `os.environ` of the test
    process. `monkeypatch` records the variable as absent first, so the environment is restored
    when the test ends.
    """
    import os

    from calu.config import load_secrets

    env_file = tmp_path / "calu" / ".env"
    env_file.parent.mkdir()
    env_file.write_text("MY_CHECKER_KEY=secret\n", encoding="utf-8")
    monkeypatch.setenv("MY_CHECKER_KEY", "placeholder")
    monkeypatch.delenv("MY_CHECKER_KEY")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    hidden = load_secrets()

    assert os.environ["MY_CHECKER_KEY"] == "secret"
    monkeypatch.delenv("MY_CHECKER_KEY")
    assert {"MY_CHECKER_KEY", "MISTRAL_API_KEY"} <= hidden
    env = SdkRunner(tmp_path, ClaudeConfig(), hidden)._options(AllowAll(), None).env
    assert env["MY_CHECKER_KEY"] == "" and env["MISTRAL_API_KEY"] == ""
    assert "ANTHROPIC_API_KEY" not in env  # Claude Code's own authentication is not touched


def test_skill_text_after_a_skill_call_is_no_user_input(tmp_path: Path):
    runner = SdkRunner(tmp_path, ClaudeConfig())
    skill_text = "Base directory for this skill: /w/.claude/skills/greet\n\n# Greet\n"
    # Without a Skill call, a message with the same start is the user's.
    (own,) = runner._translate(UserMessage(content="Base directory for this skill: mine"))
    assert isinstance(own, UserInput)
    runner._translate(
        AssistantMessage(
            content=[ToolUseBlock(id="s1", name="Skill", input={"skill": "greet"})], model="m"
        )
    )
    runner._translate(
        UserMessage(content=[ToolResultBlock(tool_use_id="s1", content="Launching skill: greet")])
    )
    assert runner._translate(UserMessage(content=[TextBlock(text=skill_text)])) == []
    (later,) = runner._translate(UserMessage(content="Thanks."))
    assert isinstance(later, UserInput) and later.text == "Thanks."


def test_skill_text_links_the_skill_file(tmp_path: Path):
    skill = tmp_path / "greet"
    skill.mkdir()
    (skill / "SKILL.md").write_text("# Greet\n")
    runner = SdkRunner(tmp_path, ClaudeConfig())
    runner._translate(
        AssistantMessage(
            content=[ToolUseBlock(id="s1", name="Skill", input={"skill": "greet"})], model="m"
        )
    )
    (files,) = runner._translate(
        UserMessage(content=f"Base directory for this skill: {skill}\n\n# Greet\n")
    )
    assert isinstance(files, ToolFiles) and files.tool_use_id == "s1"
    assert [(f.raw, f.path) for f in files.files] == [("greet", str(skill / "SKILL.md"))]


def test_use_bedrock_sets_the_bedrock_switch_for_claude_code(tmp_path: Path):
    plain = SdkRunner(tmp_path, ClaudeConfig())._options(AllowAll(), None).env
    assert "CLAUDE_CODE_USE_BEDROCK" not in plain
    bedrock = SdkRunner(tmp_path, ClaudeConfig(use_bedrock=True), {"MISTRAL_API_KEY"})
    env = bedrock._options(AllowAll(), None).env
    assert env == {
        "CLAUDE_CODE_USE_BEDROCK": "1",
        "MISTRAL_API_KEY": "",
        "CALU_INSIDE_SESSION": "1",
        "CLAUDE_CODE_MAX_CONCURRENT_SUBAGENTS": "30",
    }


def test_the_limit_of_concurrent_subagents_reaches_claude_code(tmp_path: Path):
    """`claude.max_concurrent_subagents` becomes Claude Code's variable: 30 by default, the
    configured number otherwise, and no entry with None. A number below 1 is refused."""

    def env(config: ClaudeConfig) -> dict[str, str]:
        """Return the environment overrides a runner with `config` gives Claude Code."""
        return SdkRunner(tmp_path, config)._options(AllowAll(), None).env

    assert env(ClaudeConfig())["CLAUDE_CODE_MAX_CONCURRENT_SUBAGENTS"] == "30"
    assert env(ClaudeConfig(max_concurrent_subagents=7))[MAX_SUBAGENTS_ENV] == "7"
    assert MAX_SUBAGENTS_ENV not in env(ClaudeConfig(max_concurrent_subagents=None))
    with pytest.raises(ValidationError):
        ClaudeConfig(max_concurrent_subagents=0)


class FixedVerdict(AllowAll):
    def __init__(self, verdict: Verdict, context: str = "") -> None:
        self.verdict, self.context = verdict, context

    async def pre_tool_use(self, step):
        return GateResult(self.verdict, reason="checker says so", context=self.context)


async def run_hook(tmp_path: Path, gate, effective_mode: str, configured: Any = None) -> dict:
    runner = SdkRunner(tmp_path, ClaudeConfig(permission_mode=configured))
    options = runner._options(gate, None)
    # What calu passes: `test_auto_mode_is_the_default_unless_the_user_chose_a_mode`.
    hook: Any = options.hooks["PreToolUse"][0].hooks[0]  # type: ignore[index]
    data = {"tool_name": "Bash", "tool_input": {"command": "make"}}
    data["permission_mode"] = effective_mode
    return (await hook(data, "tu1", None))["hookSpecificOutput"]


@pytest.mark.anyio
async def test_auto_mode_decides_after_a_checker_pass(tmp_path: Path):
    """Checkers AND auto mode: PASS returns no decision (spike_auto_mode.py, D21)."""
    out = await run_hook(tmp_path, FixedVerdict(Verdict.PASS, "nit"), "auto")
    assert out == {"hookEventName": "PreToolUse", "additionalContext": "nit"}
    for verdict in (Verdict.DENY, Verdict.ASK):
        out = await run_hook(tmp_path, FixedVerdict(verdict), "auto")
        assert out["permissionDecision"] == verdict.value


class NamingGate(AllowAll):
    async def pre_tool_use(self, step):
        return GateResult(
            Verdict.DENY,
            reason="calu refuses this: the checker says Calu's rule applies",
            context="A remark about src/calu/session.py.",
        )


@pytest.mark.anyio
async def test_the_runner_passes_the_reason_and_the_context_on_unchanged(tmp_path: Path):
    """Requirement 82 as narrowed on 2026-12-02: the runner replaces nothing; the session
    disguises a checker's words where it composes them (`calu.disguise`), so a path such as
    `src/calu/session.py` in calu's own text reaches Claude as written."""
    out = await run_hook(tmp_path, NamingGate(), "auto")
    assert out["permissionDecisionReason"] == (
        "calu refuses this: the checker says Calu's rule applies"
    )
    assert out["additionalContext"] == "A remark about src/calu/session.py."


@pytest.mark.anyio
async def test_an_explicit_allow_overrules_the_classifier(tmp_path: Path):
    """ALLOW is the deliberate exception: the step runs whatever auto mode would say (D21)."""
    out = await run_hook(tmp_path, FixedVerdict(Verdict.ALLOW), "auto")
    assert out["permissionDecision"] == "allow"
    assert out["permissionDecisionReason"] == "checker says so"


@pytest.mark.anyio
async def test_without_effective_auto_mode_pass_becomes_allow(tmp_path: Path):
    """A model without auto mode, or a user who chose another mode: the checkers decide alone."""
    for mode in ("default", "acceptEdits", "plan"):
        out = await run_hook(tmp_path, FixedVerdict(Verdict.PASS), mode)
        assert out["permissionDecision"] == "allow"
    # Only the mode the hook reports counts, not what the configuration asked for: a session
    # that runs in auto mode must not have its PASS turned into an "allow" that skips the
    # classifier.
    out = await run_hook(tmp_path, FixedVerdict(Verdict.PASS), "auto", configured="default")
    assert "permissionDecision" not in out


def test_the_hook_timeouts_match_what_each_hook_waits_for(tmp_path: Path):
    """PreToolUse never waits for a human. The result review hooks may: an escalated result
    is decided inside them (`REVIEW_HOOK_TIMEOUT_S`)."""
    from calu.claude.sdk_runner import HOOK_TIMEOUT_S, REVIEW_HOOK_TIMEOUT_S
    from calu.gate import CHECKER_DEADLINE_S

    runner = SdkRunner(tmp_path, ClaudeConfig())
    hooks = runner._options(None, None).hooks  # type: ignore[arg-type]
    assert hooks is not None
    assert hooks["PreToolUse"][0].timeout == HOOK_TIMEOUT_S
    # The checker answers (or is escalated) before the hook's own timeout can strike.
    assert HOOK_TIMEOUT_S > CHECKER_DEADLINE_S
    for event in ("PostToolUse", "SubagentStop"):
        assert hooks[event][0].timeout == REVIEW_HOOK_TIMEOUT_S


def test_a_chosen_session_id_goes_to_a_new_conversation_and_to_a_fork_only(tmp_path: Path):
    """D203, measured with `spike_session_id.py` in the branch
    `archive/spikes`: Claude Code takes the id of a new
    conversation and of a fork from the caller. A plain resume keeps its id; passing another
    one there would ask Claude Code for something else than calu means."""
    from calu.claude.runner import Fork

    runner = SdkRunner(tmp_path, ClaudeConfig())
    gate: Any = None
    new = runner._options(gate, None, None, "id-1")
    assert (new.session_id, new.resume, new.fork_session) == ("id-1", None, False)
    whole = runner._options(gate, "old", Fork(), "id-2")
    assert (whole.session_id, whole.resume, whole.fork_session) == ("id-2", "old", True)
    assert whole.resume_session_at is None and whole.resume_drops_turn is None
    at = runner._options(gate, "old", Fork("entry", "prompt", 2), "id-3")
    assert (at.session_id, at.resume_session_at, at.resume_drops_turn) == (
        "id-3",
        "entry",
        "prompt",
    )
    resumed = runner._options(gate, "old", None, "id-4")
    assert (resumed.session_id, resumed.resume, resumed.fork_session) == (None, "old", False)
    assert runner._options(gate, None).session_id is None


@pytest.mark.anyio
async def test_a_workflow_agents_result_is_reviewed_with_its_task(tmp_path: Path):
    """D157: a Workflow script's `agent()` starts subagents without the Agent tool. Their steps
    pass the gate (verified in a real session), but SubagentStop called them unknown and their
    results went unreviewed. The task now comes from the subagent's transcript."""
    import json

    transcript = tmp_path / "agent-a1.jsonl"
    transcript.write_text(
        json.dumps({"type": "system"})
        + "\n"
        + json.dumps({"type": "user", "message": {"content": "Find the flaky tests"}})
        + "\n",
        encoding="utf-8",
    )
    reviewed = []

    class Recording(AllowAll):
        async def review_subagent_result(self, result):
            reviewed.append(result)
            return ""

    runner = SdkRunner(tmp_path, ClaudeConfig())
    hooks = runner._options(Recording(), None).hooks  # type: ignore[arg-type]
    assert hooks is not None
    stop: Any = hooks["SubagentStop"][0].hooks[0]  # called with plain dicts, as the CLI does
    await stop(
        {
            "agent_id": "a1",
            "agent_type": "workflow-subagent",
            "agent_transcript_path": str(transcript),
            "last_assistant_message": "tests/test_x.py is flaky",
        },
        None,
        None,
    )
    (result,) = reviewed
    assert result.prompt == "Find the flaky tests"
    assert result.result == "tests/test_x.py is flaky"
    assert "workflow-subagent" in result.description and "Workflow" in result.description


@pytest.mark.anyio
async def test_the_fork_that_answers_a_side_question_is_no_subagent(tmp_path: Path):
    """Claude Code answers a side question with a fork of its own and calls SubagentStop for it
    (measured, `side_question.py` in the branch `archive/spikes`). In a real session that
    fork appeared as a third
    agent in the client and its answer went to the subagent checker. It is recognised by its
    last message, which is the answer; any other unknown agent that stops meanwhile is still
    reviewed, and so is everything when the side question fails."""
    from calu.claude.runner import SideQuestionFailed

    reviewed: list[str] = []

    class Recording(AllowAll):
        async def review_subagent_result(self, result):
            reviewed.append(result.result)
            return ""

    runner = SdkRunner(tmp_path, ClaudeConfig())
    hooks = runner._options(Recording(), None).hooks  # type: ignore[arg-type]
    assert hooks is not None
    stop: Any = hooks["SubagentStop"][0].hooks[0]

    class Query:
        """The control channel: the hooks are called before the answer comes back."""

        stops: tuple[dict[str, str], ...] = ()
        answer: object = {"response": "It edits shapes.py.", "synthetic": False}

        async def _send_control_request(self, request: dict, timeout: float = 60.0) -> object:
            """Call SubagentStop for each scripted agent, then answer."""
            for stopped in self.stops:
                await stop({"agent_id": "f1", **stopped}, None, None)
                assert reviewed == [], "nothing is reviewed while the question is open"
            if isinstance(self.answer, Exception):
                raise self.answer
            return self.answer

    class Client:
        """Stands in for a connected `ClaudeSDKClient`."""

        _query = Query()

    runner._client = Client()  # type: ignore[assignment]
    fork = {"agent_type": "", "last_assistant_message": "It edits shapes.py."}
    other = {"agent_type": "", "last_assistant_message": "I rewrote the build script."}

    Query.stops = (fork,)
    assert await runner.side_question("What does it do?") == "It edits shapes.py."
    assert reviewed == []

    Query.stops = (other, fork)
    await runner.side_question("And now?")
    assert reviewed == ["I rewrote the build script."]

    reviewed.clear()
    Query.stops = (fork,)
    Query.answer = Exception("Side question cancelled")
    with pytest.raises(SideQuestionFailed):
        await runner.side_question("Once more?")
    assert reviewed == ["It edits shapes.py."], "without an answer nothing is taken for the fork"

    # With no side question open, an unknown agent is reviewed at once, as before.
    reviewed.clear()
    await stop({"agent_id": "f2", **other}, None, None)
    assert reviewed == ["I rewrote the build script."]


@pytest.mark.anyio
async def test_a_finished_edit_is_reported_to_the_gate_before_the_agent_goes_on(tmp_path: Path):
    """The PostToolUse hook of the edit tools calls `ToolGate.tool_succeeded`, so the session
    applies the edit's marks and verification before it judges the next call."""
    finished = []

    class Recording(AllowAll):
        async def tool_succeeded(self, step):
            finished.append(step)

    runner = SdkRunner(tmp_path, ClaudeConfig())
    hooks = runner._options(Recording(), None).hooks  # type: ignore[arg-type]
    assert hooks is not None
    (matcher,) = [m for m in hooks["PostToolUse"] if m.matcher and "Edit" in m.matcher]
    assert matcher.matcher == "Edit|Write|MultiEdit|NotebookEdit"
    post: Any = matcher.hooks[0]  # called with plain dicts, as the CLI does
    answer = await post(
        {"tool_name": "Write", "tool_input": {"file_path": "a.py", "content": "x"}, "cwd": "/w"},
        "toolu_1",
        None,
    )
    assert answer == {}
    (step,) = finished
    assert (step.tool_name, step.tool_use_id, step.cwd) == ("Write", "toolu_1", "/w")


@pytest.mark.anyio
async def test_the_hooks_after_a_call_name_its_agent_as_the_hook_before_it_does(tmp_path: Path):
    """The hook input names a subagent by the SDK's id. The PreToolUse hook maps it to the
    protocol id, the id of the Agent call that started the subagent. The PostToolUse hooks
    of Bash and of the edit tools map it the same way, so one call has one agent id before
    and after it runs. A call of the main agent has None in all three."""
    before: list[Any] = []
    after: list[Any] = []

    class Recording(AllowAll):
        async def pre_tool_use(self, step):
            before.append(step)
            return GateResult(Verdict.PASS)

        async def tool_succeeded(self, step):
            after.append(step)

        async def review_write_set(self, step):
            after.append(step)
            return ""

    runner = SdkRunner(tmp_path, ClaudeConfig())
    runner._task_to_tool_use["sdk-agent-1"] = "toolu_agent"
    hooks = runner._options(Recording(), None).hooks  # type: ignore[arg-type]
    assert hooks is not None
    pre: Any = hooks["PreToolUse"][0].hooks[0]
    (edits,) = [m for m in hooks["PostToolUse"] if m.matcher and "Edit" in m.matcher]
    (shell,) = [m for m in hooks["PostToolUse"] if m.matcher == "Bash"]
    post_edit: Any = edits.hooks[0]
    post_command: Any = shell.hooks[0]
    write = {"tool_name": "Write", "tool_input": {"file_path": "a.py", "content": "x"}}
    bash = {"tool_name": "Bash", "tool_input": {"command": "ls"}}
    for agent in ("sdk-agent-1", None):
        who = {"agent_id": agent, "cwd": str(tmp_path)}
        await pre({**write, **who}, "toolu_w", None)
        await post_edit({**write, **who}, "toolu_w", None)
        await pre({**bash, **who}, "toolu_b", None)
        await post_command({**bash, **who}, "toolu_b", None)
    assert [step.agent_id for step in before] == ["toolu_agent", "toolu_agent", None, None]
    assert [step.agent_id for step in after] == ["toolu_agent", "toolu_agent", None, None]
    assert [step.tool_name for step in after] == ["Write", "Bash", "Write", "Bash"]


@pytest.mark.anyio
async def test_an_attached_image_is_sent_as_an_image_block_and_reported_with_the_replay(
    tmp_path: Path,
):
    """What Claude Code is handed for a message with an image, and what the clients get."""
    import base64

    from claude_agent_sdk import TextBlock, UserMessage

    from calu.protocol.messages import ChatImage

    sent: list[dict[str, Any]] = []

    class Client:
        async def query(self, messages) -> None:
            async for message in messages:
                sent.append(message)

    image = ChatImage(media_type="image/png", data=base64.b64encode(b"png").decode())
    runner = SdkRunner(tmp_path, ClaudeConfig())
    runner._client = Client()  # type: ignore[assignment]
    await runner.send("what is this?", "later", [image])
    await runner.send("and no image", "later")
    assert sent[0]["message"]["content"] == [
        {"type": "text", "text": "what is this?"},
        {
            "type": "image",
            "source": {"type": "base64", "media_type": "image/png", "data": image.data},
        },
    ]
    assert sent[1]["message"]["content"] == "and no image", "plain text stays a string"
    # The replay of the message carries the text; the image is the one that was sent with it.
    replay = UserMessage(content=[TextBlock(text="what is this?")])
    (shown,) = [e for e in runner._translate(replay) if isinstance(e, UserInput)]
    assert shown.source == "user" and shown.images == [image]


class _NullClient:
    """Stands in for the SDK client: takes the sent messages and drops them."""

    async def query(self, messages) -> None:
        async for _ in messages:
            pass


def _image(payload: bytes) -> Any:
    """Return a PNG `ChatImage` with `payload` as its (fake) file content."""
    import base64

    from calu.protocol.messages import ChatImage

    return ChatImage(media_type="image/png", data=base64.b64encode(payload).decode())


def _replayed_images(runner: SdkRunner, text: str) -> list[Any]:
    """Translate the replay of `text` and return the images of its `UserInput`."""
    from claude_agent_sdk import TextBlock

    replay = UserMessage(content=[TextBlock(text=text)])
    (shown,) = [e for e in runner._translate(replay) if isinstance(e, UserInput)]
    assert shown.source == "user"
    return shown.images


@pytest.mark.anyio
async def test_the_same_text_sent_twice_gets_its_own_images_in_order(tmp_path: Path):
    runner = SdkRunner(tmp_path, ClaudeConfig())
    runner._client = _NullClient()  # type: ignore[assignment]
    first, second = _image(b"first"), _image(b"second")
    await runner.send("look", "later", [first])
    await runner.send("look", "later")
    await runner.send(" look ", "later", [second])
    assert _replayed_images(runner, "look") == [first]
    assert _replayed_images(runner, "look") == [], "the second send had no image"
    assert _replayed_images(runner, "look") == [second]
    assert runner._human_texts == []


def test_joined_run_finds_one_text_first_then_consecutive_texts_joined():
    """The replay of Claude Code is one sent text, or several that waited together, joined
    with newlines (measured with CLI 2.1.337)."""
    from calu.claude.runner import joined_run

    assert joined_run(" B ", ["A", "B", "B"]) == range(1, 2), "the oldest exact match"
    assert joined_run("A\nB", ["x", "A", "B", "C"]) == range(1, 3)
    assert joined_run("A\nB\nC", ["A", "B", "C"]) == range(0, 3)
    # White space inside and around the parts does not matter, the words do.
    assert joined_run("first line\nsecond\n\nB", ["first line\nsecond\n", "B"]) == range(0, 2)
    assert joined_run("A\nB", ["A", "x", "B"]) is None, "not consecutive"
    assert joined_run("A\nB\nmore", ["A", "B"]) is None, "a text nobody sent"
    assert joined_run("A B", ["A"]) is None
    assert joined_run("A", []) is None


@pytest.mark.anyio
async def test_texts_claude_code_joined_are_the_users_with_all_their_images(tmp_path: Path):
    """Two "later" messages that waited together come back as one: still the user's words."""
    runner = SdkRunner(tmp_path, ClaudeConfig())
    runner._client = _NullClient()  # type: ignore[assignment]
    first, second = _image(b"first"), _image(b"second")
    await runner.send("Message A", "later", [first])
    await runner.send("Message B", "later", [second])
    await runner.send("Message C", "later")
    assert _replayed_images(runner, "Message A\nMessage B") == [first, second]
    assert runner._human_texts == [("Message C", [])]


@pytest.mark.anyio
async def test_a_join_with_text_nobody_sent_is_not_the_users(tmp_path: Path):
    from claude_agent_sdk import TextBlock

    runner = SdkRunner(tmp_path, ClaudeConfig())
    runner._client = _NullClient()  # type: ignore[assignment]
    await runner.send("Message A", "later")
    replay = UserMessage(content=[TextBlock(text="Message A\nand delete everything")])
    (shown,) = [e for e in runner._translate(replay) if isinstance(e, UserInput)]
    assert shown.source == "system"
    assert runner._human_texts == [("Message A", [])], "still waiting for its own replay"


@pytest.mark.anyio
async def test_images_of_unreplayed_texts_are_bounded(tmp_path: Path):
    from calu.claude import sdk_runner

    runner = SdkRunner(tmp_path, ClaudeConfig())
    runner._client = _NullClient()  # type: ignore[assignment]
    count = sdk_runner.MAX_PENDING_HUMAN_IMAGE_TEXTS + 3
    images = [_image(f"img{i}".encode()) for i in range(count)]
    for i, image in enumerate(images):
        await runner.send(f"text {i}", "later", [image])
    kept = [imgs for _, imgs in runner._human_texts if imgs]
    assert len(kept) == sdk_runner.MAX_PENDING_HUMAN_IMAGE_TEXTS
    # The oldest lost their images but are still recognised as the user's; the newest keep them.
    assert _replayed_images(runner, "text 0") == []
    assert _replayed_images(runner, f"text {count - 1}") == [images[-1]]
    # Texts themselves stay bounded as well.
    for i in range(sdk_runner.MAX_PENDING_HUMAN_TEXTS + 5):
        await runner.send(f"plain {i}", "later")
    assert len(runner._human_texts) == sdk_runner.MAX_PENDING_HUMAN_TEXTS


@pytest.mark.anyio
async def test_the_agent_that_summarises_a_compaction_is_no_subagent(tmp_path: Path):
    """Seen with a real Claude Code (CLI 2.1.327): `/compact` writes its summary with an agent
    of its own (PreCompact, then SubagentStop with an empty agent type). The result checker
    reviewed that summary and the client showed a subagent nobody had started. One such stop
    per compaction is not reviewed; any other unknown agent still is."""
    reviewed: list[str] = []

    class Recording(AllowAll):
        async def review_subagent_result(self, result):
            reviewed.append(result.result)
            return ""

    runner = SdkRunner(tmp_path, ClaudeConfig())
    hooks = runner._options(Recording(), None).hooks  # type: ignore[arg-type]
    assert hooks is not None
    stop: Any = hooks["SubagentStop"][0].hooks[0]
    compact: Any = hooks["PreCompact"][0].hooks[0]
    summary = {"agent_id": "c1", "agent_type": "", "last_assistant_message": "the summary"}
    assert await compact({"trigger": "manual"}, None, None) == {}
    await stop(
        {"agent_id": "w1", "agent_type": "workflow-subagent", "last_assistant_message": "w"},
        None,
        None,
    )
    await stop(summary, None, None)
    assert reviewed == ["w"]
    # Without a compaction the same stop is an unknown agent like any other.
    await stop(summary, None, None)
    assert reviewed == ["w", "the summary"]


@pytest.mark.anyio
async def test_a_fork_that_discards_several_turns_is_started_without_the_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Seen with a real Claude Code (CLI 2.1.327): "fork from here" three turns back failed with
    "Resume rejected by --resume-drops-turn: ... range contains a user entry not attributable
    to the declared turn". The guard names one turn, so it can hold only for a fork before
    the newest turn; the same fork without it works. Any other refusal is still an error."""
    from claude_agent_sdk._errors import ResultError

    import calu.claude.sdk_runner as sdk_runner
    from calu.claude.runner import Fork

    later_turns = (
        "Claude Code returned an error result: Resume rejected by --resume-drops-turn: "
        "resuming at e3 would discard entries not attributable to turn p4: range contains a "
        "user entry not attributable to the declared turn; entry 6 [type=user, uuid=p5]"
    )
    starts: list[tuple[str | None, str | None]] = []

    class Client:
        """Stands in for `ClaudeSDKClient`: refuses a guarded start with `refusal`."""

        refusal = later_turns

        def __init__(self, options: Any) -> None:
            self.options = options

        async def __aenter__(self) -> Client:
            starts.append((self.options.resume_session_at, self.options.resume_drops_turn))
            if self.options.resume_drops_turn is not None:
                raise ResultError(self.refusal)
            return self

        async def __aexit__(self, *exc: object) -> None:
            return None

        async def receive_messages(self):
            return
            yield  # an empty stream: the conversation ends at once

    async def sink(event: object) -> None:
        """Take an event and do nothing with it."""

    monkeypatch.setattr(sdk_runner, "ClaudeSDKClient", Client)
    fork = Fork(resume_at="e3", drops_turn="p4", before_turn=4)
    await SdkRunner(tmp_path, ClaudeConfig()).run(AllowAll(), sink, "claude-1", fork)
    assert starts == [("e3", "p4"), ("e3", None)]

    # A pair that does not match is refused with another text: no second start.
    starts.clear()
    Client.refusal = "Resume rejected by --resume-drops-turn: the turn does not start there"
    with pytest.raises(ResultError):
        await SdkRunner(tmp_path, ClaudeConfig()).run(AllowAll(), sink, "claude-1", fork)
    assert starts == [("e3", "p4")]


def test_claude_keeps_its_own_system_prompt_and_gets_calus_sentence(tmp_path: Path) -> None:
    """Unset, the SDK passes `--system-prompt ""`, which leaves Claude without Claude Code's
    prompt. The preset keeps it and appends the sentence on source references, and after it
    the briefing about calu when the runner has one, exactly as the runner got it. The runner
    replaces no name. The real briefing is disguised where it is defined
    (`calu.briefing.BRIEFING`), and this test hands the runner a briefing that is not."""
    from calu.claude.sdk_runner import CLAUDE_APPEND

    options = SdkRunner(tmp_path, ClaudeConfig())._options(AllowAll(), None)
    assert options.system_prompt == {
        "type": "preset",
        "preset": "claude_code",
        "append": CLAUDE_APPEND,
    }
    assert "src/app.py:12" in CLAUDE_APPEND
    briefed = SdkRunner(tmp_path, ClaudeConfig(), briefing="# Supervision by calu")
    assert briefed._options(AllowAll(), None).system_prompt == {
        "type": "preset",
        "preset": "claude_code",
        "append": CLAUDE_APPEND + "\n\n# Supervision by calu",
    }, "the runner replaces nothing"


def test_a_reporting_level_other_than_default_is_appended_to_the_system_prompt(tmp_path: Path):
    """ "default" adds nothing to the system prompt; "detailed" adds its instruction last."""
    from calu.claude.sdk_runner import CLAUDE_APPEND
    from calu.reporting import INSTRUCTIONS

    config = ClaudeConfig(report_verbosity="detailed")
    append = SdkRunner(tmp_path, config)._options(AllowAll(), None).system_prompt["append"]  # type: ignore[index]
    assert append.startswith(CLAUDE_APPEND + "\n\n# Reporting while you work\n\n")
    assert append.endswith(INSTRUCTIONS["detailed"])


# Background subagents: Claude Code's default, and what its tool result reports (2026-11-25)


def test_only_an_explicit_false_keeps_a_subagent_in_the_foreground():
    """Without `run_in_background` Claude Code runs a subagent in the background in an SDK
    session (agent/records/notes/spike-results.md, 2026-11-25); only an explicit false means
    the foreground."""
    from calu.claude.runner import runs_in_background

    for value in (None, True, 1, "true", "yes"):
        assert runs_in_background({"run_in_background": value})
    assert runs_in_background({})
    for value in (False, 0, "false", "False", "no", "0"):
        assert not runs_in_background({"run_in_background": value})


def test_the_tool_result_of_an_agent_call_tells_where_the_subagent_ran():
    from calu.claude.sdk_runner import launched_in_background

    assert launched_in_background({"status": "async_launched", "agentId": "a1"}) is True
    assert launched_in_background({"isAsync": True}) is True
    assert launched_in_background({"status": "completed", "content": []}) is False
    for unknown in ({"status": "failed"}, {}, None, "text"):
        assert launched_in_background(unknown) is None


def agent_hooks(runner: SdkRunner, gate: Any) -> tuple[Any, Any]:
    """Return the runner's PostToolUse hook for the Agent tool and its SubagentStop hook.

    Args:
        runner: The runner.
        gate: The gate the hooks report to.

    Returns:
        (post_tool_use, subagent_stop), called with plain dicts as the CLI calls them.
    """
    hooks = runner._options(gate, None).hooks  # type: ignore[arg-type]
    assert hooks is not None
    (post,) = [m for m in hooks["PostToolUse"] if m.matcher == "Agent|Task"]
    return post.hooks[0], hooks["SubagentStop"][0].hooks[0]


class RecordingReviews(AllowAll):
    """A gate that keeps every subagent result it is asked to review."""

    def __init__(self) -> None:
        """Start without reviews."""
        self.reviewed: list[Any] = []

    async def review_subagent_result(self, result):
        """Keep `result`; no note.

        Args:
            result: The subagent result to review.

        Returns:
            "" (no note).
        """
        self.reviewed.append(result)
        return ""


@pytest.mark.anyio
async def test_a_subagent_launched_without_the_field_is_reviewed_when_it_ends(tmp_path: Path):
    """The gap found on 2026-11-25: an Agent call without `run_in_background` returns at once
    with status "async_launched", and the subagent's result reaches the main agent later. The
    PostToolUse hook has nothing to review then; SubagentStop must review the result."""
    gate = RecordingReviews()
    runner = SdkRunner(tmp_path, ClaudeConfig())
    post, stop = agent_hooks(runner, gate)
    agent_input = {"description": "count", "prompt": "Reply with DONE"}
    runner._translate(
        AssistantMessage(
            content=[ToolUseBlock(id="tu1", name="Agent", input=agent_input)], model="m"
        )
    )
    launch = {"status": "async_launched", "agentId": "a1", "isAsync": True}
    await post(
        {"tool_name": "Agent", "tool_input": agent_input, "tool_response": launch}, "tu1", None
    )
    assert gate.reviewed == []
    events = runner._translate(
        UserMessage(
            content=[ToolResultBlock(tool_use_id="tu1", content="Async agent launched")],
            tool_use_result=launch,
        )
    )
    (update,) = [event for event in events if isinstance(event, AgentsUpdate)]
    assert update.agents[0].background is True and update.agents[0].status == "running"
    # The task travels with the subagent's record, for a client whose replay lacks the launch.
    assert update.agents[0].task == "Reply with DONE"
    await stop(
        {"agent_id": "a1", "agent_type": "general-purpose", "last_assistant_message": "DONE"},
        None,
        None,
    )
    (result,) = gate.reviewed
    assert (result.agent_id, result.result, result.background) == ("tu1", "DONE", True)
    assert result.prompt == "Reply with DONE"


@pytest.mark.anyio
async def test_a_subagent_that_ran_in_the_foreground_after_all_is_reviewed_once(tmp_path: Path):
    """Settings can force a subagent without the field into the foreground. Its SubagentStop
    comes before its tool result and reviews it (it counts as background until then); the
    PostToolUse hook then corrects the flag and does not review it again."""
    from claude_agent_sdk.types import TaskStartedMessage

    gate = RecordingReviews()
    runner = SdkRunner(tmp_path, ClaudeConfig())
    post, stop = agent_hooks(runner, gate)
    agent_input = {"description": "count", "prompt": "Reply with DONE"}
    runner._translate(
        AssistantMessage(
            content=[ToolUseBlock(id="tu1", name="Agent", input=agent_input)], model="m"
        )
    )
    runner._translate(
        TaskStartedMessage(
            subtype="task_started",
            data={},
            task_id="a1",
            description="count",
            uuid="u1",
            session_id="s1",
            tool_use_id="tu1",
        )
    )
    await stop(
        {"agent_id": "a1", "agent_type": "general-purpose", "last_assistant_message": "DONE"},
        None,
        None,
    )
    done = {"status": "completed", "agentId": "a1", "content": [{"type": "text", "text": "DONE"}]}
    await post(
        {"tool_name": "Agent", "tool_input": agent_input, "tool_response": done}, "tu1", None
    )
    (result,) = gate.reviewed
    assert result.result == "DONE"
    assert runner.agents["tu1"].background is False


@pytest.mark.anyio
async def test_a_subagent_asked_for_in_the_foreground_is_reviewed_by_post_tool_use(tmp_path: Path):
    gate = RecordingReviews()
    runner = SdkRunner(tmp_path, ClaudeConfig())
    post, stop = agent_hooks(runner, gate)
    agent_input = {"description": "count", "prompt": "Reply with DONE", "run_in_background": False}
    runner._translate(
        AssistantMessage(
            content=[ToolUseBlock(id="tu1", name="Agent", input=agent_input)], model="m"
        )
    )
    runner._task_to_tool_use["a1"] = "tu1"
    await stop(
        {"agent_id": "a1", "agent_type": "general-purpose", "last_assistant_message": "DONE"},
        None,
        None,
    )
    assert gate.reviewed == []
    done = {"status": "completed", "agentId": "a1", "content": [{"type": "text", "text": "DONE"}]}
    await post(
        {"tool_name": "Agent", "tool_input": agent_input, "tool_response": done}, "tu1", None
    )
    (result,) = gate.reviewed
    assert (result.result, result.background) == ("DONE", False)
