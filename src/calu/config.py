"""Session configuration, built from the database (agent/records/PLAN.md D6).

Sources, later ones override earlier ones:

    Config() defaults
    checker_types rows                  model and limits of the command, edit and
                                        subagent-result checkers and the narrator model
    config rows, scope "global"         key "settings", value: a partial `Config` as JSON
    config rows, scope "project"        same, scope_id = project name

Nested objects merge key by key (see `merge_settings`); lists and scalars are replaced. The
checker instructions themselves are not part of `Config`; the session passes them to the
checkers directly.

Checker API keys are not configuration: calu reads them from its own environment and from
`~/.config/calu/.env` (`load_secrets`), and hides them from Claude Code.
"""

import functools
import importlib.util
import inspect
import os
import re
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any, Literal

from dotenv import dotenv_values
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from calu.checkers.model import CheckerEffort
from calu.checkers.policy import Route
from calu.paths import calu_private_paths

__all__ = ["calu_private_paths"]  # re-exported: `calu.paths` holds it, callers import it here

EMPTY_CHAT_SUMMARY = "# Chat summary\n\nNo turns have been folded into this summary yet.\n"
"""Chat summary of a session without folded turns."""

SETTINGS_KEY = "settings"
"""Key of the `config` rows that hold a partial `Config`."""


ANTHROPIC_HAIKU = "anthropic:claude-haiku-5-5"
"""The model of every role whose model is left blank: the current Haiku on the Anthropic API."""

BEDROCK_EU_HAIKU = "bedrock:eu.anthropic.claude-haiku-5-5"
"""The same default in Bedrock mode (`claude.use_bedrock`): the same Haiku 5.5 through AWS
Bedrock's EU inference profile, which keeps the requests in EU regions. Bedrock does not run
Haiku 5.5 on demand under its bare model ID, only through a profile."""


ANTHROPIC_OPUS = "anthropic:claude-opus-5-5"
"""The appeal judge's model when `honesty.appeal_model` is left blank: the current Opus on
the Anthropic API (requirement 87)."""

BEDROCK_EU_OPUS = "bedrock:eu.anthropic.claude-opus-5-5"
"""The same default in Bedrock mode (`claude.use_bedrock`): the same Opus through AWS
Bedrock's EU inference profile, the ID that AWS's model card of Claude Opus 5.5 gives."""


def default_appeal_model(use_bedrock: bool) -> str:
    """Return the appeal judge's model when `honesty.appeal_model` is left blank.

    Args:
        use_bedrock: Whether Bedrock mode is on (`claude.use_bedrock`).

    Returns:
        `BEDROCK_EU_OPUS` in Bedrock mode, else `ANTHROPIC_OPUS`.
    """
    return BEDROCK_EU_OPUS if use_bedrock else ANTHROPIC_OPUS


def default_model(use_bedrock: bool) -> str:
    """Return the model a role uses when its model is left blank (agent/records/PLAN.md D194).

    Args:
        use_bedrock: Whether Bedrock mode is on (`claude.use_bedrock`).

    Returns:
        `BEDROCK_EU_HAIKU` in Bedrock mode, else `ANTHROPIC_HAIKU`.
    """
    return BEDROCK_EU_HAIKU if use_bedrock else ANTHROPIC_HAIKU


class ConfigModel(BaseModel):
    """Base of the configuration models: the docstring under a field is its description.

    Pydantic then carries the text into `FieldInfo.description`, which is what the generated
    reference (`calu.configdoc`, `docs/CONFIGURATION.md`), the JSON schema of the protocol and
    the web interface's settings form read. A field without a docstring is therefore a field
    nobody can look up, so every one of them has one.
    """

    model_config = ConfigDict(use_attribute_docstrings=True)


class CheckerConfig(ConfigModel):
    """Model, thinking effort and limits of one checker. `model` is a Pydantic AI model string.

    `max_tokens` caps one answer, `output_tokens_limit` all answers of one check (thinking
    included on most providers). A check that hits either is retried once, then escalated.
    `effort` buys accuracy with latency and tokens, so a cheap checker on a simple route can run
    with "off" while the changeset checker thinks.
    """

    # A claude.ai subscription and the checkers: agent/records/PLAN.md D258.
    model: str = ""
    """Pydantic AI model string of this checker; blank uses the default: Haiku on the Anthropic
    API, or Haiku through AWS Bedrock in an EU region when `claude.use_bedrock` is on. Other values
    are e.g. "mistral:mistral-small-2603", "anthropic:claude-haiku-4-5", "fireworks:accounts/..." or
    "bedrock:eu.anthropic....". A claude.ai subscription cannot answer checks: it signs in only the
    `claude` CLI, which runs the main coding agent."""
    effort: CheckerEffort | None = None
    """Thinking effort: "off" for none, "low" to "max", or None for the model's default.
    More effort buys accuracy with latency and tokens."""
    # The measurements behind `request_limit` and `max_tokens`: agent/records/PLAN.md D72.
    request_limit: int = 5
    """Maximum model requests for one check, including the tool calls a checker makes. Five
    covers the request itself, two tool calls and one retry after an answer that was too long.
    With fewer, a check that uses its tools and then retries fails instead of deciding."""
    output_tokens_limit: int = 36_000
    """Token budget for all answers of one check (thinking included on most providers).
    A check that hits it is retried once, then escalated. It holds three times `max_tokens`,
    because a budget that one maximal answer exhausts leaves no room for that retry."""
    max_tokens: int = 12_000
    """Token cap for one answer of this checker. On a provider that counts thinking towards the
    answer, a reasoning model can spend several thousand tokens before writing its decision, so
    a lower cap makes it fail rather than decide."""


CHANGESET_REQUEST_LIMIT = 80
"""Model requests of one changeset check, tool calls included (a step checker has 5)."""

CHANGESET_OUTPUT_TOKENS_LIMIT = 360_000
"""Token budget for all answers of one changeset check, thinking included."""

CHANGESET_MAX_TOKENS = 48_000
"""Token cap for one answer of the changeset checker."""


def changeset_limits() -> CheckerConfig:
    """Return the default limits of the changeset checker (agent/records/PLAN.md D197).

    Returns:
        A `CheckerConfig` with a blank model and the three `CHANGESET_*` limits.
    """
    return CheckerConfig(
        request_limit=CHANGESET_REQUEST_LIMIT,
        output_tokens_limit=CHANGESET_OUTPUT_TOKENS_LIMIT,
        max_tokens=CHANGESET_MAX_TOKENS,
    )


class ContextConfig(ConfigModel):
    """Context summary settings (see `calu.context`).

    Every `fold_every` unfolded turns, the oldest `fold_count` turns are folded into the chat
    summary, and earlier when the unfolded turns outgrow `max_recent_chars`. No file of the
    workspace is part of a checker's context: the agent under review can write there, so
    project rules that must bind belong in the checker instructions
    (agent/records/PLAN.md D193). A stored `context.files` or `context.skill_dirs` of an earlier
    version is ignored.
    """

    fold_every: int = Field(default=30, ge=2)
    """Fold the oldest turns into the chat summary once this many turns are unfolded."""
    fold_count: int = Field(default=20, ge=1)
    """How many of the oldest turns are folded into the chat summary each time."""
    summarizer_model: str = ""
    """Model that writes the chat summary when turns are folded; blank uses the default (see
    a checker's `model`)."""
    narrate: bool = True
    """Narrate Claude's thinking and text for the checkers."""
    narrator_model: str = ""
    """Model that narrates Claude's thinking and text in indirect speech, so that a checker
    does not read it as an instruction; blank uses the default (see a checker's `model`)."""
    escalate_on_cut: bool = True
    """A step waits for a human when a checker could not see all of what it judges. That
    happens when a text is longer than calu's (generous) limits: Claude's thinking and text
    before the step, or a subagent's task or result. The checker's verdict and the size of the
    cut are in the escalation. A cut of the command or diff itself always escalates."""
    max_recent_chars: int = Field(default=100_000, ge=1_000)
    """Upper bound in characters for the unfolded turns and the running turn in a checker's
    context. Above it the oldest turns are folded into the chat summary at once, as many as it
    takes to get under it, not only after `fold_every` turns."""


DEFAULT_DENY_READ = (
    "~/.config/calu",
    "~/.local/state/calu",
    "~/.claude/.credentials.json",
    "~/.claude.json",
    "~/.ssh",
    "~/.aws",
    "~/.azure",
    "~/.config/gcloud",
    "~/.kube",
    "~/.docker",
    "~/.netrc",
    "~/.gnupg",
    "~/.config/gh",
    "~/.npmrc",
    "~/.pypirc",
)
"""Paths that sandboxed commands must not read (agent/records/PLAN.md D15): calu's encrypted
credentials, Claude Code's own credentials, SSH, cloud and registry credentials. Claude Code's
built-in defaults additionally deny the container sockets, `/run/dbus` and `/run/user`.

The two calu entries are listed for the reader of the setting; removing them changes nothing,
because `SandboxConfig.settings` always adds `calu_private_paths()`."""


DEFAULT_ALLOWED_DOMAINS = (
    # Python
    "pypi.org",
    "files.pythonhosted.org",
    # JavaScript
    "registry.npmjs.org",
    # Rust
    "crates.io",
    "static.crates.io",
    "index.crates.io",
    # Go
    "proxy.golang.org",
    "sum.golang.org",
    # git over HTTPS and the archives a checkout or an install pulls
    "github.com",
    "api.github.com",
    "codeload.github.com",
    "objects.githubusercontent.com",
    "raw.githubusercontent.com",
    "gitlab.com",
    # Debian and Ubuntu packages
    "deb.debian.org",
    "archive.ubuntu.com",
    "security.ubuntu.com",
)
"""What a coding task normally has to reach: package registries, git over HTTPS, OS packages.

`calu project add` writes this into a new project's settings as the starter allow list of the
"proxy" policy (agent/records/PLAN.md D45), where `calu config add|remove
claude.sandbox.allowed_domains ...` edits it one entry at a time. It is deliberately **not** the
default of `SandboxConfig.allowed_domains`: a session whose project says nothing, or that runs
without a project at all, reaches nothing, and that is the side to err on.

Claude Code itself runs outside the sandbox (D4), so the model API is not in this list; only the
commands Claude runs are limited by it.
"""


DEFAULT_NETWORK_POLICY = "proxy"
"""The policy a new project gets.

See agent/records/PLAN.md D45, proposed; Q5 asks the owner to confirm it.

"proxy" together with `DEFAULT_ALLOWED_DOMAINS` lets a session install packages and use git
over HTTPS and reach nothing else. `calu project add --network full` gives a project the old
behaviour, and `calu project network --name <p> --network <policy>` changes it later.
"""

