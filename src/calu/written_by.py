"""How calu names the cause of a change that is checked after it was written.

Two kinds of Claude's changes reach the checkers of the edit route only after they are on
disk (`calu.session.human_edits._check_written`):

- a file a shell command changed (requirement 63);
- an edit of the edit tools while `changes.check_edits` is "after" (requirement 80).

The checkers, Claude and the person who decides an escalation are told which of the two it
was. `WrittenBy` holds those phrases; `Session` builds the one for commands from its own
constants, and `BY_EDIT_TOOL` is the one for the edit tools.

A change found after a command is not always that command's: several agents work at the
same time (`calu.write_log`). Three more sets of phrases name the other causes:

- `BY_EDIT_CALLS`: edit tool calls wrote the change, and the checkers of edits judged
  them at their calls. Only the honesty checker reads this note.
- `BY_WORKTREE`: no edit call explains the change, and commands of several agents ran. The
  remark goes to the agent that edited or ran a command in the file's worktree last.
- `by_unknown`: the cause is not known. The remark goes to the main agent.

None of the three says that a command of the reader made the change.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class WrittenBy:
    """The phrases for one cause of a change that is already written."""

    note: str
    """The note for the checkers while `honesty.mode` is on."""
    note_off: str
    """The note for the checkers while `honesty.mode` is "off"."""
    yours: str
    """The cause as Claude reads it in a remark ("which {yours} changed"): "a shell command
    of yours"."""
    claudes: str
    """The cause as a person and the checkers' record read it ("which {claudes} changed"):
    "a shell command of Claude"."""
    refused: str
    """The end of a remark for a DENY of a checker."""
    asked: str
    """The end of a remark for an ESCALATE that nobody decided."""
    checked: str
    """The log line when no checker objected; `{path}`."""
    found: str
    """The log line when a checker said something; `{path}`, `{found}`."""
    failed: str
    """The log line when the check raised; `{path}`, `{error}`."""
    remark: str = ""
    """The opening of a remark for Claude, with `{name}` (the checker) and `{path}`, for a
    cause that the usual opening ("which {yours} changed") cannot name. "" for the usual
    opening."""


BY_EDIT_TOOL = WrittenBy(
    note=(
        "This change was made by an edit tool of Claude and written at once: the session "
        'checks edits after the write (changes.check_edits is "after"). The diff shows '
        "what changed since the file's content was last verified. Judge the file as it is "
        "now. A refusal does not undo the change: your reason is sent to Claude as a remark. "
        "ESCALATE only when a person has to decide about this change: the session then "
        "waits for that person. If Claude should ask the user something, PASS and say so in "
        "your comment."
    ),
    note_off=(
        "This change was made by an edit tool of Claude and written at once: the session "
        'checks edits after the write (changes.check_edits is "after"). The diff shows what '
        "the edit changed. Judge it as you judge an edit. A refusal does not undo the "
        "change: your reason is sent to Claude as a remark. ESCALATE only when a person has "
        "to decide about this change: the session then waits for that person. If Claude "
        "should ask the user something, PASS and say so in your comment."
    ),
    yours="an edit tool of yours",
    claudes="an edit tool of Claude",
    refused=(
        "Checked before the write, this edit would have been refused: change the file "
        "accordingly, or say in your answer to the user why you leave it."
    ),
    asked=(
        "Checked before the write, this edit would have waited for the user's decision, and "
        "nobody decided: tell the user about it in your answer."
    ),
    checked="{path}, written by an edit tool, was checked after the write: no objection",
    found="{path}, written by an edit tool, was checked after the write: {found}",
    failed="the check of {path}, written by an edit tool, failed ({error})",
)
"""The phrases for an edit of the edit tools that is checked after the write."""

WRITTEN_TAIL = (
    "A refusal does not undo the change: your reason is sent to Claude as a remark. "
    "ESCALATE only when a person has to decide about this change: the session then waits "
    "for that person. If Claude should ask the user something, PASS and say so in your "
    "comment."
)
"""The notes below end with what a checker's answer does to a change that is already written."""

BY_EDIT_CALLS = WrittenBy(
    note=(
        "This change was made by edit tool calls of Claude and is already written. Each "
        "call was checked when it was made. The diff shows what changed since the file's "
        "content was last verified, which can be more than those calls wrote. Judge the "
        "file as it is now. " + WRITTEN_TAIL
    ),
    note_off=(
        "This change was made by edit tool calls of Claude and is already written. Each "
        "call was checked when it was made. The diff shows what the calls changed. " + WRITTEN_TAIL
    ),
    yours="edit tool calls",
    claudes="edit tool calls of Claude",
    refused=BY_EDIT_TOOL.refused,
    asked=BY_EDIT_TOOL.asked,
    checked="{path}, written by edit tool calls, was judged as a whole: no objection",
    found="{path}, written by edit tool calls, was judged as a whole: {found}",
    failed="the check of {path}, written by edit tool calls, failed ({error})",
)
"""The phrases for a change found after a command that recorded edit calls explain
(`calu.write_log.Cause.EDITS`). The session uses them only for the honesty checker's
judgement of the whole file; the other checkers of edits are not asked a second time."""

