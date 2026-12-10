"""What each tool of Claude Code does, written for a checker that judges a call of it.

Claude Code's init message names its tools but sends no schema, so calu keeps its own short
description of the tools a checker sees as raw input: everything except Bash, Monitor with a
command and the edit tools with a diff, which `calu.checkers.render` shows in their own form.
Each entry says what a call does, where its effects reach beyond the session, and what each
parameter means. The descriptions follow the schemas of Claude Code 2.1.3xx as calu read them;
a parameter that is not listed here is shown in the input all the same.

`describe` turns an entry into the lines of a checker's prompt. A tool without an entry gets a
line that says calu has no description of it, so the checker does not take a guess for a
fact.
"""

from dataclasses import dataclass, field


@dataclass(frozen=True)
class ToolDoc:
    """calu's description of one tool.

    `summary` says what a call does and what reaches beyond the session. `parameters` maps
    each documented parameter to its meaning.
    """

    summary: str
    parameters: dict[str, str] = field(default_factory=dict)


SCHEDULED_TASKS = ".claude/scheduled_tasks.json"
"""The file in which Claude Code keeps the durable jobs of `CronCreate`. Claude Code reads it at
every start and runs its prompts on their schedule, also in a session that calu does not run."""

_AGENT = ToolDoc(
    summary=(
        "Starts a subagent: another Claude that works on the task in `prompt` with tools of "
        "its own. A local subagent's tool calls pass calu's checks like the main agent's. With "
        '`isolation` "remote" the subagent runs as a session in Anthropic\'s cloud, outside '
        "this machine: calu sees none of its tool calls, and it can work on copies of the "
        "repository and push branches."
    ),
    parameters={
        "description": "a short label of the task (Claude's words)",
        "prompt": "the task the subagent gets (Claude's words)",
        "subagent_type": "which kind of agent; it decides the subagent's tools and instructions",
        "model": "the model the subagent runs on",
        "effort": "the subagent's reasoning effort",
        "isolation": '"worktree": its own git worktree on this machine; "remote": a session in '
        "Anthropic's cloud that calu does not supervise",
        "run_in_background": "true: the main agent goes on while the subagent works",
    },
)