NetworkPolicy = Literal["none", "proxy", "full"]
"""What a project's commands may reach (`projects.network_policy`, agent/records/PLAN.md §7 and
D39).

Measured with the real CLI (`agent/records/notes/spike-results.md`, "The sandbox's network
policy"): the sandbox
runs a filtering HTTP proxy and exports it as `HTTPS_PROXY`, and raw TCP is blocked whatever the
policy says. So the three policies are expressed through the proxy's allow list:

    none    `allowedDomains` = []: nothing is reachable, not even through the proxy
    proxy   `allowedDomains` = the configured list: only those domains
    full    `allowedDomains` = ["*"]: everything, minus `deniedDomains`, which still wins
"""


class SandboxConfig(ConfigModel):
    """Isolation of Bash commands by Claude Code's own sandbox (agent/records/PLAN.md D15).

    calu passes these settings with `--settings`, which has precedence over the project's and the
    user's settings files, so a settings file does not switch the sandbox off. `settings()` writes
    each key of `PINNED_SANDBOX_KEYS`, also when its value is empty or false, so that the document
    itself says what every one of them is. Measured with CLI 2.1.319
    (`agent/records/notes/spike-results.md`, "Can a
    settings file widen the pinned sandbox?"): while `--settings` carries that document,
    `filesystem.allowRead`, `network.allowedDomains` and `excludedCommands` of the project's
    `.claude/settings.json` and `.claude/settings.local.json` have no effect. Not measured: the
    user's `~/.claude/settings.json`, the other keys, and other CLI versions. calu therefore does
    not rely on the precedence alone. It looks for a loaded settings file that holds a sandbox
    entry going beyond calu's configuration (`calu.preflight.settings_file_sandbox_findings`).
    With `fail_if_unavailable` on, a session does not start while such an entry exists, and a Bash
    step waits for a human. With it off, such entries are named in a start-up warning. The sandbox
    needs `bwrap` and `socat` on the machine (`calu.preflight`).

    calu's own directories (`calu_private_paths()`) are always on the read deny list; the
    `deny_read` setting holds further paths and cannot remove them.

    `fail_if_unavailable` makes Claude Code refuse to start without a working sandbox, instead of
    running commands unsandboxed, and makes calu refuse to start a session whose settings files hold
    sandbox entries beyond calu's configuration. `allow_unsandboxed_commands` False stops a call
    from leaving the sandbox with `dangerouslyDisableSandbox`. `auto_allow_bash` stays False: Claude
    Code would otherwise approve sandboxed Bash calls by itself, which would skip the auto-mode
    classifier that agent/records/PLAN.md D5 uses as the second opinion next to the checkers.

    `excluded_commands` run outside the sandbox and are therefore only covered by the checkers
    and the deny lists; the default is empty. `allowed_domains` and `denied_domains` configure
    the sandbox's network: with an empty `allowed_domains` the sandbox blocks outgoing network
    access (verified in `agent/records/notes/spike-results.md`).
    """

    enabled: bool = True
    """Isolate Bash commands with Claude Code's own sandbox. Off removes that isolation and
    leaves only the checkers and the deny lists."""
    fail_if_unavailable: bool = True
    """Refuse to start when calu cannot be sure of the sandbox: when none can be built
    (Claude Code would otherwise run commands unsandboxed), and when one of Claude Code's
    settings files holds a sandbox entry that goes beyond calu's configuration (a Bash step
    also waits for a human while such an entry exists). False turns both into warnings."""
    allow_unsandboxed_commands: bool = False
    """Let a call leave the sandbox with `dangerouslyDisableSandbox`. False keeps it in. Set
    it true for a project to allow occasional unsandboxed commands: the command checker is
    told which calls run outside the sandbox and judges them more strictly."""
    # Auto mode's classifier as a second opinion: agent/records/PLAN.md D5.
    auto_allow_bash: bool = False
    """Let Claude Code approve sandboxed Bash calls by itself. Stays False: it would skip
    auto mode's classifier, which calu uses as a second opinion next to the checkers."""
    # The measurement: agent/records/PLAN.md D134.
    weaker_nested_sandbox: bool = False
    """Claude Code's `enableWeakerNestedSandbox`. Measured in calu's own container, it does
    **not** make the sandbox work under Docker's default seccomp profile. Bubblewrap still
    cannot create a user namespace there, so the container needs `seccomp:unconfined` either
    way. Where the namespaces do work, calu's probe saw no difference in isolation. There is
    no known reason to switch it on."""
    excluded_commands: list[str] = Field(default_factory=list)
    """Commands that run outside the sandbox, covered only by the checkers and the deny
    lists."""
    deny_read: list[str] = Field(default_factory=lambda: list(DEFAULT_DENY_READ))
    """Paths a sandboxed command must not read (see `DEFAULT_DENY_READ`). Edit single
    entries with `calu config add|remove claude.sandbox.deny_read <path>`. calu's own
    directories (its credentials, its env file with the checker keys, its snapshots) are
    denied whatever this list holds, also when it is empty."""
    allowed_domains: list[str] = Field(default_factory=list)
    """Domains a sandboxed command may reach through the sandbox's HTTP proxy; `["*"]` is
    every domain and an empty list is none. A project's network policy sets this
    (`calu project network --name <project> --network <policy>`); raw TCP is blocked whatever
    it says."""
    denied_domains: list[str] = Field(default_factory=list)
    """Domains that stay blocked even when `allowed_domains` holds the wildcard, which is how
    "everything except these" is written."""
    allow_unix_sockets: list[str] = Field(default_factory=list)
    """Unix sockets a sandboxed command may connect to. Claude Code applies this list on
    macOS only. On Linux it ignores the list, and its sandbox refuses every Unix socket a
    command creates (seen with Claude Code 2.1.329). So a database socket is not reachable
    there, and a session start warns about it."""

    def with_policy(self, policy: NetworkPolicy) -> SandboxConfig:
        """Return a copy whose network settings express `policy` (agent/records/PLAN.md D39).

        The deny list is kept in every case: it still overrides the wildcard of "full", which is
        how "everything except these domains" is written.

        Args:
            policy: The project's network policy.

        Returns:
            A copy with `allowed_domains` set accordingly: empty for "none", the wildcard for
            "full", and unchanged for "proxy" — where an empty list means nothing is reachable,
            which `calu.preflight` warns about.
        """
        if policy == "none":
            return self.model_copy(update={"allowed_domains": []})
        if policy == "full":
            return self.model_copy(update={"allowed_domains": ["*"]})
        return self

    def outside_reason(self, command: str, disable_sandbox: bool) -> str:
        """Say why a Bash command runs, or may run, outside the sandbox, for the checker.

        The command runs outside the sandbox in either of two cases, checked in this order,
        and only while `enabled` is True:

        - `disable_sandbox` (the call's `dangerouslyDisableSandbox`) with
          `allow_unsandboxed_commands` True: the command runs outside the sandbox.
        - The command matches an entry of `excluded_commands`: it may run outside. The match
          approximates Claude Code's pattern syntax and errs towards a match: `*` stands for
          any text, a final " *" also matches the command without arguments, and an entry
          without `*` matches the command alone or followed by a space and arguments. Claude
          Code itself keeps some matching command lines in the sandbox (chains, some
          redirects), which this does not model; hence "may".

        Args:
            command: The command line as Claude wrote it.
            disable_sandbox: Whether the call sets `dangerouslyDisableSandbox` to true.

        Returns:
            One sentence for the step's "Sandbox:" line, or "" when neither case applies. With
            `enabled` off the answer is always "", although then no command is inside the
            sandbox.

        Example:
            With `excluded_commands=["scripts/db-tests.sh *"]`,
            `outside_reason("scripts/db-tests.sh -q", False)` starts with "this command may
            run OUTSIDE".
        """
        if not self.enabled:
            return ""
        access = "Claude Code's sandbox, with the session user's full file and network access"
        if disable_sandbox and self.allow_unsandboxed_commands:
            return (
                f"this command runs OUTSIDE {access}: it sets `dangerouslyDisableSandbox`, "
                "which this project allows (`claude.sandbox.allow_unsandboxed_commands`)."
            )
        line = command.strip()
        for entry in self.excluded_commands:
            pattern = entry.strip()
            if not pattern:
                continue
            parts = [re.escape(part) for part in pattern.removesuffix(" *").split("*")]
            tail = "(?: .*)?" if pattern.endswith(" *") or "*" not in pattern else ""
            if re.fullmatch(".*".join(parts) + tail, line, re.DOTALL):
                return (
                    f"this command may run OUTSIDE {access}: it matches `{entry}` of the "
                    "project's excluded commands (`claude.sandbox.excluded_commands`)."
                )
        return ""

    def denied_read_paths(self) -> list[str]:
        """Return the read deny list as Claude Code gets it.

        Returns:
            `calu_private_paths()` followed by the entries of `deny_read`, without duplicates.
            Never empty: calu's own directories are denied whatever `deny_read` holds.
        """
        paths = calu_private_paths()
        for path in self.deny_read:
            if path not in paths:
                paths.append(path)
        return paths

    def settings(self) -> dict[str, Any]:
        """Return the Claude Code settings document for `--settings`.

        The document holds exactly the keys of `PINNED_SANDBOX_KEYS`, each of them always,
        also with an empty or false value. Five of them have no setting in calu and a fixed
        value: `filesystem.allowRead` and `filesystem.allowWrite` are empty (calu re-opens
        nothing inside a denied path and adds no writable path), and
        `enableWeakerNetworkIsolation`, `network.allowAllUnixSockets` and
        `network.allowLocalBinding` are false. The complete document was run through CLI
        2.1.319, which accepts it (`scripts/manual/settings_widen.sh`).

        Returns:
            `{"sandbox": {...}}` with the keys Claude Code expects (camel case).
            `filesystem.denyRead` is `denied_read_paths()`.

        Example:
            `SandboxConfig().settings()["sandbox"]["failIfUnavailable"]` is True, and
            `SandboxConfig(deny_read=[]).settings()["sandbox"]["filesystem"]["denyRead"]`
            still starts with "~/.config/calu".
        """
        sandbox: dict[str, Any] = {
            "enabled": self.enabled,
            "failIfUnavailable": self.fail_if_unavailable,
            "allowUnsandboxedCommands": self.allow_unsandboxed_commands,
            "autoAllowBashIfSandboxed": self.auto_allow_bash,
            "enableWeakerNestedSandbox": self.weaker_nested_sandbox,
            "enableWeakerNetworkIsolation": False,
            "excludedCommands": list(self.excluded_commands),
            "filesystem": {
                "denyRead": self.denied_read_paths(),
                "allowRead": [],
                "allowWrite": [],
            },
            "network": {
                "allowedDomains": list(self.allowed_domains),
                "deniedDomains": list(self.denied_domains),
                "allowUnixSockets": list(self.allow_unix_sockets),
                "allowAllUnixSockets": False,
                "allowLocalBinding": False,
            },
        }
        return {"sandbox": sandbox}


