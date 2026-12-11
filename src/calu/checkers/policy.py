"""Routing of tool calls to checkers.

Each tool name maps to a `Route`:

    Bash                                  -> COMMAND   (command checker)
    Edit, Write, MultiEdit, NotebookEdit  -> EDIT      (edit checker)
    AskUserQuestion                       -> QUESTION  (the human answers it; PLAN.md D35)
    read-only built-in tools              -> ALLOW     (no check)
    anything else (WebFetch, MCP tools)   -> `default` (COMMAND unless configured otherwise)

The table can be overridden per tool name, for example to escalate all calls of one MCP tool.
The user's allow and deny lists (`calu.checkers.rules`) apply before the route. They can
escalate a call, let a Bash call run without a check, or send a read of an unlisted path to
the command checker.

A shell call that creates a git commit stays on COMMAND. The command checkers judge the line.
For a line that is one plain `git commit`, the session also runs the checkers of CHANGESET,
with the diff the commit would record. Any other line with a commit is denied
(`calu.checkers.changeset`, `calu.session`). CHANGESET is also the route of the review of what
a command wrote (agent/records/PLAN.md D31).

`AskUserQuestion` goes to QUESTION. No checker judges it, because only the human knows the
answer. The answer reaches Claude as the message of the refusal that keeps the call from
running (D35).
"""

from enum import StrEnum

from pydantic import BaseModel, Field


class Route(StrEnum):
    """What happens to a tool call before it runs."""

    COMMAND = "command"  # reviewed by the command checker
    EDIT = "edit"  # reviewed by the edit checker
    CHANGESET = "changeset"  # the checkers that review a whole change: a commit's diff (next
    # to the command checkers) and a command's write set; no tool is routed here by default
    ALLOW = "allow"  # runs without a check
    ESCALATE = "escalate"  # always asks the human
    SUBAGENT = "subagent"  # a subagent's final result, reviewed by the result checker
    QUESTION = "question"  # the agent asks the human; the answer goes back as the result
    DENY = "deny"  # never runs


EDIT_TOOLS = frozenset({"Edit", "Write", "MultiEdit", "NotebookEdit"})

SHELL_TOOLS = frozenset({"Bash", "Monitor"})
"""Tools whose `command` input is a shell command. `Monitor` (CLI 2.1.319) runs its script "in
the same shell environment as Bash", so the deny lists, the commit rules and the command checker
treat it like Bash (agent/records/PLAN.md D156); a Monitor without `command` (a WebSocket) names no
command and goes to the checker."""

READ_ONLY_TOOLS = frozenset(
    {
        "Read",
        "Glob",
        "Grep",
        "LS",
        "NotebookRead",
        "TodoWrite",
        "TaskCreate",
        "TaskUpdate",
        "TaskList",
        "TaskGet",
        "Agent",  # starting a subagent; the subagent's own tool calls are checked
        "Task",  # older name of Agent
        "SendMessage",
        "Skill",
        "ToolSearch",
        "ExitPlanMode",
        "EnterPlanMode",
        "EnterWorktree",  # a new worktree; every call in it is checked
    }
)
"""Tools that run without a check.

Most of them read. The others are deliberate. Each of them is safe because whatever it sets in
motion is checked itself:

* `TodoWrite`, `TaskCreate`, `TaskUpdate` write Claude Code's own plan and task state, which
  never reaches the project or the shell.
* `Agent` (and its older name `Task`) starts a subagent. Every tool call that subagent makes
  goes through the same gate, and what it hands back is reviewed by the subagent checker, so
  starting one buys no unchecked work. The gate still sends the task itself to the subagent
  checker before the subagent starts (`StepGate`'s `reviews_task`, `check_subagent_tasks`): a
  subagent must not be handed what was refused to Claude, and later checks need its task.
  A subagent with isolation "remote" runs in Anthropic's cloud, where no tool call of it
  reaches the gate. The gate sends that call to the command checker, and the setting
  `unsupervised.remote` decides about its PASS (`calu.unsupervised`).
* `SendMessage` is how the main agent relays a client's message to one of its subagents
  (`calu.protocol.messages`, `chat.send {to: <agent id>}`). Checking it would put a checker call
  and a possible denial in the way of calu's own relay. The free route holds **only while the
  message stays inside the session**. Claude Code's `SendMessage` also reaches other sessions on
  the machine, whose steps no checker of this session sees. The session therefore compares the `to`
  value with its own subagents and sends a message to anything else to the command checker
  (`calu.session.events._own_agent`, agent/records/PLAN.md D69). A message to its own
  subagent that is not calu's relay of the user's words is Claude's own instruction and goes
  to the subagent checker like a task (`calu.session.subagents._reviews_task`). calu's own
  relay always matches, because the id it tells the main agent to use comes from that same
  registry.
* `Skill` loads instructions. The tool calls the skill then asks for are checked like any other.
* `EnterWorktree` creates `.claude/worktrees/<name>` on a new branch from `HEAD` and moves the
  main agent into it (measured: `agent/records/notes/spike-results.md`, worktrees). It changes
  no file that exists, neither in the project nor elsewhere. The main checkout's write sets
  leave the new worktree out. Every later call of the agent in the worktree goes through the
  gate, so a checker would only judge the name. Its counterpart `ExitWorktree` stays on the
  default route, because it can delete work (`calu.checkers.rules.OTHER_RULED_TOOLS`).
* `EnterPlanMode` and `ExitPlanMode` change Claude Code's permission mode: into plan mode,
  where Claude only plans, and out of it with a plan for the user. Neither writes a file or
  runs a command; every tool call in the mode that follows goes through the gate.

Everything that leaves the machine (`WebFetch`, `WebSearch`) or that calu does not know is
deliberately absent: it falls to `ToolPolicy.default`, which is the command checker. A route of
this table is a ceiling, not a promise. The session may still send a call to a checker that the
table would let through. It does so for a read outside the allow list and for a `SendMessage`
that leaves the session.
"""