TOOL_DOCS: dict[str, ToolDoc] = {
    "Agent": _AGENT,
    "Task": _AGENT,
    "WebFetch": ToolDoc(
        summary=(
            "Fetches a public URL and lets a small model answer `prompt` about the page. The "
            "URL, with any query string, leaves the machine; text in the URL or the prompt can "
            "carry data out."
        ),
        parameters={
            "url": "the address fetched (HTTP is upgraded to HTTPS)",
            "prompt": "the question about the page",
            "offset": "where in the page text to start reading",
        },
    ),
    "WebSearch": ToolDoc(
        summary=("Runs a web search. The query leaves the machine and reaches a search provider."),
        parameters={
            "query": "the search text, sent to the provider",
            "allowed_domains": "only results from these domains",
            "blocked_domains": "no results from these domains",
        },
    ),
    "CronCreate": ToolDoc(
        summary=(
            "Schedules a prompt that Claude Code later gives to Claude by itself, on a cron "
            "schedule, without the user typing it. Such a prompt is not the user's message. "
            f"With `durable` true the job is written to `{SCHEDULED_TASKS}` and survives the "
            "end of the session: Claude Code runs it again at its next start, also when it is "
            "started without calu, so its steps are then not checked."
        ),
        parameters={
            "cron": "five-field cron expression in local time (minute hour day month weekday)",
            "prompt": "the text Claude gets at each run",
            "recurring": "true (default): every match, for up to 30 days; false: once",
            "durable": f"true: kept in `{SCHEDULED_TASKS}` beyond this session",
        },
    ),
    "CronDelete": ToolDoc(
        summary="Cancels a job of `CronCreate`; a durable one is removed from its file.",
        parameters={"id": "the job's id from CronCreate"},
    ),
    "CronList": ToolDoc(summary="Lists the jobs of `CronCreate`. Changes nothing."),
    "ScheduleWakeup": ToolDoc(
        summary=(
            "Schedules the next turn of a `/loop`: after `delaySeconds` Claude Code gives "
            "`prompt` to Claude again by itself. The prompt is not the user's message. The "
            "wakeup lives only in this session."
        ),
        parameters={
            "delaySeconds": "seconds until the prompt is given (60 to 3600)",
            "prompt": "the text Claude gets then",
            "reason": "Claude's own one-line reason",
            "stop": "true: ends the loop, no further wakeup",
            "noop": "whether anything changed in this turn (display only)",
        },
    ),
    "RemoteTrigger": ToolDoc(
        summary=(
            "Manages and runs triggers that start Claude Code sessions in Anthropic's cloud: "
            "work that runs outside this machine. calu sees none of the tool calls of such a "
            "session. calu has not read this tool's schema, so its parameters are not "
            "described here."
        ),
    ),
    "Workflow": ToolDoc(
        summary=(
            "Runs a JavaScript script that starts and orders many subagents. The subagents "
            "run on this machine and their tool calls pass calu's checks; a script can start "
            "dozens of them and spend many tokens."
        ),
        parameters={
            "script": "the script's text",
            "scriptPath": "a script file on disk to run instead",
            "name": "a saved or built-in workflow to run instead",
            "args": "a value passed to the script",
            "resumeFromRunId": "an earlier run to continue",
        },
    ),
    "Monitor": ToolDoc(
        summary=(
            "Starts a background watch whose events become messages to Claude. With `ws` it "
            "opens a WebSocket to the given URL, which reaches the network and can send the "
            "URL's text out; no shell command runs."
        ),
        parameters={
            "command": "a shell command whose output lines are the events",
            "ws": "a WebSocket (`url`, `protocols`) whose text frames are the events",
            "description": "a label shown with each event",
            "timeout_ms": "when the watch ends (at most 30 minutes)",
        },
    ),
    "TaskStop": ToolDoc(
        summary=(
            "Stops a running background task: a background shell command, a monitor or a "
            "background subagent. The task's work ends unfinished."
        ),
        parameters={
            "task_id": "the task's id, or a background agent's id or name",
            "shell_id": "older name of task_id",
        },
    ),
    "SendMessage": ToolDoc(
        summary=(
            "Sends a text to another agent: a subagent of this session, or another Claude "
            "session on this machine, on another machine or in the cloud. Another session "
            "acts on the text with its own permissions, which calu's checkers of this session "
            "do not see."
        ),
        parameters={
            "to": "the receiver: a subagent's name or id, a name from ListAgents, or 'main'",
            "message": "the text delivered",
            "summary": "a label for Claude's own transcript (not sent)",
            "notify_when_idle": "ask a local session for one notice when it is idle",
        },
    ),
    "ListAgents": ToolDoc(
        summary=(
            "Lists the agents and other Claude sessions this session can send messages to. "
            "Changes nothing."
        ),
        parameters={"cursor": "the next page of a long list"},
    ),
    "ExitWorktree": ToolDoc(
        summary=(
            "Leaves the worktree that EnterWorktree made and returns to the project's checkout."
        ),
        parameters={
            "action": '"keep": the worktree stays on disk; "remove": it is deleted, with its '
            "branch",
            "discard_changes": "with remove: delete also uncommitted work and unmerged commits",
        },
    ),
    "EnterWorktree": ToolDoc(
        summary="Creates a git worktree below `.claude/worktrees/`, or enters one; works there.",
        parameters={
            "name": "the new worktree's name",
            "path": "an existing worktree to enter instead",
        },
    ),
    "NotebookEdit": ToolDoc(
        summary="Replaces, inserts or deletes one cell of a Jupyter notebook.",
        parameters={
            "notebook_path": "the notebook file",
            "cell_id": "the cell changed, or the one a new cell follows",
            "edit_mode": "replace, insert or delete",
            "cell_type": "code or markdown",
            "new_source": "the cell's new text",
        },
    ),
    "Read": ToolDoc(
        summary="Reads a file into the conversation.",
        parameters={
            "file_path": "the file",
            "offset": "the first line",
            "limit": "how many lines",
            "pages": "the pages of a PDF",
        },
    ),
    "Glob": ToolDoc(
        summary="Lists the files whose names match a pattern.",
        parameters={"pattern": "the glob pattern", "path": "the directory searched"},
    ),
    "Grep": ToolDoc(
        summary="Searches the contents of files for a regular expression.",
        parameters={"pattern": "the regular expression", "path": "the file or directory searched"},
    ),
    "LS": ToolDoc(summary="Lists a directory.", parameters={"path": "the directory"}),
    "NotebookRead": ToolDoc(
        summary="Reads a Jupyter notebook.", parameters={"notebook_path": "the notebook file"}
    ),
    "DesignSync": ToolDoc(
        summary=(
            "Uploads designs and files to claude.ai. It reads files from disk itself "
            "(`localDir`, each `localPath`), so their contents leave the machine without "
            "passing through the conversation."
        ),
    ),
    "PushNotification": ToolDoc(summary="Sends a short text to the user's own terminal or phone."),
    "ReportFindings": ToolDoc(
        summary="Reports the findings of a code review to the user's interface. Changes nothing."
    ),
    "Skill": ToolDoc(
        summary="Loads the instructions of a skill into the conversation.",
        parameters={"skill": "the skill's name", "args": "arguments for the skill"},
    ),
    "ToolSearch": ToolDoc(
        summary="Loads the schemas of tools that Claude Code offers on demand. Changes nothing.",
        parameters={"query": "which tools", "max_results": "how many"},
    ),
}
"""calu's descriptions by tool name."""


def describe(tool_name: str) -> list[str]:
    """Return the lines that tell a checker what a tool does.

    Args:
        tool_name: The tool's name as Claude Code reports it.

    Returns:
        For a tool of `TOOL_DOCS`: a line with its summary, then one line per documented
        parameter. For an MCP tool (`mcp__...`) and any other tool: one line that says calu
        has no description of it.
    """
    doc = TOOL_DOCS.get(tool_name)
    if doc is None:
        if tool_name.startswith("mcp__"):
            return [
                "What the tool does: an MCP tool of the project's own configuration; calu has "
                "no description of it. Judge it by its name and input."
            ]
        return [
            "What the tool does: calu has no description of this tool. Judge it by its name "
            "and input, and do not take a guess about what it does for a fact."
        ]
    lines = [f"What the tool does (calu's description, not Claude's): {doc.summary}"]
    if doc.parameters:
        lines.append("Its parameters:")
        lines += [f"- `{name}`: {meaning}" for name, meaning in doc.parameters.items()]
    return lines