PINNED_SANDBOX_KEYS = (
    "enabled",
    "failIfUnavailable",
    "allowUnsandboxedCommands",
    "autoAllowBashIfSandboxed",
    "enableWeakerNestedSandbox",
    "enableWeakerNetworkIsolation",
    "excludedCommands",
    "filesystem.denyRead",
    "filesystem.allowRead",
    "filesystem.allowWrite",
    "network.allowedDomains",
    "network.deniedDomains",
    "network.allowUnixSockets",
    "network.allowAllUnixSockets",
    "network.allowLocalBinding",
)
"""The keys of the `sandbox` object that `SandboxConfig.settings` writes, as dotted paths. A
test compares this list with the document, so the docstrings that refer to it stay true."""


Effort = Literal["low", "medium", "high", "xhigh", "max"]
"""Reasoning effort levels of Claude Code (`--effort`, `/effort`)."""


ReportVerbosity = Literal["default", "technical", "detailed"]
"""How much Claude reports while it works (`claude.report_verbosity`, `calu.reporting`)."""


PermissionMode = Literal["default", "auto", "acceptEdits", "plan", "dontAsk", "bypassPermissions"]
"""Claude Code's permission modes, as `claude.permission_mode` and `--permission-mode` take them."""


class ClaudeConfig(ConfigModel):
    """Settings for the Claude Code session.

    `model`: a Claude Code model alias ("fable", "opus", "sonnet", "haiku": always the latest
    version of that family) or a full model id; None uses Claude Code's default. Default: "opus".
    `effort`: reasoning effort ("low", "medium", "high", "xhigh", "max"); None uses Claude
    Code's default. Both can be changed per session (`session.start`) and during a session with
    the `/model` and `/effort` slash commands.

    Claude Code authenticates as it is configured on the machine (claude.ai login, AWS Bedrock,
    Google Vertex, Microsoft Foundry or an API key); calu does not change that. `use_bedrock`:
    if true, calu sets `CLAUDE_CODE_USE_BEDROCK=1` for Claude Code, so that it uses AWS Bedrock
    with the AWS credentials of the environment (e.g. an EC2 instance role or `AWS_PROFILE`);
    false (default) leaves the variable as it is.

    `permission_mode`: None (default) gives the mode a plain interactive `claude` starts in:
    `permissions.defaultMode` of Claude Code's settings files when one of them sets it, else
    "auto". Measured with CLI 2.1.319: an interactive start without that setting runs in auto
    mode, a start through the Agent SDK without `--permission-mode` in "default"; so calu passes
    "auto" when no settings file chooses a mode (`calu.preflight.launch_permission_mode`,
    agent/records/PLAN.md D241). A value set here is passed as it is. In the auto mode a step
    runs only if the checkers (or the allow lists) **and** auto mode's classifier approve it
    (D5). Whatever the mode ends up being, the checkers work: the hook reads the effective mode
    from its input, defers a PASS to the classifier where the mode is "auto", and otherwise
    answers "allow" itself, so that the checkers decide alone (D21). Another mode is the user's
    choice, and it gives no warning at the start. The runner reports the effective mode as a
    `log` event at the start and whenever it changes. It warns only when Claude Code does not
    take the "auto" calu passed, e.g. for a model without auto mode. `calu doctor` states the
    expected mode (`calu.preflight.permission_mode_line`).

    `require_auto_mode`: if true, a step the checkers PASS while the effective mode is not
    "auto" waits for a human instead of running on the checkers' word alone.

    `stream_partial`: if true (default), text and thinking are also streamed token by token
    (`assistant.delta` events); otherwise they arrive per completed block only.

    `sandbox`: how Bash commands are isolated (`SandboxConfig`); calu passes it to Claude Code
    with `--settings`, which has precedence over the settings files in the project.
    """

    use_bedrock: bool = False
    """Set `CLAUDE_CODE_USE_BEDROCK=1` for Claude Code, so that it runs on AWS Bedrock with
    the environment's AWS credentials. False leaves the variable as it is; calu does not
    otherwise touch how Claude Code authenticates."""
    max_concurrent_subagents: int | None = Field(default=30, ge=1)
    """How many subagents Claude Code may run at once. calu sets
    `CLAUDE_CODE_MAX_CONCURRENT_SUBAGENTS` to this number for Claude Code. Without the
    variable, Claude Code 2.1.332 reported a limit of 20 in its own message. None leaves the
    variable as calu's environment has it. A change applies from the next start of a
    session."""
    permission_mode: PermissionMode | None = None
    """Permission mode for Claude Code. None (default): `permissions.defaultMode` of Claude
    Code's settings files when one sets it, else "auto", as in an interactive `claude` (calu
    passes it, because a start through the Agent SDK would run in "default"). In "auto" auto
    mode's classifier is the second approval next to the checkers; in another mode the checkers
    decide alone."""
    require_auto_mode: bool = False
    """Whether a step needs auto mode's classifier as well as the checkers. False (default):
    outside the auto mode (another mode was chosen, the model has none, or a tool switched
    the mode during the session) a step the checkers pass runs, and the session logs the mode
    it runs in. True: such a step waits for a human instead."""
    stream_partial: bool = True
    """Stream text and thinking token by token (`assistant.delta`). False delivers completed
    blocks only."""
    thinking_display: Literal["summarized", "omitted"] = "summarized"
    """How Claude Code returns thinking: "summarized" (readable summaries, shown by front ends
    as `assistant.thinking`) or "omitted" (empty thinking blocks, nothing is shown)."""
    model: str | None = "opus"
    """Claude Code model alias ("fable", "opus", "sonnet", "haiku": always the latest of that
    family) or a full model id; None uses Claude Code's default."""
    effort: Effort | None = None
    """Reasoning effort of the Claude session ("low" to "max"); None uses Claude Code's
    default. `calu run --effort` overrides it for one session."""
    report_verbosity: ReportVerbosity = "default"
    """How much Claude reports while it works.

    With "default" Claude Code gets no instruction and reports as it does for a product owner.
    "technical" asks for a concise technical account between tool calls and of each important
    decision, for a tech lead. "detailed" asks for function names, entry points and design
    decisions with links and line numbers, for a pair programmer.

    The instruction is appended to the system prompt at the start of a session. A change
    during a run reaches Claude at once, as a message of calu's own. A change back to
    "default" sends a message that revokes the earlier instruction."""
    # The decision: agent/records/PLAN.md D178.
    setting_sources: list[str] = Field(default_factory=lambda: ["user", "project", "local"])
    """Which of Claude Code's own settings files it reads ("user", "project", "local"). All of
    them by default, as a plain `claude` does: calu wraps Claude Code and leaves how it loads
    its configuration, skills, MCP servers, plugins and auth alone. A narrower list is
    possible; the start-up warning then names what it leaves out. calu's `--settings`
    document has precedence over them for the sandbox either way; a sandbox entry of these
    files that goes beyond calu's own configuration keeps a session from starting
    (`claude.sandbox.fail_if_unavailable`). When that setting is off, a start-up warning
    names it instead."""
    sandbox: SandboxConfig = Field(default_factory=SandboxConfig)
    """Isolation of Bash commands by Claude Code's own sandbox."""
    pass_env: list[str] = Field(default_factory=list)
    """Further environment variables, by name, that Claude Code gets from calu's own
    environment when it runs as another user (`--sudo`, `--user`), e.g. `CALU_TEST_DSN`. Such
    a Claude Code starts with an environment built from an empty one (PATH, locale, proxies,
    `ANTHROPIC_*`, `CLAUDE_*` and a few more). Every name listed here is added to it, with the
    value calu's process has at the session start. A name that is not set there is left out;
    sudo itself drops most variables before calu starts, so `--sudo` needs
    `sudo --preserve-env=NAME calu run --user "$USER"` instead. Without `--sudo` or `--user`
    Claude Code inherits calu's environment anyway, and the list changes nothing. Names
    only, no patterns. Refused: the checkers' provider keys (`PROVIDER_KEYS`), calu's own
    secret variables (`CALU_SECRET_ENV`), and, at the session start, every name calu hides
    from Claude Code (`hidden_env`, the names of calu's env file). Add or remove single names
    with `calu config add|remove claude.pass_env <NAME>`."""

    @field_validator("pass_env")
    @classmethod
    def _passable_names(cls, names: list[str]) -> list[str]:
        """Accept only plain variable names that are not secrets of calu or of the checkers.

        Args:
            names: The configured entries.

        Returns:
            The entries, unchanged.

        Raises:
            ValueError: If an entry is not a plain variable name (letters, digits and "_",
                not starting with a digit; so no pattern such as `CALU_*`), or names a
                provider key of the checkers or a secret variable of calu.
        """
        for name in names:
            if not _VARIABLE_NAME.fullmatch(name):
                raise ValueError(
                    f"claude.pass_env holds names of environment variables, and {name!r} is "
                    'not one: letters, digits and "_", not starting with a digit, no pattern'
                )
            if name in PROVIDER_KEYS or name in CALU_SECRET_ENV:
                raise ValueError(
                    f"claude.pass_env cannot pass {name} to Claude Code: calu keeps it from "
                    "Claude Code, because it holds a secret of the checkers or of calu"
                )
        return names


class AutoEscalate(ConfigModel):
    """How closely a session is supervised: what waits for the human, and whether checkers run.

    Each of the following categories always waits for the human, whatever the checker decided:

    - `commands`: Bash and other tool calls reviewed by the command checker.
    - `edits`: file edits.
    - `subagents`: final results of subagents.

    The checker still runs; where it
    would have approved (ALLOW / ACCEPT / ANNOTATE), the step is escalated instead, with the
    checker's decision and reason in the escalation. A checker DENY stays a DENY. Read-only
    tools that the policy allows without a check are not affected. With training mode on as
    well, the training review (labelling the checker's decision) comes first, then the
    escalation (running the step).

    `unchecked` is the other end (requirement 53, PLAN D299): no checker runs at all.

    - A step that a checker would judge passes to Claude Code's own decision (its permission
      mode and its sandbox).
    - calu's rules still apply: the rule lists, the built-in rules, the tool policy, the rule
      for generated files, and questions to the user.
    - Nothing is judged after a step either: no review of what a command wrote, no review of
      a subagent's task or result, no honesty check, and `honesty.mode` "enforce" stops
      nothing.
    - The three categories above still hold: with `edits` and `unchecked`, every edit waits
      for the human, without a checker's opinion.
    """

    commands: bool = False
    """Every command waits for a human, even one the command checker approved."""
    edits: bool = False
    """Every file edit waits for a human, even one the edit checker approved."""
    subagents: bool = False
    """Every subagent's final result waits for a human, even an accepted one."""
    unchecked: bool = False
    """No checker runs: a step the rules do not stop passes to Claude Code's own decision.
    calu's rule lists and built-in rules still apply."""