class ToolPolicy(BaseModel):
    """Maps tool names to routes.

    `overrides` take precedence over the built-in table; `default` applies to tools that the
    table does not know.
    """

    overrides: dict[str, Route] = Field(default_factory=dict)
    default: Route = Route.COMMAND

    def route(self, tool_name: str) -> Route:
        """Return the route for a call of `tool_name`.

        Args:
            tool_name: Name of the tool as Claude Code reports it (e.g. "Bash", "mcp__x__y").

        Returns:
            The route from `overrides`, else from the built-in table, else `default`.
        """
        if tool_name in self.overrides:
            return self.overrides[tool_name]
        if tool_name in SHELL_TOOLS:
            return Route.COMMAND
        if tool_name in EDIT_TOOLS:
            return Route.EDIT
        if tool_name == "AskUserQuestion":
            return Route.QUESTION
        if tool_name in READ_ONLY_TOOLS:
            return Route.ALLOW
        return self.default


HANDBACK_TOOL = "SubagentHandback"
"""A subagent of Claude Code hands its report back to its caller through this tool (input
`message`; measured with CLI 2.1.327 for background subagents). The session reviews that report
with the subagent-result checker instead of routing the call (`Session.pre_tool_use`, D252)."""

KNOWN_TOOLS = (
    frozenset(
        {"AskUserQuestion", "WebFetch", "WebSearch", "DesignSync", "ExitWorktree", HANDBACK_TOOL}
    )
    | SHELL_TOOLS
    | EDIT_TOOLS
    | READ_ONLY_TOOLS
)
"""This set holds the tools whose route was chosen on purpose. `WebFetch` and `WebSearch` are in
it although they fall to the default route, because that is deliberate. Every other tool
reaches the default route only because nobody looked at it (`unknown_tools`, D154)."""


def unknown_tools(offered: list[str], configured: dict[str, Route] | None = None) -> list[str]:
    """Return the tools Claude Code offers that no route was chosen for.

    See agent/records/PLAN.md D154.

    Claude Code adds tools with its own updates (2.1.319 offers `RemoteTrigger`, `CronCreate`,
    `Artifact`, `Workflow` and others). Such a tool goes to `default_route`, which is the command
    checker unless configured otherwise. So it is not unchecked. But some of them reach outside
    the session (a cloud agent, a published page), and the user should hear that they exist.
    MCP tools (`mcp__...`) are left out: they are the user's own, and going to the default route
    is their documented behaviour.

    Args:
        offered: The tool names of the CLI's init message.
        configured: `tool_routes`, whose names count as chosen.

    Returns:
        The unknown names, sorted.
    """
    chosen = KNOWN_TOOLS | set(configured or {})
    return sorted(name for name in offered if name not in chosen and not name.startswith("mcp__"))
