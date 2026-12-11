"""Constants, texts and small types that several modules of the session use.

It also holds `SessionError`, `session_os_user` and the logger "calu.session", which every
module of the package logs to. It imports no other module of the package.
"""

import getpass
import logging
from dataclasses import dataclass, field

import anyio

from calu import asuser
from calu.checkouts import Checkout
from calu.honesty import MarkChanges, Reviewed
from calu.protocol.messages import HonestyReviewResult

log = logging.getLogger("calu.session")


NARRATOR_DEADLINE_S = 60
"""A narration that takes longer is left out; the checker then sees no narration."""


CLAUDE_SETUP_HINT = (
    "If Claude Code is not set up for this folder yet, run `claude` once in a terminal in this "
    "folder on this machine: sign in (claude.ai, Bedrock, Vertex, ...) and trust the folder; "
    "then start the session again."
)
"""Added to the error when the Claude session fails: the usual cause is a missing setup."""


BEDROCK_HINT = (
    "If you use Claude Code through AWS Bedrock and `claude` works in your terminal, set "
    "`claude.use_bedrock = true` in calu's configuration: the terminal may set "
    "CLAUDE_CODE_USE_BEDROCK=1, while calu's environment does not."
)
"""Added when Claude Code reports a missing login (`LOGIN_ERROR`) or the session fails."""


@dataclass
class ReviewRun:
    """An honesty review of one checkout in flight (`review_runs._review_checkout`)."""

    checkout: Checkout
    """The checkout whose files the review judges (requirement 109)."""
    fresh: bool = False
    """True if a person asked for this review. Such a review runs although the last one looked
    at the same files, and only such a review certifies HEAD without a baseline."""
    again: bool = False
    """True if an agent asked for this review with `REVIEW_MARKER`. It runs although the last
    one looked at the same files, because code those files rely on may have changed. It has
    none of the other effects of `fresh`."""
    followed: bool = False
    """Set by a round that recorded new units to judge again, so that a further round judges
    them (`review_runs._review_job`)."""
    dropped: bool = False
    """Set when the review's result was applied except for files that changed while it ran."""
    stopped: bool = False
    """Set when the review ended because the run of the session ended."""
    done: anyio.Event = field(default_factory=anyio.Event)
    """Set when the review ended, whatever its outcome."""
    result: HonestyReviewResult | None = None
    """The review's answer, once `done` is set."""
    scope: anyio.CancelScope = field(default_factory=anyio.CancelScope)
    """Around the review's work; cancelled when the run of the session ends."""


@dataclass
class CheckoutReviews:
    """What a session keeps about the honesty reviews of one checkout (requirement 109).

    Each checkout has its own record. So a review of one checkout, its failure and its
    retry pause do not hold back a step in another checkout. The reviews of two checkouts
    can run at the same time.
    """

    run: ReviewRun | None = None
    """The review of this checkout in flight, if any. A second caller waits for it: at most
    one review runs per checkout."""
    running: bool = False
    """True while the reviewer of this checkout's review works."""
    files: tuple[str, ...] = ()
    """The files the running review reads; empty while none runs."""
    last: tuple[Reviewed, HonestyReviewResult] | None = None
    """What the last review of this checkout whose result was applied looked at, and its
    answer. calu starts no review by itself while a new one would read only that
    (`Reviewed.covers`). A failed review is not kept here."""
    failed: tuple[float, str] | None = None
    """When the last review of this checkout failed (`anyio.current_time`) and its problem;
    None once a review's result was applied. calu starts no review of this checkout by
    itself within `REVIEW_RETRY_S` of that time."""
    asked: bool = False
    """Whether a review of this checkout that an agent asked for with `REVIEW_MARKER` has
    not ended yet."""


CERTIFIER = "calu session"
"""Who certified, for a commit or a file content the session records itself."""


REVIEW_MARKER = "#do-honesty-review"
"""Text with which an agent asks for an honesty review (the owner's requirement 49, D293). It
counts anywhere in a text message of the main agent or a subagent, not in thinking, tool input
or tool output."""


MARKER_CLEAN = (
    "The honesty review you asked for with #do-honesty-review ran. The honesty state is clean."
)
"""The note to the main agent after a review asked for with `REVIEW_MARKER` left nothing."""


COMMAND_EDIT_CALLS = 64
"""For how many shell commands the session keeps the files of the moment their check began
(`Session._contents_before`)."""


class SessionError(Exception):
    """A request cannot be served in the current state (reported to the client)."""


def session_os_user() -> str:
    """Name the OS user a session works for, for its `sessions` row.

    Returns:
        The user calu switched to (`calu.asuser.enter`): its login name, or its uid as text
        when it has none. Otherwise the user this process runs as.
    """
    run_as = asuser.active()
    if run_as is not None:
        return run_as.user or str(run_as.uid)
    return getpass.getuser()


def _add_changes(total: MarkChanges, part: MarkChanges) -> None:
    """Add what one checkout's honesty state changed to the changes of a whole step (D251).

    Args:
        total: The changes so far; changed in place: opened, closed, ignored and withdrawn
            are extended (each withdrawn content once). `dropped` and `review_required` are
            left to the caller.
        part: What one state's call changed.
    """
    total.opened += part.opened
    total.closed += part.closed
    total.ignored += part.ignored
    for one in part.withdrawn:
        if one not in total.withdrawn:
            total.withdrawn.append(one)