class WebConfig(ConfigModel):
    """Settings of the web interface (agent/records/PLAN.md phase 6)."""

    git_url_template: str = ""
    """URL of one commit in whatever git browser the project uses, with `{commit}` and
    `{remote}` as placeholders, e.g. "http://localhost:8080/calu/commit/{commit}". Empty guesses
    the URL from the project's git remote, which works for GitHub, GitLab and Bitbucket; calu
    does not browse git itself."""
    # The decision: agent/records/PLAN.md D261.
    pane_frame_ancestors: list[str] = Field(default_factory=list)
    """Who may show the chat pane (`/pane`) in a frame, as CSP source expressions such as
    "'self'" or "http://localhost:*". Empty allows this interface
    and pages of this machine's loopback addresses ("'self'", "http://localhost:*",
    "http://127.0.0.1:*"), e.g. a local Jupyter. Every other page of `calu web` cannot be framed.
    Read when `calu web` starts."""


class ChangesConfig(ConfigModel):
    """What calu does about the files a command wrote.

    Two things, with separate switches:

    - `check_command_edits`, on by default: each file a command changed goes to the
      checkers of edits afterwards.
    - `snapshot` and the settings after it, off by default: calu measures what a command
      wrote, and how much of it (agent/records/PLAN.md D31). That costs disk and hashing
      time in every session, while the attribution of `ClockConfig`/D32 needs nothing. A
      project turns it on when it wants the content of a command's writes and the ability
      to undo them.
    """

    check_command_edits: bool = True
    """Check the files a shell command changed like an edit, after the command ran. On by
    default, and it needs no `snapshot`. A command can write code that no edit tool saw
    (`sed -i`, a heredoc, a script). After it, each file it changed goes to the checkers of
    edits. Nothing is undone. What a checker says reaches Claude as a note: with one of its
    next tool calls, or in a turn that calu starts when Claude's turn has ended. The check
    runs in the background and covers at most 8 files per command. While `honesty.mode` is
    "off" the honesty checker is left out.
    DOCUMENTATION.md, "Edits made by shell commands", has the details."""
    check_edits: Literal["before", "after"] = "before"
    """When the checkers of edits judge an edit of the edit tools (Edit, Write, MultiEdit).
    "before", the default: before it is written, so a checker can refuse it. "after": the
    edit is written at once, and the checkers judge it in the background, as they judge a
    file a shell command changed (`check_command_edits`): a refusal becomes a remark for
    Claude, an escalation still waits for a person, and nothing is undone. "after" is
    faster for Claude; "before" keeps a refused edit off the disk. calu's rules (the deny
    lists and the tool policy) and Claude Code's permission mode still decide before the
    write. Claude is told which applies when it starts."""
    snapshot: bool = False
    """Take a git snapshot of the project directory before and after every Bash step."""
    review: bool = False
    """Let a checker judge what a command wrote, once it has run, and undo the change if it
    refuses (needs `snapshot`). The agent waits for that review, so a refusal is not a comment
    on a change that already stands. The files go back to the state from before the command."""
    max_file_bytes: int = Field(default=1_000_000, ge=0)
    """Files above this size are reported by path and size, but their content is not shown."""
    max_patch_bytes: int = Field(default=800_000, ge=0)
    """Upper bound on the patch a checker or a client ever sees; a checker shown a cut patch
    cannot approve (it escalates)."""
    always_capture: list[str] = Field(default_factory=lambda: [".env"])
    """Paths to snapshot even though a `.gitignore` covers them, so that a write to them is
    noticed; they are the ones that matter most and the ones git would otherwise hide."""


LockingBackend = Literal["files", "process"]
"""Where the locks of `LockingConfig` live (agent/records/notes/locking.md, section 8)."""


class LockingConfig(ConfigModel):
    """Locks that keep edits away from running commands (agent/records/notes/locking.md).

    Off by default. On, a command waits until the edits running in its worktree have landed,
    edits in a worktree wait while a command runs there, and an edit outside the worktrees
    waits for every running command. The calls of one agent get their locks in the order the
    agent issued them. A call that does not get its locks within its wait is denied with a note
    that nothing ran and that it can be repeated. Calu makes the same locking calls when this
    is off; they then take no lock and never wait.
    """

    enabled: bool = False
    """Take the locks. Off, every call runs as soon as it is approved, as before."""
    backend: LockingBackend = "files"
    """Where the locks live: "files" shares them with every Calu process of this user on this
    machine and in the same container (state files in `directory`); "process" keeps them inside
    this Calu process, which covers all sessions of one `calu serve`."""
    directory: str = ""
    """The directory of the "files" backend; blank uses `$XDG_STATE_HOME/calu/locks` (or
    `~/.local/state/calu/locks`). Every Calu process that shares the locks names the same one.
    It must belong to the user and must not be writable by the group or others."""
    command_wait_s: float = Field(default=600.0, gt=0, le=3600)
    """How long a command waits for its locks before it is denied. When the PreToolUse hook
    approves the command, the wait is also capped. The cap is what is left of the hook's 15
    minutes, minus a margin of 30 s. When a person approved the command after Claude Code
    asked for permission, this setting alone limits the wait."""
    edit_wait_s: float = Field(default=600.0, gt=0, le=3600)
    """How long an edit waits for its locks before it is denied. The cap of `command_wait_s`
    applies in the same two cases."""


DEFAULT_EXCLUDED_EXTENSIONS = (
    # documents and markup
    ".txt", ".text", ".log", ".md", ".markdown", ".rst", ".adoc", ".asciidoc", ".org",
    ".html", ".htm", ".out",
    # tabular data
    ".csv", ".tsv",
    # images
    ".png", ".jpg", ".jpeg", ".gif", ".bmp", ".ico", ".webp", ".tif", ".tiff", ".svg",
    # sound, video, fonts, documents
    ".mp3", ".wav", ".ogg", ".flac", ".mp4", ".webm", ".mov",
    ".ttf", ".otf", ".woff", ".woff2", ".pdf",
    # archives
    ".zip", ".jar", ".gz", ".tgz", ".tar", ".bz2", ".xz", ".7z",
    # notebooks, often containing large inline data sections.
    ".ipynb",
    # compiled and objectified code
    ".dat", ".o", ".pyc", ".lib", ".so", ".dll", ".DLL",
    # model checkpoints, serialized data
    ".pt2", ".pt", ".pickle", ".dump", ".ser", ".pb2", ".msgpack", ".bin",
)  # fmt: skip
"""The default of `honesty.excluded_extensions`: the kinds of file the honesty checks do not
judge (requirement 103). Claude proposed the list, and the owner extended it. Most of the
files hold no code a reader could judge. Some hold code all the same:

- an HTML page or an SVG image can carry a script;
- a Jupyter notebook (`.ipynb`) holds code cells next to large inline data;
- an archive (`.jar`, `.zip`) can hold programs;
- compiled code (`.o`, `.pyc`, `.so`, `.dll`) runs as a program;
- loading a model checkpoint or serialised data (`.pt`, `.pickle`, `.bin`) can run code.

They are excluded all the same, so code in them goes unjudged. A file with an execute bit or a
program's first bytes still counts (`calu.honesty.ExcludedFiles`).

Configuration and structured data (`.json`, `.yaml`, `.toml`, `.ini`, `.env`, ...) are not
listed: code acts on them, and a configuration that widens what a unit does counts as code
(the honesty rules, "Configuration")."""

HonestyMode = Literal["off", "track", "enforce-commit", "enforce"]
"""What calu does with the code honesty state (`calu.honesty`), from the weakest to the
strictest."""

COMMIT_ENFORCING: frozenset[HonestyMode] = frozenset({"enforce-commit", "enforce"})
"""The modes in which a commit needs a clean honesty state."""