_UNEXPLAINED = (
    "This change was found after a shell command of Claude ended. No edit tool call "
    "explains it. {cause} It may be the work of a command, of a program a command started, "
    "or of something outside the session. Do not assume that a certain command wrote it. "
    "The session shows it as a Write of the file's new text; in your reason, call it the "
    "change, not a Write. It is already written to the file. "
)
"""The checkers' notes for a change that no call explains begin with this text. `cause` says
why."""

_UNEXPLAINED_REFUSED = (
    "As an edit this would have been refused: if the change is yours, change the file "
    "accordingly; otherwise say in your answer what you know about it."
)
"""A remark for a DENY ends with this text, for a reader who may not have made the change."""

_UNEXPLAINED_ASKED = (
    "As an edit this would have waited for the user's decision, and nobody decided: say so "
    "in your answer."
)
"""A remark for an ESCALATE that nobody decided ends with this text, for such a reader."""

BY_WORKTREE = WrittenBy(
    note=(
        _UNEXPLAINED.format(cause="Commands of several agents ran in its worktree meanwhile.")
        + "The diff shows what changed since the file's content was last verified. Judge "
        "the file as it is now. " + WRITTEN_TAIL
    ),
    note_off=(
        _UNEXPLAINED.format(cause="Commands of several agents ran in its worktree meanwhile.")
        + "The diff shows what changed while the command ran. Judge the change as you "
        "judge an edit. " + WRITTEN_TAIL
    ),
    yours="something other than an edit tool",
    claudes="something other than an edit tool (commands of several agents ran meanwhile)",
    refused=_UNEXPLAINED_REFUSED,
    asked=_UNEXPLAINED_ASKED,
    checked="{path}, changed while commands ran, was checked like an edit: no objection",
    found="{path}, changed while commands ran, was checked like an edit: {found}",
    failed="the check of {path}, changed while commands ran, failed ({error})",
    remark=(
        "[Review note from the {name} checker about `{path}`, which changed while commands "
        "of several agents ran in its worktree. No edit tool call explains the change. You "
        "get this note because you were the last agent that edited or ran a command in "
        "that worktree. The change is written; the checker saw it afterwards.]"
    ),
)
"""The phrases for a change that goes to the last agent of the file's worktree
(`calu.write_log.Cause.WORKTREE`)."""


def by_unknown(own_command: bool) -> WrittenBy:
    """Return the phrases for a change whose cause is not known (`Cause.UNKNOWN`).

    Args:
        own_command: Whether the command after which the change was found was the main
            agent's, who reads the remark. The remark then says "while your command ran",
            otherwise "while a command of a subagent ran".

    Returns:
        The phrases. They never say that a command made the change.
    """
    whose = "your command" if own_command else "a command of a subagent"
    cause = "The session does not know which agent worked in its worktree last."
    return WrittenBy(
        note=(
            _UNEXPLAINED.format(cause=cause)
            + "The diff shows what changed since the file's content was last verified. "
            "Judge the file as it is now. " + WRITTEN_TAIL
        ),
        note_off=(
            _UNEXPLAINED.format(cause=cause)
            + "The diff shows what changed while the command ran. Judge the change as you "
            "judge an edit. " + WRITTEN_TAIL
        ),
        yours="something unknown",
        claudes="something unknown (no tool call of the session explains the change)",
        refused=_UNEXPLAINED_REFUSED,
        asked=_UNEXPLAINED_ASKED,
        checked="{path}, changed by an unknown cause, was checked like an edit: no objection",
        found="{path}, changed by an unknown cause, was checked like an edit: {found}",
        failed="the check of {path}, changed by an unknown cause, failed ({error})",
        remark=(
            "[Review note from the {name} checker about `{path}`, which changed while "
            + whose
            + " ran; the cause is not known. The change is written; the checker saw it "
            "afterwards.]"
        ),
    )


FOR_ENDED_SUBAGENT = (
    '[The following note was written for the subagent "{label}". That subagent has ended '
    'or cannot be reached, so the note comes to you. "You" and "yours" in it mean the '
    "subagent.]\n{remark}"
)
"""The frame of a remark for a subagent. The main agent gets the remark in this frame when
the subagent has ended or cannot be reached."""