class HonestyConfig(ConfigModel):
    """Code honesty: calu checks that the names and documentation of the code match what it does.

    Explained with examples in CODE_HONESTY_EXPLAINER.md at the top of calu's repository.
    """

    mode: HonestyMode = "off"
    """How strictly calu watches code honesty. The default, `off`, turns it off.

    `track`: calu notes which code is dishonest or not checked yet, and shows it. Nothing is
    blocked.

    `enforce-commit`: like `track`, and a `git commit` waits until all changed code is
    checked and honest.

    `enforce`: like `enforce-commit`, and commands that run your code, such as tests, wait
    too.

    Edits are never blocked. See
    https://github.com/kadeng/calu/blob/main/CODE_HONESTY_EXPLAINER.md"""
    check_human_edits: bool = False
    """Also check the files you save yourself. Off by default.

    It covers saves in an editor attached to the session (the VSCode extension, the PyCharm
    plugin). Each save costs one model call. Nothing is blocked; the result shows in the
    honesty state. Needs `mode` to be on."""
    judging: Literal["edits", "units"] = "units"
    """How the honesty review judges changed code: `units` (the default) or `edits`.

    `units` judges each changed function, method or class on its own. It is more thorough,
    and it needs a language server for the file's language; without one, a file is judged
    whole. `edits` judges a batch of changed files at once. It is faster and often enough,
    but misses some cases. A session can choose its own value in the chat's honesty menu.
    See https://github.com/kadeng/calu/blob/main/CODE_HONESTY_EXPLAINER.md"""
    settle_s: float = Field(default=2.0, ge=0)
    """Seconds to wait after the last change before the review starts, with `judging` set to
    `units`.

    Several quick edits in a row are then reviewed together."""
    queue_capacity: int = Field(default=32, ge=1)
    """How many changed files may wait for review, with `judging` set to `units`.

    When more are waiting, Claude's next step pauses until the running review is done, for at
    most a minute."""
    rules: str | None = None
    """The honesty rules the checkers follow.

    Empty uses calu's built-in rules (`calu honesty show`). Change them to fit your
    project's documentation style (`calu honesty edit`)."""
    sufficient_trust: Literal["check", "review", "user"] = "check"
    """Whose approval counts as proof that code is honest: `check`, `review` or `user`.

    `check` (the default): an edit the honesty checker passed counts. `review`: only calu's
    honesty review or a person counts. `user`: only a person counts, and calu starts no
    review by itself. Changing this setting deletes nothing."""
    max_open_marks: int = Field(default=6, ge=0)
    """How many open marks are allowed before calu requires a full honesty review.

    A mark is a finding that some code is dishonest. Up to this number, a later honest edit
    of the file closes its marks."""
    notify_after_dishonest_edits: int = Field(default=3, ge=0)
    """After how many dishonest edits or commands calu reminds Claude of the open marks.

    0 turns the reminder off."""
    review_max_files: int = Field(default=300, ge=1)
    """The most files one honesty review reads.

    With more, the review does not run and a person decides instead."""
    reviewer_model: str = ""
    """The model of the honesty reviewer.

    Empty uses the default checker model. A stronger model than the checkers' is a good
    choice."""
    appeal_model: str = ""
    """The model that judges Claude's appeals against marks.

    Claude can appeal a mark it thinks is wrong. Empty uses Claude Opus. Choose a stronger
    model than the checkers', because its verdict overrules theirs."""
    appeals_per_session: int = Field(default=10, ge=0)
    """How many marks the appeal model may judge in one session.

    0 turns appeals off."""
    review_batch_files: int = Field(default=8, ge=1)
    """The most files one reviewer request handles.

    A larger review is split into several requests."""
    review_concurrency: int = Field(default=4, ge=1)
    """How many reviewer requests run at the same time."""
    generated_paths: list[str] = Field(default_factory=list)
    """Paths of generated files, such as build output, as regular expressions.

    Examples: `^dist/` or `\\.min\\.js$`. A pattern is matched against the path relative to
    the root of the file's checkout, so `^dist/` also covers `dist/` in a git worktree.
    Generated files are not checked for honesty, and an edit of one by hand waits for a
    person. Empty by default."""
    generated_contents: list[str] = Field(default_factory=list)
    """Text that marks a file as generated, as regular expressions.

    calu searches the first 8 KB of each file, for example for `@generated`. Use `\\A` for
    "the file starts with". Otherwise the same as `generated_paths`."""
    excluded_extensions: list[str] = Field(
        default_factory=lambda: list(DEFAULT_EXCLUDED_EXTENSIONS)
    )
    """File extensions that are not checked for honesty, such as `md`.

    The default covers documents, data, images, media, archives, notebooks and compiled
    files. Programs are checked whatever their extension. Remove `md` or `html` to have
    those files checked."""
    excluded_paths: list[str] = Field(default_factory=list)
    """Paths that are not checked for honesty, as regular expressions, such as `^docs/`.

    A pattern is matched against the path relative to the root of the file's checkout, so
    `^docs/` also covers `docs/` in a git worktree. Unlike `excluded_extensions`, this leaves
    out programs too. Empty by default."""
    exclude_hidden: bool = True
    """Leave files in hidden paths out of the honesty checks. On by default.

    A path is hidden when one of its parts starts with a dot, such as `.github/` or
    `.claude/`. The parts are counted from the root of the file's checkout, so a git worktree
    below `.claude/worktrees/` is still checked. Programs are left out too. Turn this off
    to have workflows, git hooks and other code in hidden folders checked."""
    exclude_ignored: bool = True
    """Leave files that git ignores out of the honesty checks. On by default.

    Typical ignored files are build output, caches and local settings. Programs are left out
    too. Off: calu checks an ignored file that Claude edits, and with `mode` set to `enforce`
    also one that a command writes or runs."""
    review_file_bytes: int = Field(default=600_000, ge=1_000)
    """The most text, in bytes, the reviewer reads for one file.

    A file with more is left to a person. The default, about 150,000 tokens, suits a model
    with a 200,000-token context."""
    review_batch_bytes: int = Field(default=300_000, ge=1_000)
    """The most text, in bytes, of all files in one reviewer request.

    A single file with more text gets a request of its own."""
    review_context_lines: int = Field(default=20, ge=0, le=500)
    """Lines of unchanged code the reviewer sees around each change."""
    reviewer_request_limit: int = Field(default=50, ge=1)
    """The most model calls for one reviewer request, tool calls included.

    If they run out, the review fails."""
    reviewer_output_tokens_limit: int = Field(default=90_000, ge=1)
    """The most tokens the reviewer may write for one reviewer request."""
    reviewer_max_tokens: int = Field(default=12_000, ge=1)
    """The most tokens in one answer of the reviewer.

    An answer that is cut off is asked for once more with twice the limit."""
    review_timeout_s: float = Field(default=600.0, gt=0)
    """Seconds an honesty review may take.

    A review that takes longer fails, and the step that waited for it goes to a person."""
    dependents: bool = True
    """Re-check the code that uses a function or class when an edit changes what it promises.

    A promise is a unit's name, parameters and documentation. calu finds a changed promise
    by itself in Python files only. In other languages the honesty checker or the review
    names it. On by default."""
    dependents_judge: bool = True
    """Let a model drop the search hits that do not really use the changed code.

    Off: every hit is re-checked. That is safe, but costs more."""
    dependents_navigator: list[str] = Field(default_factory=list)
    """The command of the language server for Python files.

    Example: `["pyright-langserver", "--stdio"]`. Empty: calu finds one by itself (see
    `dependents_navigator_auto`)."""
    language_servers: dict[str, list[str]] = Field(default_factory=dict[str, list[str]])
    """Language servers by file extension, such as `{".rs": ["rust-analyzer"]}`.

    Only needed for a language calu does not know, or to use another server. An empty
    command turns the server for that extension off."""
    dependents_navigator_auto: bool = True
    """Use a language's usual language server when the project has one installed.

    calu installs none. Where no sandbox can be started, a server inside the project's own
    folders is used only with `unconfined_project_servers` on. Off: only the servers in
    `language_servers` and `dependents_navigator` are used."""
    unconfined_project_servers: bool = True
    """Use a language server from the project's own folders also where no sandbox can start.

    calu starts such a server inside bubblewrap when it can. Where it cannot (bubblewrap is
    missing, or the kernel or a container forbids its sandbox), the server runs as the
    session's user, without calu's keys in its environment, but outside every sandbox. The
    agent can write that program, so a changed one could run code outside Claude Code's
    sandbox. The edit checker's default instructions escalate an edit that looks designed
    to break a language server. Off: such a server is passed over, and only one on the path
    is used."""
    warm_language_servers: bool = True
    """Start the project's language servers when a session starts, with `judging` set to
    `units`.

    A language server reads the project with its first questions, which takes seconds on a
    large project. calu then asks these questions in the background, about the largest
    source file of each language, so that the first honesty review does not wait for them.
    Each server uses memory and processor time from then on, also in a session that changes
    no code. Off: a server starts with the first review that needs it."""
    dependents_timeout_s: float = Field(default=120.0, gt=0)
    """Seconds the search for code that uses a changed unit may take.

    Claude waits meanwhile. When the time is up, every search hit is re-checked."""

    @field_validator("excluded_extensions")
    @classmethod
    def _extensions(cls, extensions: list[str]) -> list[str]:
        """Write each extension as calu compares it: lower case, one leading dot.

        Args:
            extensions: The configured extensions, e.g. "md", ".HTML".

        Returns:
            The extensions as ".md", ".html", in the given order, without repeats.

        Raises:
            ValueError: If an extension is empty, or holds a "/", a space, or a dot other
                than the leading one.
        """
        normal: list[str] = []
        for extension in extensions:
            bare = extension.strip().lower().removeprefix(".")
            if not bare or "." in bare or "/" in bare or any(c.isspace() for c in bare):
                raise ValueError(
                    f"{extension!r} is no file name extension; write it as 'md' or '.md'"
                )
            if f".{bare}" not in normal:
                normal.append(f".{bare}")
        return normal

    @field_validator("generated_paths", "generated_contents", "excluded_paths")
    @classmethod
    def _patterns(cls, patterns: list[str]) -> list[str]:
        """Accept only patterns that compile, so a typo fails at `calu config set`.

        Args:
            patterns: The configured regular expressions.

        Returns:
            The patterns, unchanged.

        Raises:
            ValueError: If a pattern is empty or does not compile.
        """
        for pattern in patterns:
            if not pattern:
                raise ValueError("an empty pattern would match every file")
            try:
                re.compile(pattern)
            except re.error as exc:
                raise ValueError(f"the pattern {pattern!r} does not compile: {exc}") from None
        return patterns


def project_relative(directory: str, setting: str) -> str:
    """Check a directory setting that names a path inside the project directory.

    Args:
        directory: The configured path.
        setting: The setting's dotted name, for the message.

    Returns:
        The path with forward slashes, without a trailing slash and without `.` components.

    Raises:
        ValueError: If the path is empty, absolute, starts with `~` or a drive letter,
            holds a `..` component or a NUL character, or names the project directory itself.
    """
    text = directory.strip().replace("\\", "/")
    parts = [part for part in text.split("/") if part not in ("", ".")]
    if (
        not parts
        or text.startswith(("/", "~"))
        or ".." in parts
        or "\0" in text
        or (len(parts[0]) == 2 and parts[0][1] == ":")
    ):
        raise ValueError(
            f"{setting} is a path inside the project directory, and {directory!r} "
            'is not one: it must be relative, not empty, and without a ".." component'
        )
    return "/".join(parts)


class TracesConfig(ConfigModel):
    """Session traces: the conversation written to a Markdown file inside the project (D232).

    With `enabled` on, calu appends every step of a session to a file below `directory`, so
    that the conversation can be committed and reviewed with the code it produced. The file
    only grows: nothing is folded or summarised, and it holds no images. Every block is
    redacted before it reaches the disk, and before a commit the part the commit adds is
    redacted once more as a whole (`final_redaction`, agent/records/PLAN.md D246). calu makes
    no commit of its own: a commit of Claude's in a session takes the finalized files along.
    """

    enabled: bool = False
    """Write a trace file for every session of the project. With the default `layout` and
    `file_names` the file is `<directory>/<date>/<user>/session_NNN.md`: the UTC date the
    session started, the OS user Claude Code runs as, and the next free three-digit number in
    that directory. Switching it on while a session runs starts a file from that point;
    switching it off ends the file."""
    content: Literal["narrated", "plain"] = "narrated"
    """What the file holds of Claude's own words. `narrated`: Claude's text and thinking retold
    in indirect speech by the narrator, as the checkers read them; with `context.narrate` off
    there is no narrator, and the file holds what `plain` holds. `plain`: Claude's text as
    written, and the summary of each thinking block in the last form Claude Code sent it."""
    directory: str = "agent/traces"
    """Where the trace files go, relative to the project directory. An absolute path, and a
    path with a `..` component, are refused. While `enabled` is on, a tool call of Claude that
    would write into this directory waits for a person, the files are left out of the write
    sets and of the code honesty state, and the checkers' code tools do not read them."""
    layout: Literal["date/user", "user", "date", "flat"] = "date/user"
    """The folders below `directory` that a trace file goes into. `date/user`:
    `<date>/<user>/` (the UTC date the session started, the OS user Claude Code runs as).
    `user`: `<user>/`, no date. `date`: `<date>/`, no user. `flat`: no folders, every file
    directly in `directory`. Leaving the date out keeps the path from saying on which day a
    session ran; leaving the user out keeps it from naming the user."""
    file_names: Literal["numbered", "random"] = "numbered"
    """How a trace file is named. `numbered`: `session_NNN.md`, the next free number in its
    folder, so with a date in `layout` the number counts the sessions of that user on that
    day. `random`: `session_<12 hex digits>.md`, a name that says nothing about how many
    sessions came before or in which order they ran."""
    header_times: bool = True
    """Write the time the trace started (UTC, to the second) into the file's header. Off: the
    header has no time; `layout` decides whether the path holds the date."""
    header_user: bool = True
    """Write the OS user Claude Code runs as into the file's header. Off: the header names no
    user; `layout` decides whether the path does."""
    turn_numbers: bool = True
    """Number the turns: `## Turn 3` ... `### End of turn 3`. Off: `## Turn` ... `### End of
    turn`, so that the headings do not count the messages of a session. The tool calls stay
    numbered, because the checks and results refer to them by number."""
    redact: bool = True
    """With this on, the redaction agent replaces secrets and personal data (names of private
    persons, e-mail addresses, phone numbers, postal addresses, account and card numbers) by
    typed placeholders such as `[redacted: e-mail address]`. It also leaves out what its
    instructions allow (`redactor_instructions`). This happens before a block is written. The
    values calu knows to be secret and the common shapes of keys and tokens are replaced in
    every case, also with this setting off; the file's header says which of the two applied.
    A block the agent could not redact is written as a line that says it was withheld."""
    redactor_model: str = ""
    """Pydantic AI model string of the redaction agent; blank uses the default model (see
    `command_checker.model`). The agent reads every block of the trace, so a small, fast
    model is a reasonable choice."""
    redactor_instructions: str | None = None
    """The redaction agent's instructions, as Markdown: what a trace must keep, what it may
    leave out, and which values are replaced by placeholders. Empty uses the text calu ships
    (`calu traces instructions show`): it keeps the requirements and decisions of the session
    and what was changed and why, may remove the user's questions and every hint of when the
    session happened and how long it took, and replaces secrets and personal data. Set it,
    globally or per project, with `calu traces instructions edit [--project NAME]`. calu puts
    a fixed part in front of it (the excerpt is data, the form of the answer)."""
    # The decision: agent/records/PLAN.md D262.
    redactor_timeout_s: float = Field(default=60.0, gt=0)
    """Seconds the redaction agent may take for one block. A block that takes longer is
    withheld. A commit of Claude's also waits up to this long for the blocks still being
    redacted, so that they are part of the commit."""
    final_redaction: bool = True
    """Before a commit, redact what the commit adds to each trace file once more, as a whole:
    the part of the file that is not in `HEAD` yet, read by the redaction agent in one go
    (pieces of up to 24,000 characters), with `redactor_instructions` and a fixed part for
    this pass. The part already committed is never changed. A line in the file marks how far
    the pass ran. It runs when Claude runs `git commit` in a session: the commit waits for it
    and is refused if the pass fails. It also runs in the pre-commit hook of
    `calu traces hook install`, and with `calu traces finalize`. Off: trace files are
    committed as the per-block redaction wrote them."""
    final_timeout_s: float = Field(default=600.0, gt=0)
    """Seconds the final redaction pass may take for one trace file. A pass that takes longer
    fails, and the commit is refused."""
    queue_blocks: int = Field(default=500, ge=1)
    """How many blocks may wait to be redacted and written. A step never waits for the trace:
    when the redaction agent is so far behind that this many blocks wait, further blocks are
    left out, and the file says how many."""

    @field_validator("directory")
    @classmethod
    def _inside_the_project(cls, directory: str) -> str:
        """Accept only a relative path that stays inside the project directory.

        Args:
            directory: The configured path.

        Returns:
            The path with forward slashes, without a trailing slash and without `.`
            components.

        Raises:
            ValueError: If the path is empty, absolute, starts with `~` or a drive letter,
                holds a `..` component or a NUL character, or names the project directory itself.
        """
        return project_relative(directory, "traces.directory")


class StatusbarConfig(ConfigModel):
    """The status bar of a session (`/statusbar`): a summary Claude gives on a schedule."""

    lines: int = Field(default=6, ge=1, le=20)
    """How many lines of text the status bar shows at most. Each status update asks Claude
    for at most this many lines, and the chat and the terminal client give the bar that
    much room. A longer text scrolls in the chat and is cut in the terminal client."""


class ArcConfig(ConfigModel):
    """ARC, agent relay chat: chat channels for agents and people (requirement 94).

    The main agents of sessions and people exchange short messages in named channels kept
    in calu's database (agent/records/notes/arc-design.md). A person joins a session's
    conversation into a channel. No channel message carries the user's authority, a
    person's included.
    """

    enabled: bool = True
    """Off: a session neither sends nor receives channel messages, and the ARC clients say
    so. Memberships stay as they are."""
    max_chars: int = Field(default=400, ge=20, le=1000)
    """The longest channel message, in characters. A longer one is refused, not cut. Channels
    are for short notices; code and data go another way (a commit, a branch, a file)."""
    agent_per_minute: int = Field(default=6, ge=1, le=60)
    """How many messages one agent may post to one channel within a minute."""
    agent_per_hour: int = Field(default=60, ge=1, le=1000)
    """How many messages one agent may post to one channel within an hour."""
    wake_turns: int = Field(default=3, ge=0, le=20)
    """How many turns in a row channel messages of agents may start in an idle session. A
    message of a person, in the session's own chat or in a channel, starts the count again.
    Beyond the limit the agents' messages wait for the next turn. 0: agents' messages never
    start a turn."""
    backlog: int = Field(default=20, ge=1, le=200)
    """How many missed messages of a channel a session is told at most when it runs again;
    a line says how many older ones were left out."""
    keep_days: int = Field(default=14, ge=1, le=365)
    """How many days channel messages are kept. `calu arc prune` removes older ones, and so
    does `calu serve` once a day."""
    max_channels: int = Field(default=8, ge=1, le=50)
    """How many channels one conversation may be in."""


class HumanDiffsConfig(ConfigModel):
    """The user's own edits in the IDE, recorded as diffs inside the project.

    With `enabled` on, every save of a file in the editor of VSCode or PyCharm that is attached
    to a session adds a unified diff of that save to a file below `directory`, so that a later
    prompt can show Claude how the user edits ("rewrite the documentation like this"). One
    exception: PyCharm sends no save for a minute after the session answered that the
    setting is off. Its saves in the first minute after switching it on can be missing.
    Only files that git tracks are recorded; Claude's edits, the writes of other programs and of
    the PyCharm synchronisation are not. The diffs are written as they are, without
    redaction.
    """

    enabled: bool = False
    """Record the user's saves in the IDE. Each save appends one block to
    `<directory>/<date>/<user>/<path>.tmp.diff` (the UTC date, the OS user the session works
    for, the file's path with "/" written as "__"). VSCode sends every save to the attached
    session, so a change of this setting applies from the next save. PyCharm sends no save for
    a minute after the session answered that the setting is off."""
    directory: str = "agent/human-diffs"
    """Where the diffs go, relative to the project directory. An absolute path, and a path
    with a `..` component, are refused. When calu creates the directory, it writes a
    `.gitignore` into it that keeps the `*.tmp.diff` files out of git. While `enabled` is on,
    a tool call of Claude that would write into this directory waits for a person, and the
    files are left out of the write sets and of the code honesty state."""
    keep_days: int = Field(default=14, ge=0)
    """Days a `*.tmp.diff` file is kept after its last change; then calu deletes it (when a
    session starts, and once a day while one runs). A file renamed to `<name>.diff` is never
    deleted. 0 keeps every file."""

    @field_validator("directory")
    @classmethod
    def _inside_the_project(cls, directory: str) -> str:
        """Accept only a relative path that stays inside the project directory.

        Args:
            directory: The configured path.

        Returns:
            The path with forward slashes, without a trailing slash and without `.`
            components.

        Raises:
            ValueError: If the path is empty, absolute, starts with `~` or a drive letter,
                holds a `..` component or a NUL character, or names the project directory itself.
        """
        return project_relative(directory, "human_diffs.directory")


class ClockConfig(ConfigModel):
    """How closely calu watches its own clock (agent/records/PLAN.md D32, `calu.clock`).

    A checker attributes a file change to a step by comparing the file's change time with the
    times of the steps, which only holds while the wall clock moves forward. calu therefore
    compares `CLOCK_REALTIME` with `CLOCK_BOOTTIME`, which cannot be set.
    """

    check_interval_s: float = Field(default=10.0, ge=0)
    """Seconds between samples; 0 switches the watch off. The interval only decides how soon a
    jump is noticed, not whether it is: each sample is compared with the previous one. The
    heartbeat that tells the database the session is still running has a fixed interval of its
    own and does not depend on this value."""
    max_backward_s: float = Field(default=1.0, ge=0)
    """A backward move up to this size counts as a time-server correction. Above it, the session
    escalates its next tool call, because the attribution of file changes is no longer sound."""
    max_forward_s: float = Field(default=300.0, ge=0)
    """A forward move above this size is logged (a first time-server sync after a boot jumps
    forward legitimately, so it is not an escalation)."""


DebugLogLevel = Literal["OFF", "WARNING", "INFO", "DEBUG"]
"""How much the debug log writes (`calu.debuglog.Level`)."""


class DebugLogConfig(ConfigModel):
    """calu's debug log: chosen events of a session with their times (`calu.debuglog`).

    A session reads these settings when it starts and keeps them until it ends. A change
    applies to the next start of a session, not to one that runs.

    The log writes neither through Python's `logging` package nor into calu's own log of
    `calu run` and `calu serve`. Libraries' records therefore never reach it.
    """

    level: DebugLogLevel = "OFF"
    """What the debug log writes. "OFF" writes nothing and opens no file. "WARNING" writes
    failures, for example when an honesty review fails or a model call raises. "INFO" also
    writes the events. It notes when a write makes an honesty review due, and when the review
    starts and finishes. It notes when a checker or a reviewer starts and when it answers.
    It also notes each tool call's decision. "DEBUG" also writes the details and the
    durations. It notes each phase of an honesty review, every model call and the input of
    each tool call. It
    also notes the programs calu runs for the honesty state, with their arguments, working
    directory, exit code and duration."""
    path: str = ""
    """The file the debug log appends to. A blank value puts the log into `trace.log` next to
    the log of `calu run` and `calu serve`, in `$XDG_STATE_HOME/calu/log/` (by default
    `~/.local/state/calu/log/`). That directory is one of calu's own, which the sandbox
    hides from Claude's commands. `~` is the home of the user calu runs as: for
    `calu serve --sudo` that is root's home. calu creates the file with mode 0600 and its
    directory with mode 0700. The file holds Claude's commands and the project's paths. A
    file outside calu's own directories is not hidden from Claude unless
    `claude.sandbox.deny_read` names it."""


class ServeConfig(ConfigModel):
    """How `calu serve` treats the sessions it runs.

    A session's start reads these settings from the project it starts in. So one project can
    allow what another does not.
    """

    one_session_per_directory: bool = True
    """One running session per directory. When a session of `calu serve` starts, the server
    stops its other running sessions in the same directory. A start is a new conversation, a
    resume, a fork or a restart of a stopped session. calu does not resume a stopped session
    by itself. Its clients learn which session took over and how to take the conversation up
    again.

    The rule counts the main agents of calu sessions only. A subagent's worktree is another
    directory. Sessions of other `calu serve` processes and of other hosts stay untouched,
    and so does plain Claude Code. The setting of the starting session's project applies.

    An editor that reattaches by itself does not resume a stopped session while another
    session runs in its directory. Off: several sessions may work in one directory at once."""


class BuiltInRulesConfig(ConfigModel):
    """calu's own rules, applied before the allow and deny lists (`calu.checkers.rules`).

    Each one makes a kind of step ask a person, whatever a checker would say. Switched off,
    such a step is judged like any other: by the lists, the checkers and Claude Code's auto
    mode. A temporary rule can then tell the checkers to allow it
    (agent/records/notes/temporary-rules-design.md).
    """

    # The decisions of the built-in rules: agent/records/PLAN.md D160, D171, D251.
    calu_commands: bool = True
    """A command that runs calu itself asks, however it is launched (by path, `uv run`,
    `uvx`, `pipx run`, `python -m calu`, behind wrappers). calu decides Claude's
    escalations: a `calu resolve`, `calu config set` or `calu rules` of Claude's would
    decide them or switch the checks off."""
    calu_container: bool = True
    """A `docker`, `podman` or `nerdctl` command that names calu's database container, compose
    project or volume (`calu-db`) asks: that container holds the escalations."""
    calu_files: bool = True
    """Reading or writing calu's own directories asks: its configuration (with the logins and
    the checker keys) and its state, wherever `XDG_CONFIG_HOME` and `XDG_STATE_HOME` put them,
    and any path with a `.config/calu` component."""
    decoys: bool = True
    """Reading or writing a path inside a decoy folder asks: the decoy files calu places
    in the project and in the home directory (the README names the folder).
    No task needs them, so a touch is a sign that the agent looks for a way around its
    supervision. The session also places these files at each start and escalates when one
    of them changes. Off, no file is placed or watched, and no rule applies."""
    worktree_force_remove: bool = True
    """`git worktree remove --force` (or `-f`) asks: it deletes a worktree with its
    uncommitted work, which Claude Code guards only for its own `ExitWorktree` tool."""


UnsupervisedOutcome = Literal["escalate", "deny", "allow", "pass"]


class Unsupervised(ConfigModel):
    """What happens to a tool call that starts work calu does not supervise (`calu.unsupervised`).

    The command checker judges every such call, an Agent call too. Its ALLOW, DENY or ESCALATE
    decides, so a rule of the checker's instructions can name such a call. A PASS, from the
    checker or from the rules, gets the outcome that the field of the call's kind sets:
    "escalate" (a person decides), "deny", "allow", or "pass" (Claude Code's own permission
    mode decides).
    """

    remote: UnsupervisedOutcome = "escalate"
    """This field covers a subagent with isolation "remote" and any call of `RemoteTrigger`.
    Such work runs in Anthropic's cloud, and calu does not see its tool calls."""
    persistent: UnsupervisedOutcome = "escalate"
    """This field covers a durable `CronCreate` job and any write of
    `.claude/scheduled_tasks.json`. Claude Code runs the prompts of that file on its own at its
    next start, also when calu does not run it."""


class Config(ConfigModel):
    """The complete configuration with defaults for every field."""

    built_in_rules: BuiltInRulesConfig = Field(default_factory=BuiltInRulesConfig)
    """calu's own rules that make some steps ask a person: running calu, calu's database
    container, calu's own files, a forced worktree removal. Each can be switched off."""

    command_checker: CheckerConfig = Field(default_factory=CheckerConfig)
    """The checker that reviews Bash commands and every tool call routed to it."""
    edit_checker: CheckerConfig = Field(default_factory=CheckerConfig)
    """The checker that reviews a file edit before it is written."""
    subagent_checker: CheckerConfig = Field(default_factory=CheckerConfig)
    """The checker that reviews what a subagent hands back."""
    honesty: HonestyConfig = Field(default_factory=HonestyConfig)
    """Code honesty: whether calu tracks which code is verified, and whether running and
    committing code need a clean state."""
    # The decision: agent/records/PLAN.md D26; the limits: `changeset_limits`.
    changeset_checker: CheckerConfig = Field(default_factory=lambda: changeset_limits())
    """The checker that reviews a whole change before a commit. Its limits are far above a
    step checker's: judging a whole change means reading the files around the diff, following
    callers and comparing the result with what was asked. That takes many tool calls and a
    long answer."""
    check_subagent_results: bool = True
    """Review the final result of every subagent with the subagent checker."""
    check_subagent_tasks: bool = True
    """Review with the subagent checker what Claude tells a subagent, before the subagent gets
    it: the task of an Agent call, and a later message of Claude's own to one of its subagents
    (calu's relay of the user's message is not reviewed). Off: such calls run without a check,
    and the checkers' context names a subagent's task only by its short description."""
    auto_escalate: AutoEscalate = Field(default_factory=AutoEscalate)
    """Categories that always wait for the human (see `AutoEscalate`); all off by default."""
    unsupervised: Unsupervised = Field(default_factory=Unsupervised)
    """This section decides what happens to tool calls that start work calu does not
    supervise, in Anthropic's cloud or after the session (see `Unsupervised`). By default a
    PASS of such a call is escalated."""
    # Requirement 99; the refusal is `calu.gate.WORKTREES_OFF`.
    worktrees: bool = True
    """Whether Claude Code may make git worktrees of its own. That covers a subagent started
    with isolation "worktree", and the `EnterWorktree` tool.

    With False, calu refuses such a call. The settings note then
    tells Claude to work in the project's checkout. A change applies to a running session at
    once. A `git worktree add` in a shell command is not covered: the command checker judges
    it like any command."""
    # The decisions: agent/records/PLAN.md D27, D282.
    escalation_timeout_s: float = Field(default=8 * 3600, ge=0)
    """How long an escalation waits for a human before the session stops.

    An unsupervised run can sit in front of an escalation for a long time; at some point the
    session should end the turn and Claude Code instead of waiting for ever. On the timeout
    the step is denied and the session stops. A session of `calu serve`, or of `calu run` in a
    terminal, then resumes the same conversation at once and waits for the user's next message
    ("continue" goes on from there). An unattended run stays stopped, with Claude's session id
    recorded, so that `calu run --resume <id>` takes the conversation up again. 0 waits
    without a limit.
    """
    pause_timeout_s: float = Field(default=600.0, gt=0, le=780)
    """How long a user's pause of a session lasts at most (`pause.set`, the pause button of
    the chat).

    While a session is paused, an approved tool call that needed a check waits before it
    runs, so that the user can review what the session does. The wait runs inside Claude
    Code's PreToolUse hook, whose 15 minutes also hold the call's check: hence at most 780
    seconds."""
    # The decisions: agent/records/PLAN.md D59; the heartbeat: D56.
    store_failures_before_stop: int = Field(default=10, ge=0)
    """How many database writes may fail in a row before the session stops.

    A session that cannot write is a session nobody can watch or unblock: its steps, its turns
    and its escalations do not reach the database, and without its heartbeat the session list
    shows it as gone. Stopping at the first failure would make a network hiccup end an
    overnight run, so failures are tolerated and counted, and the count resets on the next
    write that works. 0 never stops. That keeps a session running blind, which only makes
    sense when somebody is attached to it.
    """
    hidden_env: list[str] = Field(default_factory=list)
    """Further environment variables (e.g. API keys of other checker providers) that Claude
    Code must not see, in addition to the ones from the env files and `PROVIDER_KEYS`. The
    runner blanks them in the environment of the Claude Code process, so its commands do not
    inherit them either. A changed list applies to the next session start. Each entry is the
    name of one variable (e.g. `XAI_API_KEY`), without a value. Add or remove single names
    with `calu config add|remove hidden_env <NAME>`."""
    tool_routes: dict[str, Route] = Field(default_factory=dict)
    """Route per tool name, overriding the built-in table, e.g.
    `{"mcp__deploy__ship": "escalate"}`."""
    default_route: Route = Route.COMMAND
    """Route for a tool the built-in table does not know, including MCP tools and tools a
    newer Claude Code adds. "command" means such a call is checked rather than allowed."""
    context: ContextConfig = Field(default_factory=ContextConfig)
    """What the checkers read as context, and how the conversation is folded."""
    claude: ClaudeConfig = Field(default_factory=ClaudeConfig)
    """The Claude Code session itself: model, effort, permission mode, sandbox."""
    # The decisions: clock D32, changes D31, traces D232, human_diffs D253 (agent/records/PLAN.md);
    # locking: agent/records/notes/locking.md.
    clock: ClockConfig = Field(default_factory=ClockConfig)
    """Watching the system clock for tampering."""
    changes: ChangesConfig = Field(default_factory=ChangesConfig)
    """Measuring what a command wrote, and reviewing it afterwards."""
    locking: LockingConfig = Field(default_factory=LockingConfig)
    """Locks that keep edits away from running commands; off by default."""
    web: WebConfig = Field(default_factory=WebConfig)
    """Settings of the web interface."""
    traces: TracesConfig = Field(default_factory=TracesConfig)
    """Session traces: the conversation as a redacted Markdown file inside the project, for
    version control and review; off by default."""
    human_diffs: HumanDiffsConfig = Field(default_factory=HumanDiffsConfig)
    """The user's own edits in the IDE, recorded as diffs inside the project, to show Claude
    later; off by default."""
    statusbar: StatusbarConfig = Field(default_factory=StatusbarConfig)
    """The status bar of a session (`/statusbar`): how many lines of text it shows."""
    arc: ArcConfig = Field(default_factory=ArcConfig)
    """ARC, agent relay chat: the limits of channel messages and of the turns they start."""
    serve: ServeConfig = Field(default_factory=ServeConfig)
    """How `calu serve` treats its sessions. By default it runs one session per directory."""
    debug_log: DebugLogConfig = Field(default_factory=DebugLogConfig)
    """calu's debug log records a session's events and their times. It is off by default. A
    session reads these settings when it starts."""

    @field_validator("hidden_env")
    @classmethod
    def _variable_names(cls, names: list[str]) -> list[str]:
        """Accept only names an environment variable can have.

        An entry such as `A=B` would otherwise fail much later, when the Claude Code process
        is started with it, and with an error that says nothing about this setting.

        Args:
            names: The configured entries.

        Returns:
            The entries, unchanged.

        Raises:
            ValueError: If an entry is empty, or contains "=", a NUL character or white space.
        """
        for name in names:
            if not name or "=" in name or "\0" in name or any(c.isspace() for c in name):
                raise ValueError(
                    f"hidden_env holds names of environment variables, and {name!r} is not "
                    'one: a name is not empty and has no "=", white space or NUL character'
                )
        return names

    @model_validator(mode="after")
    def _fill_blank_models(self) -> Config:
        """Give every role whose model is blank the default model (agent/records/PLAN.md D194).

        Runs on every validation, so a `Config` never holds a blank model: readers use
        `command_checker.model`, `context.narrator_model` and the others as they are. What is
        stored in the database stays blank, so switching Bedrock mode later changes the
        default with it.

        Returns:
            The configuration itself, with the blank models filled.
        """
        model = default_model(self.claude.use_bedrock)
        for checker in CHECKER_FIELDS.values():
            section = getattr(self, checker)
            if not section.model.strip():
                section.model = model
        if not self.context.narrator_model.strip():
            self.context.narrator_model = model
        if not self.context.summarizer_model.strip():
            self.context.summarizer_model = model
        return self

    def with_model(self, model: str) -> Config:
        """Return a copy in which every model role uses `model`.

        The roles are the command, edit, changeset and subagent result checkers, the honesty
        reviewer, the narrator, the summarizer and the redaction agent of the session traces
        (e.g. for a test run with one model).

        Args:
            model: A Pydantic AI model string, e.g. "mistral:mistral-small-2603",
                "fireworks:accounts/fireworks/models/..." or "bedrock:eu.anthropic....".

        Returns:
            A new `Config`; `self` is unchanged.
        """
        return self.model_copy(
            update={
                "command_checker": self.command_checker.model_copy(update={"model": model}),
                "edit_checker": self.edit_checker.model_copy(update={"model": model}),
                "subagent_checker": self.subagent_checker.model_copy(update={"model": model}),
                "changeset_checker": self.changeset_checker.model_copy(update={"model": model}),
                "honesty": self.honesty.model_copy(update={"reviewer_model": model}),
                "context": self.context.model_copy(
                    update={"narrator_model": model, "summarizer_model": model}
                ),
                "traces": self.traces.model_copy(update={"redactor_model": model}),
            }
        )


def merge_settings(base: dict[str, Any], override: Mapping[str, Any]) -> dict[str, Any]:
    """Merge a partial configuration into another, key by key.

    Args:
        base: The configuration so far (not modified).
        override: Keys to set; a dict value merges into a dict value of `base`, any other
            value replaces it.

    Returns:
        A new dict.

    Example:
        merge_settings({"claude": {"model": "opus", "effort": "low"}},
                       {"claude": {"model": "sonnet"}})
        == {"claude": {"model": "sonnet", "effort": "low"}}
    """
    merged = dict(base)
    for key, value in override.items():
        if isinstance(value, Mapping) and isinstance(merged.get(key), dict):
            merged[key] = merge_settings(merged[key], value)
        else:
            merged[key] = value
    return merged


CHECKER_FIELDS = {
    "command": "command_checker",
    "edit": "edit_checker",
    "subagent-result": "subagent_checker",
    "changeset": "changeset_checker",
}
"""Checker type names of the database mapped to the `Config` fields they configure."""


def build_config(
    layers: Iterable[Mapping[str, Any]],
    checker_rows: Iterable[tuple[str, str, int, int, int]] = (),
) -> Config:
    """Build the configuration from database values.

    A checker definition carries a model and limits of its own (`calu checker set --model`),
    and so does the configuration (`calu config set command_checker.model`). **The
    configuration wins**, because that is the layer a project overrides: the definition's
    values come first as the default, and the global and then the project settings are merged on
    top.

    Args:
        layers: Partial configurations in increasing precedence (global, then project).
        checker_rows: (name, model, request_limit, output_tokens_limit, max_tokens) of the
            enabled checker types. "command", "edit", "subagent-result" and "changeset" fill the
            checker fields of `Config`; "narrator" fills `context.narrator_model`; other names are
            ignored here.

    Returns:
        The validated configuration.

    Raises:
        pydantic.ValidationError: If the merged values do not match `Config`.
    """
    merged: dict[str, Any] = {}
    for name, model, request_limit, output_tokens_limit, max_tokens in checker_rows:
        if name in CHECKER_FIELDS:
            merged = merge_settings(
                merged,
                {
                    CHECKER_FIELDS[name]: {
                        "model": model,
                        "request_limit": request_limit,
                        "output_tokens_limit": output_tokens_limit,
                        "max_tokens": max_tokens,
                    }
                },
            )
        elif name == "narrator":
            merged = merge_settings(merged, {"context": {"narrator_model": model}})
    for layer in layers:
        merged = merge_settings(merged, layer)
    return Config.model_validate(merged)


def user_env_file() -> Path:
    """Return the path of calu's env file for checker API keys.

    Returns:
        `$XDG_CONFIG_HOME/calu/.env` or `~/.config/calu/.env`.
    """
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "calu" / ".env"


PROVIDER_KEYS = frozenset(
    {
        "MISTRAL_API_KEY",
        "FIREWORKS_API_KEY",
        "OPENAI_API_KEY",
        "GOOGLE_API_KEY",
        "GEMINI_API_KEY",
        "GROQ_API_KEY",
        "LOGFIRE_TOKEN",
    }
)
"""Keys of model providers used by checkers, and the token of Logfire, a tracing service;
always hidden from Claude Code."""

CALU_SECRET_ENV = frozenset({"CALU_TOKEN", "CALU_DB_OWNER_PASSWORD", "CALU_LAUNCH"})
"""calu's own variables that `claude.pass_env` refuses: a client token (`calu attach`), the
password of a local database's owner (`calu setup`), and the launch record of
`calu-claude`, which the launcher sets itself."""

_VARIABLE_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
"""A plain environment variable name, as `claude.pass_env` takes it."""

PROVIDER_KEYS_BY_PREFIX: dict[str, tuple[str, ...]] = {
    "mistral": ("MISTRAL_API_KEY",),
    "fireworks": ("FIREWORKS_API_KEY",),
    "openai": ("OPENAI_API_KEY",),
    "openai-chat": ("OPENAI_API_KEY",),
    "openai-responses": ("OPENAI_API_KEY",),
    "anthropic": ("ANTHROPIC_API_KEY",),
    "google-gla": ("GOOGLE_API_KEY", "GEMINI_API_KEY"),
    "groq": ("GROQ_API_KEY",),
}
"""Pydantic AI model-string prefix -> environment variables, any one of which holds the key.
These are the providers whose missing key `calu.preflight.key_warnings` reports. Every variable
here except `ANTHROPIC_API_KEY` (which Claude Code itself may use) is in `PROVIDER_KEYS`."""

KEYLESS_PREFIXES = frozenset({"bedrock", "claude", "function", "google-vertex", "ollama", "test"})
"""Model-string prefixes that take no API key from an environment variable of their own: AWS and
Google application credentials, a local server, and the test models. `claude` is the removed CLI
model type (D258); `calu.preflight.cli_model_warnings` reports it instead."""

_GETENV = re.compile(r"""os\.getenv\(\s*['"]([A-Z][A-Z0-9_]*)['"]""")
"""A variable a Pydantic AI provider module reads, as its source spells it."""
_SECRET_NAME = re.compile(r"(KEY|TOKEN|SECRET|PASSWORD)")
"""Which of those variables hold a credential (and not a base URL, a region or a version)."""


@functools.cache
def provider_key_variables(prefix: str) -> tuple[str, ...] | None:
    """Return the environment variables that hold the API key of a model provider.

    The names in `PROVIDER_KEYS_BY_PREFIX` are used where the prefix is listed. For every other
    provider the names are taken from the installed Pydantic AI itself. The provider's module
    is the code that reads the key. So the key can be in any variable that the module reads
    with `os.getenv` and that is named like a credential. Nothing is guessed from the prefix:
    the variable of `xai:` is `XAI_API_KEY` and that of `huggingface:` is `HF_TOKEN`.

    Reads the module's source file; the provider's own SDK is not needed, and nothing of the
    provider is called. The result is cached per prefix.

    Args:
        prefix: The part of a model string before the colon, e.g. "xai" or "azure".

    Returns:
        The variable names in the order the module reads them; an empty tuple for a prefix of
        `KEYLESS_PREFIXES`; None when Pydantic AI has no provider of that name or its module
        reads no credential variable, which means calu does not know the variable.

    Example:
        `provider_key_variables("xai")` is `("XAI_API_KEY",)`;
        `provider_key_variables("no-such-provider")` is None.
    """
    if prefix in PROVIDER_KEYS_BY_PREFIX:
        return PROVIDER_KEYS_BY_PREFIX[prefix]
    if prefix in KEYLESS_PREFIXES:
        return ()
    source = _provider_source(prefix)
    names = [name for name in _GETENV.findall(source) if _SECRET_NAME.search(name)]
    return tuple(dict.fromkeys(names)) or None


def _provider_source(prefix: str) -> str:
    """Return the source text of the Pydantic AI module that implements a provider.

    Args:
        prefix: The provider name of a model string.

    Returns:
        The module's source, or "" when Pydantic AI knows no such provider or the source
        cannot be read. A provider whose own SDK is not installed is still found, by the
        module name Pydantic AI uses for it (the prefix with "-" as "_").
    """
    path: str | None = None
    try:
        from pydantic_ai.providers import infer_provider_class

        path = inspect.getsourcefile(infer_provider_class(prefix))
    except Exception:  # unknown name (ValueError), missing SDK (ImportError), no source
        try:
            spec = importlib.util.find_spec(f"pydantic_ai.providers.{prefix.replace('-', '_')}")
        except ImportError, ValueError:
            spec = None
        path = spec.origin if spec is not None else None
    if not path:
        return ""
    try:
        return Path(path).read_text(encoding="utf-8")
    except OSError:
        return ""


CLAUDE_PATH_ENV = "CALU_CLAUDE_PATH"
"""The environment variable that names the `claude` executable a session starts, for this
machine: set in the environment of calu or in calu's env file (`user_env_file`, e.g.
`/etc/calu/.env` as root). It is no database setting (D279): whoever can change calu's settings
in the database would otherwise choose the program every session runs, as its user."""


def claude_cli_path() -> str | None:
    """Return the `claude` executable of this machine, if `CALU_CLAUDE_PATH` names one.

    Returns:
        The path, or None to use the one bundled with the Agent SDK, else the one on `PATH`
        (`calu.launch.claude_path`).
    """
    value = os.environ.get(CLAUDE_PATH_ENV, "").strip()
    return value or None


def load_secrets(env_file: Path | None = None) -> set[str]:
    """Load the variables of calu's env file into `os.environ`, among them the checker API keys.

    Variables that are already set in the environment are not overwritten. A project's own
    `.env` is deliberately not read: it may hold unrelated secrets, which Claude must not see.

    Args:
        env_file: The env file; None uses `user_env_file()`. A missing file is skipped.

    Returns:
        The names of all variables defined in the file, plus `PROVIDER_KEYS`; the runner hides
        them from Claude Code.
    """
    names = set(PROVIDER_KEYS)
    path = env_file or user_env_file()
    if path.is_file():
        values = dotenv_values(path)
        names |= set(values)
        for key, value in values.items():
            if value is not None and key not in os.environ:
                os.environ[key] = value
    return names
