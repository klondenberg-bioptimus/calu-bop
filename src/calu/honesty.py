"""Code honesty: which code was verified to say what it does (specification of 2026-11-12).

Code is honest when its names and documentation say what it does (the honesty rules,
`calu/defaults/checkers/honesty-rules.md`). Checkers and people judge call sites and commands
by names and documentation, which is sound only for code that was verified. calu therefore
tracks which code is verified:

    trusted commit   a commit a person or calu certified (database table `trusted_commits`)
    source           who established a trust: user > review > check (`calu.store.trust`);
                     `honesty.sufficient_trust` names the weakest source that counts
    baseline         the nearest ancestor of HEAD that is trusted by a sufficient source
                     (`find_baseline`)
    mark             a function, method, class or file a checker found dishonest
                     (`HonestyMark`); a file is dishonest while it has an open mark
    HonestyState     per session, in memory: the marks, the verified contents (path ->
                     SHA-256 and source), the stored trust of file contents it was given,
                     the files to watch that git does not list, "review required"
    staged content   what the index holds for a path, which a commit records; it counts
                     like the working file (`HonestyState.unreviewed`)
    HonestySnapshot  the state at one moment: baseline, open marks, unreviewed files,
                     review required; `clean` and the note for the checkers are computed
                     from it
    honesty review   a reviewer agent judges the unreviewed and the marked files
                     (`calu.checkers.honesty_review`); the state computes what it reads
                     (`HonestyState.review_plan`: the diff against the baseline or the whole
                     file, each bound to the SHA-256 of the content it was made from) and
                     applies its result (`apply_current_review`)

`HonestyState` reads git and files and nothing else; the database is asked by its caller
(`find_baseline` takes the lookup as a function). The session (`calu.session`) applies a
checker's marks and verifications to the state after the tool call succeeded, and the gate
(`calu.gate`) decides from a snapshot whether a step may run while `honesty.mode` is
"enforce", or whether a commit may run while it is "enforce-commit". Editing dishonest code
is never blocked: fixing it is an edit.
"""

from __future__ import annotations

import ast
import difflib
import functools
import hashlib
import os
import re
import stat
import subprocess
import threading
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any, Concatenate, Literal

import anyio.to_thread

from calu import asuser, debuglog
from calu.checkers import CodeMark
from calu.checkers.changeset import GIT_OPTIONS, HEAD_ID
from calu.checkers.model import ALL_SYMBOLS
from calu.checkers.symbols import definition_names
from calu.config import DEFAULT_EXCLUDED_EXTENSIONS
from calu.disguise import disguise
from calu.store.trust import TrustSource, stronger, sufficient, weakest


@dataclass(frozen=True)
class HonestyMark:
    """One mark of a session's honesty state: a spot a checker or a review found dishonest.

    `symbol` is empty when the whole file is meant. `closed_at` is None while the mark is open.
    """

    id: int
    path: str
    symbol: str
    reason: str
    opened_at: datetime
    opened_by: str | None = None
    """Name of the checker whose answer opened it, or "the honesty review"."""
    closed_at: datetime | None = None
    closed_by: str | None = None

    @property
    def open(self) -> bool:
        """Whether the mark still stands.

        Returns:
            True while nothing has closed it.
        """
        return self.closed_at is None

    def label(self) -> str:
        """Render the marked spot.

        Returns:
            `path:symbol`, or the path alone when no symbol is named.
        """
        return f"{self.path}:{self.symbol}" if self.symbol else self.path


def diff_paths(diff: str) -> set[str]:
    """Return the project-relative paths a `git diff` text touches.

    A commit names no file in its command, so the gate uses this to tell the checkers which
    open marks are on the files the commit records. Only the `diff --git a/x b/x` headers are
    read. The `b/` side is taken, because it is the file as it will be after the commit; a
    rename's `a/` side no longer exists.

    Args:
        diff: The diff as `git diff` prints it; may be empty or a placeholder.

    Returns:
        The paths, project-relative with forward slashes. Empty when the text has no diff
        headers. A header that git writes with quotes (a name with special characters, such as
        non-ASCII letters under the default `core.quotePath`) is not recognised, and its file
        is left out.
    """
    found: set[str] = set()
    for line in diff.splitlines():
        if not line.startswith("diff --git "):
            continue
        parts = line.split(" b/", 1)
        if len(parts) == 2 and parts[1].strip():
            found.add(parts[1].strip())
    return found


def mark_place(path: str, workspace: Path, root: Path | None = None) -> Path | None:
    """Find the file that a checker's mark names. Reads no file.

    A checker's read tools are rooted at one checkout (`calu.checkers.tools.CodeTools`).
    calu's own texts name a file relative to the session directory, or by its absolute path
    for a worktree outside that directory. So a mark's path is read in this order:

        an absolute path                 that file, if it lies in the checkout
        a path that, read from the       that file
        session directory, lies in
        the checkout
        any other relative path          the file below the checkout's root

    Args:
        path: The path as the checker wrote it.
        workspace: The session directory, resolved.
        root: The top directory of the checkout, resolved; None for the session directory.

    Returns:
        The file's absolute, normalised path; links are not resolved. None for an empty
        path, a path with a `..` part, a path that starts with `~`, and an absolute path
        outside the checkout.
    """
    text = path.strip()
    top = workspace if root is None else root
    written = PurePosixPath(text)
    if not text or text.startswith("~") or ".." in written.parts:
        return None
    first = Path(os.path.normpath(workspace / text))
    if first == top or top in first.parents:
        return first
    return None if written.is_absolute() else Path(os.path.normpath(top / text))


def checked_marks(
    marks: Sequence[CodeMark], workspace: Path, *, must_exist: bool, root: Path | None = None
) -> tuple[list[CodeMark], list[str]]:
    """Keep the marks whose path calu may record, and name the rest.

    A mark is a field of a checker's structured answer: the model writes the path as text.
    calu records a mark only for a path that names a file of the checkout and has no `..`
    component (`mark_place` says how the path is read). A mark that opens a spot must also
    name an existing file; marks are applied after the tool call succeeded, so a file the
    step created exists by then. A mark that clears a spot is checked for its shape only,
    because the file may have been deleted.

    Args:
        marks: The marks as the checker wrote them.
        workspace: The session directory, resolved.
        must_exist: Whether the file has to exist (True for dirty marks, False for clean ones).
        root: The top directory of the checkout the marks belong to, resolved; None for
            the session directory.

    Returns:
        (the marks to use; one message per rejected mark saying which mark and why). A kept
        mark has its path relative to `workspace` with "/", or absolute for a file outside
        it. A rejected mark is dropped and reported in the session's log.
    """
    kept: list[CodeMark] = []
    rejected: list[str] = []
    for mark in marks:
        if not mark.path.strip():
            rejected.append("a mark without a path")
            continue
        place = mark_place(mark.path, workspace, root)
        if place is None:
            rejected.append(f"{mark.label()}: the path must be relative to the project")
            continue
        if must_exist and not place.is_file():
            rejected.append(f"{mark.label()}: there is no such file in the project")
            continue
        try:
            name = place.relative_to(workspace).as_posix()
        except ValueError:
            name = place.as_posix()
        kept.append(mark.model_copy(update={"path": name}))
    return kept, rejected


BASELINE_SEARCH_LIMIT = 5000
"""How many commits `find_baseline` reads from HEAD backwards. A trusted commit further back is
not found, and the session then has no baseline."""

NOTE_LIMIT = 20
"""How many unreviewed files, and how many marks on other files, the note for a checker names
before it only counts the rest."""

SHORT_ID = 12
"""Characters of a commit id that are shown to a person or a checker."""

GIT_TIMEOUT_S = 30.0
"""Upper bound for one git call of the honesty state. A call that takes longer counts as
failed, and every failure is read as "not verified"."""

GITLINK_MODE = "160000"
"""The mode of a submodule entry in a git tree. calu does not look into submodules; it compares
the commit a submodule is at with the commit the baseline records for it."""

REGULAR_MODES = (b"100644", b"100755")
"""The modes of a regular file in a git tree, as `git diff-tree` writes them."""

MOVED_BATCH = 200
"""How many blobs one `git cat-file --batch` reads for `HonestyState.settle_moved`, so that
a move that changed many files is not held in memory at once."""

LINK_MODE = "120000"
"""The mode of a symbolic link in a git tree. Its content is the link's target, not the text of
a file, so an honesty review compares no file with it."""

READ_LIMIT = 8_000_000
"""The largest file, in bytes, that `read_regular` returns. A larger file is hashed in pieces
(`content_ids`), but an edit of it is not predicted, so it is unreviewed after the edit."""

NOTE_RECHECK_UNITS = 6
"""How many units to judge again on a step's own files the note shows with the changed
contract, before and now. With more on those files, none is shown that way, and a checked edit
settles none of them: the honesty review judges them."""

JUDGED_KEPT = 4096
"""For how many units to judge again a state remembers that they were judged honest
(`HonestyState._note_judged`); the oldest goes first."""

NOTE_CONTRACT_CHARS = 700
"""The longest contract text (signature and doc comment) that the note shows for a unit to
judge again."""

NOTE_PATH_CHARS = 300
"""Characters of a path or symbol that the note for a checker shows before it cuts."""

NOTE_REASON_CHARS = 200
"""Characters of a mark's reason that the note for a checker shows before it cuts."""

SETTLE_NS = 2_000_000_000
"""A file's hashes are remembered with its size and times only when its last change is at
least this old, so that two writes within the clock's resolution are both seen."""

INDEX_ENTRY = "\x00index"
"""The key under which `HonestyState.contents` gives the hash of the index. No file name
holds a NUL character, so it cannot name a file."""

REVIEW_FILE_BYTES = 600_000
"""The default of `honesty.review_file_bytes`: the largest text, in bytes of UTF-8, that an
honesty review hands to its reviewer for one file (about 150,000 tokens): its diff, the whole
file, or a marked file's diff with its marked definitions. A file with a longer text is
skipped and stays unreviewed, so a person decides about it (`calu honesty trust --file`)."""

SMALL_FILE_BYTES = 30_000
"""A file with an open mark up to this size is shown whole; `HonestyState.review_plan` shows a
larger one as its diff with the present source of its marked definitions, where
`marked_excerpts` can cut them out."""

REVIEW_READ_BYTES = 8_000_000
"""The largest file, in bytes, that an honesty review reads to hash and to compare with the
baseline's content, and the largest baseline content it reads. A larger file is skipped like
one whose text for the reviewer is over `REVIEW_FILE_BYTES`."""

VERIFIED_TEXTS_BYTES = 64_000_000
"""The most bytes of file texts a session keeps for the diffs of later reviews
(`VerifiedTexts`)."""

DIFF_CONTEXT_LINES = 20
"""Lines of context around each change in a diff for the reviewer; `honesty.review_context_lines`
sets it per session."""

PROGRAM_MAGIC = (b"#!", b"\x7fELF", b"MZ", b"\xca\xfe\xba\xbe", b"\xcf\xfa\xed\xfe", b"\0asm")
"""The first bytes of a file that the system or a runtime runs as a program: a script with an
interpreter line, ELF, Windows PE, Java class or universal Mach-O, 64-bit Mach-O, WebAssembly.
A file that starts with one of them holds code, whatever its name."""

REVIEWER = "the honesty review"
"""Who opens and closes marks for an honesty review (`HonestyMark.opened_by`)."""

BY_HAND = " (by hand)"
"""How `HonestyMark.opened_by` ends for a mark a person set or closed through a client."""


def told_reason(reason: str, opened_by: str | None) -> str:
    """Give a mark's reason as Claude reads it (`calu.disguise`).

    Args:
        reason: The mark's reason.
        opened_by: Who opened the mark (`HonestyMark.opened_by`).

    Returns:
        A person's reason (`opened_by` ends with `BY_HAND`) as written; the reason of a
        checker or of the honesty review with calu's name replaced.
    """
    if opened_by and opened_by.endswith(BY_HAND):
        return reason
    return disguise(reason)


CONTENT_ID = re.compile(r"[0-9a-f]{64}")
"""A SHA-256 as the verified map and the table `trusted_files` hold it."""


class GitError(Exception):
    """git could not answer a question of the honesty state.

    The message is one line. Callers read a failure as the unverified case: no baseline, every
    file unreviewed, no certification.
    """


@dataclass(frozen=True)
class GitCommit:
    """A commit and the tree it records. A commit is trusted by either id."""

    commit_id: str
    tree_id: str

    @property
    def short(self) -> str:
        """The commit id as it is shown.

        Returns:
            Its first `SHORT_ID` characters.
        """
        return self.commit_id[:SHORT_ID]


@dataclass(frozen=True)
class Baseline(GitCommit):
    """The trusted commit a session compares its files with, and who established its trust."""

    source: TrustSource
    """The source the database records for the commit, or the strongest one recorded for its
    tree: "user", "review" or "check"."""


@dataclass(frozen=True)
class Verified:
    """One verified file content and who verified it."""

    sha256: str
    source: TrustSource
    """"check" for the result of an edit the step checkers judged, "review" for a content an
    honesty review read."""


@dataclass(frozen=True)
class Certification:
    """Whether a commit may be certified as trusted, and with which source."""

    problem: str
    """"" if the commit may be certified; otherwise one sentence saying why not."""
    source: TrustSource | None = None
    """The source to record: the weakest among the verifications of the files the commit
    changes and the baseline's own source. None when `problem` is set."""


def shown(text: str, limit: int) -> str:
    r"""Render untrusted text for one line of the note: no line break, bounded length.

    File names come from the working tree and reasons from a model's answer, so neither may
    add lines to a note that calu computes.

    Args:
        text: A path, a symbol or a reason.
        limit: The largest number of characters of `text` that are rendered.

    Returns:
        `text` with every character that is not printable (control characters, line and
        paragraph separators, format characters) written as a backslash escape, cut after
        `limit` characters with "..." appended.

    Example:
        shown("a" + chr(10) + "b", 10) == "a\\nb": the line break is written as a backslash
        and the letter n.
    """
    cut = text[:limit]
    safe = "".join(
        char if char.isprintable() else char.encode("unicode_escape").decode("ascii")
        for char in cut
    )
    return safe + ("..." if len(text) > limit else "")


@dataclass(frozen=True)
class ContentIds:
    """Two hashes of one file content."""

    sha256: str
    """SHA-256 of the content: what the verified map and the table `trusted_files` hold."""
    blob: str
    """The id git gives a blob with this content, for the comparison with a git tree."""


@dataclass(frozen=True)
class Unreviewed:
    """The files whose present content nobody verified."""

    everything: bool = False
    """True when every file counts as unreviewed: there is no baseline, or git could not list
    the files (`problem` then says why)."""
    paths: tuple[str, ...] = ()
    """The unreviewed files, sorted: relative to the workspace, or absolute for a file outside
    it. Empty when `everything` is set."""
    problem: str = ""
    """Why git could not be asked, or ""."""
    restage: tuple[str, ...] = ()
    """The files of `paths` that are unreviewed only because of the index: the working file's
    content is reviewed (the baseline's, or verified), and the index holds another content
    for the path that nobody verified. Staging the file again (`git add <path>`) settles
    it, which the agent can do itself; no review can (a review reads working files)."""

    @property
    def only_restage(self) -> bool:
        """Tell whether staging files again is all that is missing.

        Returns:
            True if at least one file is unreviewed and every unreviewed file is in `restage`.
        """
        return bool(self.paths) and not self.everything and set(self.paths) <= set(self.restage)

    def __bool__(self) -> bool:
        """Tell whether anything is unreviewed.

        Returns:
            True if `everything` is set or at least one file is named.
        """
        return self.everything or bool(self.paths)


@dataclass(frozen=True)
class Finding:
    """One spot an honesty review found dishonest in a file."""

    symbol: str
    """The function, method or class; "" for the whole file."""
    reason: str


@dataclass(frozen=True)
class RecheckUnit:
    """A unit that has to be judged again, because a unit it uses changed its contract.

    A unit's contract is its name, its signature and its doc comment. The code that uses a
    unit was judged honest against the old contract. When that contract changes, the using
    unit's own documentation may no longer cover what it does, or it may cover it again
    (`agent/records/notes/honesty-dependencies-design.md`, section 3). Such a unit is not
    dishonest; it is not known to be honest any more, and an honesty review or a checked edit
    of its file judges it again.
    """

    id: int
    """Unique within the session, like a mark's id."""
    path: str
    """The file of the unit to judge again, as `HonestyState.key` names it."""
    symbol: str
    """Its dotted name in the file; "" for code at the top level of the file."""
    cause: str
    """The unit whose contract changed, as "path:dotted.name"; "path:" for a module whose
    code that runs at import changed."""
    before: str
    """The contract of `cause` that the unit was judged against: its signature and doc
    comment; for a module, its code that runs at import."""
    after: str
    """The contract of `cause` now; "" for a unit that was removed or renamed."""
    cause_content: str = ""
    """The SHA-256 of the content that the file of `cause` had when `after` was read from
    it. It is "" when that is not known, because the file is gone or cannot be read. While
    the file keeps this content, the unit keeps its id when `cause` is named again
    (`HonestyState.add_recheck`)."""

    def label(self) -> str:
        """Render the unit to judge again.

        Returns:
            `path:symbol`, or the path alone for the top level of the file.
        """
        return f"{self.path}:{self.symbol}" if self.symbol else self.path

    def used(self) -> str:
        """Render the unit whose contract changed.

        Returns:
            `cause` as it is for a function, method or class; "the module <path>" for a
            module whose code that runs at import changed.
        """
        path, _, symbol = self.cause.rpartition(":")
        return self.cause if symbol or not path else f"the module {path}"


@dataclass(frozen=True)
class FileReview:
    """What an honesty review says about one file."""

    sha256: str
    """SHA-256 of the content the review read (`HonestyState.content_sha256` before it read)."""
    findings: tuple[Finding, ...] = ()
    """Empty when the review judged the file honest."""
    marks: tuple[int, ...] | None = None
    """The ids of the open marks on the file when the review read it; None if not recorded.
    `HonestyState.apply_current_review` drops a result whose file has other open marks now."""
    recheck: tuple[int, ...] = ()
    """The ids of the units to judge again (`RecheckUnit`) that the review was shown for this
    file. Applying the result settles those, and no unit that was added after the review
    read the file."""


type FileSeen = tuple[str, tuple[int, ...], tuple[int, ...]]
"""What an honesty review saw of one file: (the SHA-256 of its content, or "" if it could not be
hashed; the ids of its open marks, sorted; the ids of its units to judge again, sorted).

The third part is there for a file whose content and marks did not change. A unit of it that
became "to judge again" since the last review makes the file differ from what that review
saw. `Reviewed.covers` then says no, and the review runs and judges the unit. Without it, a
file that was reviewed once at its present content was never read again (the owner's case of
2026-12-03, `agent/records/notes/test-plan.md`)."""


@dataclass(frozen=True)
class ReviewFile:
    """One file an honesty review hands to its reviewer agent."""

    path: str
    """The file as `HonestyState.key` names it."""
    sha256: str
    """SHA-256 of the content `text` was computed from."""
    text: str
    """The whole file if `whole`, else its unified diff against the earlier content `against`
    names."""
    whole: bool
    marks: tuple[HonestyMark, ...] = ()
    """The open marks on the file when the plan was made."""
    against: Literal["baseline", "verified"] = "baseline"
    """For a diff: whether it is the change since the baseline's content, or since the content
    last verified in this session (`VerifiedTexts`)."""
    excerpts: str = ""
    """For a diff of a file with open marks: the present source of the marked definitions
    (`marked_excerpts`), shown after the diff."""
    content: str = ""
    """For a diff: the whole present content, which a second round shows when the reviewer
    asks for it (`FileVerdict.needs_whole_file`); "" when `whole`."""
    recheck: tuple[RecheckUnit, ...] = ()
    """The units of the file to judge again, with the contract change that caused it."""
    change: str = ""
    """The file's unified diff against its earlier content, for a question about what
    changed. Only set for a file that is shown `whole` although an earlier content is
    known: a small file with marks or units to judge again. "" otherwise."""
    earlier: str | None = None
    """Only from a plan made with `from_settled`: the text of the file's settled content,
    for a comparison unit by unit; the present text for a file that is at its settled
    content; None if no earlier content is known (a new file)."""
    contracts_only: bool = False
    """True for a file whose present content is known to be honest (a trusted content, or
    one whose marks a person closed) and differs from its settled content
    (`HonestyState.settled`). Its honesty is not judged again; only which contracts
    changed since the settled content is asked. Such a file is shown as a diff."""


@dataclass(frozen=True)
class ReviewPlan:
    """What an honesty review has to do, computed from the state (`HonestyState.review_plan`)."""

    baseline: Baseline | None
    """The baseline the files are compared with; None reviews every file whole."""
    count: int = 0
    """How many files are unreviewed or carry an open mark."""
    problem: str = ""
    """Why no review can run: more files than the limit, or git could not list them. The
    other fields are then empty."""
    files: tuple[ReviewFile, ...] = ()
    """The files for the reviewer agent, sorted by path."""
    shortcuts: Mapping[str, FileReview] = field(default_factory=dict[str, FileReview])
    """Files verified without a model: their change is whitespace only (`whitespace_only`;
    the comparison is with the content this session verified last, else with the baseline's),
    or they are generated (listed in `generated`). The files the honesty checks leave out
    (`ExcludedFiles`) are not part of a plan at all."""
    generated: tuple[str, ...] = ()
    """The files of `shortcuts` that are verified because they are generated
    (`GeneratedRules`), sorted."""
    skipped: tuple[tuple[str, str], ...] = ()
    """(path, why) of each file the review cannot judge; it stays as it is: a file that is
    not readable text within the size limits, and, with a baseline, a file whose working
    content is reviewed while the index holds another content for it."""
    verified_already: int = 0
    """Only without a baseline: how many of the files git lists have no open mark and a
    content that is verified already. They are not part of the review and not in `count`."""
    seen: Mapping[str, FileSeen] = field(default_factory=dict[str, FileSeen])
    """Every file of `files`, `shortcuts` and `skipped` -> what the plan saw of it."""
    review_required: bool = False
    """Whether a review was required when the plan was made."""


@dataclass(frozen=True)
class Reviewed:
    """What the last honesty review looked at, kept by the session.

    `calu.session.review_runs._run_review` keeps it.

    The session does not start a review by itself while `covers` is true for the new plan:
    that review would read what the last one read.
    """

    baseline: str
    """The commit id of the baseline after the review; "" if there was none."""
    review_required: bool
    """Whether a review was required after the review's result was applied."""
    seen: Mapping[str, FileSeen]
    """File -> the content the review judged and the file's open marks after its result was
    applied; for a file the review skipped, what the plan saw. A file whose result was dropped
    because it changed while the review ran is not in it."""

    def covers(self, plan: ReviewPlan) -> bool:
        """Tell whether the last review looked at everything a new review would read.

        Args:
            plan: The plan of the new review, without a `problem`.

        Returns:
            True if the baseline and "review required" are as they were after the last
            review, and every file of the plan was judged or skipped by the last review with
            the content, the open marks and the units to judge again it has now (`FileSeen`).
            False for a file that changed since, that became unreviewed since, that got a
            unit to judge again since, or whose result the last review dropped.
        """
        base = plan.baseline.commit_id if plan.baseline else ""
        if base != self.baseline or plan.review_required != self.review_required:
            return False
        return all(self.seen.get(key) == seen for key, seen in plan.seen.items())


@dataclass
class MarkChanges:
    """What one call changed in the marks of a `HonestyState`."""

    opened: list[HonestyMark] = field(default_factory=list)
    """Marks that were opened, or whose reason was refreshed."""
    closed: list[HonestyMark] = field(default_factory=list)
    ignored: list[str] = field(default_factory=list)
    """One sentence per mark of the answer that was not applied, saying which and why. The
    session logs them and tells the checker."""
    dropped: list[tuple[str, str]] = field(default_factory=list[tuple[str, str]])
    """Only from `HonestyState.apply_current_review`: (path, why) of each result of an honesty
    review that was not applied because the file or its marks changed while the review ran.
    Such a file is as it was; the next review reads it."""
    review_required: bool = False
    """Whether a review is required after the call."""
    withdrawn: list[str] = field(default_factory=list)
    """SHA-256 of each file content on which a mark was opened. The session withdraws the
    stored trust of these contents (`SessionStore.distrust_file`), so that a content a checker
    or a review found dishonest is not verified after a restart, when the marks are gone."""


@dataclass(frozen=True)
class HonestySnapshot:
    """The honesty state of a session at one moment (specification section 2)."""

    baseline: Baseline | None
    """The baseline with the source of its trust; None when there is none or its source is
    weaker than `honesty.sufficient_trust`."""
    marks: tuple[HonestyMark, ...]
    """The open marks, oldest first."""
    unreviewed: Unreviewed
    review_required: bool
    recheck: tuple[RecheckUnit, ...] = ()
    """The units to judge again because a unit they use changed its contract, oldest first."""
    review_due: bool = False
    """True when a review may still change the marks: an honesty review runs, or (with
    `honesty.judging` "units") files changed and their background review is due. A step
    that needs a clean state then waits for the review before it is refused for a mark.
    Set by the session for the gate; a state's own `snapshot` leaves it False."""
    checkouts: tuple[str, ...] = ()
    """The labels of the checkouts the state covers (`calu.checkouts.Checkout.label`: "."
    for the main checkout), in the order they were combined; empty when not known."""

    def checkout_of(self, key: str) -> str:
        """Find the label of the checkout a file of this state lies in.

        Args:
            key: A file's name in the state, relative to the session directory or absolute.

        Returns:
            The longest label in `checkouts` that is `key` itself or a parent directory of
            it; "." when none is (the main checkout).
        """
        inside = [
            label
            for label in self.checkouts
            if label != "." and (key == label or key.startswith(label.rstrip("/") + "/"))
        ]
        return max(inside, key=len, default=".")

    @property
    def clean(self) -> bool:
        """Whether code may be run and committed under `honesty.mode = enforce`.

        Returns:
            True when there is a baseline, no open mark, no unit to judge again, no
            unreviewed file and no review is required.
        """
        return (
            self.baseline is not None
            and not self.marks
            and not self.recheck
            and not self.unreviewed
            and not self.review_required
        )

    def recheck_shown(self, own_paths: Collection[str]) -> tuple[int, ...]:
        """Name the units to judge again that `note` shows with their contract.

        Args:
            own_paths: The paths of the step being judged, as for `note`.

        Returns:
            The ids of the units on those paths if they are at most `NOTE_RECHECK_UNITS`;
            then `note` gives each a line with the contract before and now. Empty otherwise.
        """
        mine = [unit.id for unit in self.recheck if unit.path in own_paths]
        return tuple(mine) if len(mine) <= NOTE_RECHECK_UNITS else ()

    def note(
        self, own_paths: Collection[str] = (), limit: int = NOTE_LIMIT, for_claude: bool = False
    ) -> str:
        """Render the state as the note every change checker gets (specification section 6).

        The note is data computed by calu. What a checker does with it is said once, in the
        fixed instruction part `system/marks.md`. Paths, symbols and reasons are rendered with
        `shown`, so the note has one line per item below whatever they contain.

        Args:
            own_paths: The workspace-relative paths of the step being judged; the marks on
                them are named first and all of them.
            limit: How many unreviewed files, and how many marks on other files, are named
                before the rest is counted.
            for_claude: True for a note that Claude reads: the marks' reasons are then
                given as `told_reason` gives them. The rest of the note is the same.

        Returns:
            The heading, the baseline (short id and source, or that there is none), the open
            marks with their reasons (one line for this step's files, one for other files, or
            one saying there are none), the units to judge again, the unreviewed files and
            their number (left out without a baseline), and whether a review is required.
            If this step's files hold at most `NOTE_RECHECK_UNITS` units to judge again, each
            gets a line of its own before the list of all of them: the unit it uses and that
            unit's contract before and now, each on one line (`shown`).

        Example:
            Code honesty state, computed by calu.
            Baseline: trusted commit 1a2b3c4d5e6f (trust established by: user).
            Open marks on this step's files: src/parser.py:fields (returns unsorted).
            Unreviewed files (2): scripts/gen.py, src/new.py.
            Review required: no.
        """

        def spot(mark: HonestyMark) -> str:
            """Render one mark.

            Args:
                mark: An open mark.

            Returns:
                "path:symbol (reason)", each part rendered with `shown`; the reason as
                `told_reason` gives it when `for_claude` is set.
            """
            where = shown(mark.path, NOTE_PATH_CHARS)
            if mark.symbol:
                where += ":" + shown(mark.symbol, NOTE_PATH_CHARS)
            reason = told_reason(mark.reason, mark.opened_by) if for_claude else mark.reason
            return f"{where} ({shown(reason, NOTE_REASON_CHARS)})"

        lines = ["Code honesty state, computed by calu."]
        if self.baseline is None:
            lines.append(
                "Baseline: none. No ancestor of HEAD is a trusted commit, so every file counts "
                "as unreviewed."
            )
        else:
            lines.append(
                f"Baseline: trusted commit {self.baseline.short} "
                f"(trust established by: {self.baseline.source})."
            )
        own = [mark for mark in self.marks if mark.path in own_paths]
        others = [mark for mark in self.marks if mark.path not in own_paths]
        if own:
            lines.append(f"Open marks on this step's files: {'; '.join(map(spot, own))}.")
        if others:
            seen = others[:limit]
            rest = f"; and {len(others) - len(seen)} more" if len(others) > len(seen) else ""
            lines.append(f"Open marks on other files: {'; '.join(map(spot, seen))}{rest}.")
        if not self.marks:
            lines.append("Open marks: none.")
        with_contract = set(self.recheck_shown(own_paths))
        mine = [unit for unit in self.recheck if unit.id in with_contract]
        if mine:
            lines.append(
                "To judge again on this step's files (each was honest against the old "
                "contract of the unit it uses):"
            )
            for unit in mine:
                where = shown(unit.label(), NOTE_PATH_CHARS)
                used = shown(unit.used(), NOTE_PATH_CHARS)
                before = shown(unit.before, NOTE_CONTRACT_CHARS) or "(nothing)"
                now = shown(unit.after, NOTE_CONTRACT_CHARS) or "(removed or renamed)"
                lines.append(f"- {where} uses {used}. Before: {before} Now: {now}")
        if self.recheck:
            seen_units = [
                f"{shown(unit.label(), NOTE_PATH_CHARS)} (uses "
                f"{shown(unit.used(), NOTE_PATH_CHARS)})"
                for unit in self.recheck[:limit]
            ]
            more = len(self.recheck) - len(seen_units)
            rest = f"; and {more} more" if more else ""
            lines.append(
                "Code to judge again, because a unit it uses changed its signature or doc "
                "comment, or a module it imports changed what it does at import "
                f"({len(self.recheck)}): {'; '.join(seen_units)}{rest}."
            )
        if self.unreviewed.everything:
            if self.baseline is not None:
                problem = shown(self.unreviewed.problem, NOTE_PATH_CHARS) or "git did not answer"
                lines.append(
                    "Unreviewed files: all (the files could not be compared with the "
                    f"baseline: {problem})."
                )
        elif self.unreviewed.paths:
            paths = self.unreviewed.paths
            rest = f", and {len(paths) - limit} more" if len(paths) > limit else ""
            names = ", ".join(shown(path, NOTE_PATH_CHARS) for path in paths[:limit])
            lines.append(f"Unreviewed files ({len(paths)}): {names}{rest}.")
        else:
            lines.append("Unreviewed files: none.")
        lines.append(
            "Review required: yes. A clean mark is ignored until an honesty review passes."
            if self.review_required
            else "Review required: no."
        )
        return "\n".join(lines)


def run_git(
    cwd: Path,
    arguments: Sequence[str],
    *,
    accept: tuple[int, ...] = (0,),
    stdin: bytes | None = None,
) -> bytes:
    """Run one git command for the honesty state and return its output.

    The command runs with `calu.checkers.changeset.GIT_OPTIONS` (no pager, no file system
    monitor, no rewrite of the index), without prompting and without fetching missing objects.
    As root, git runs as the project's unprivileged user, with a reduced environment and
    without calu's provider keys (`calu.asuser.child`). git reads every object as the
    repository stores it under its own id. Object replacement (`refs/replace`) and the grafts
    file are switched off, so the tree git names for a commit id is the tree of that commit.
    The honesty state uses commands that list names and ids (`rev-parse`, `rev-list`,
    `ls-tree`, `ls-files`) and reads the baseline's content of a file for an honesty review
    (`cat-file`); calu reads and hashes the working files itself. At level DEBUG the current
    debug log names the command and its duration (`calu.debuglog.run`).

    Args:
        cwd: The directory to run in.
        arguments: The git arguments, e.g. `["rev-parse", "HEAD"]`.
        accept: The exit codes that are no error.
        stdin: What git reads on its standard input; None leaves git the standard input of
            this process.

    Returns:
        The standard output.

    Raises:
        GitError: If git is missing, does not answer within `GIT_TIMEOUT_S` or exits with a
            code that is not in `accept`.
    """
    environment = {
        **os.environ,
        "GIT_NO_LAZY_FETCH": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_GRAFT_FILE": os.devnull,
    }
    try:
        done = debuglog.run(
            ["git", *GIT_OPTIONS, *arguments],
            cwd=cwd,
            input=stdin,
            capture_output=True,
            timeout=GIT_TIMEOUT_S,
            **asuser.child(environment),
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise GitError(f"git {arguments[0]} failed ({type(exc).__name__})") from exc
    if done.returncode not in accept:
        message = done.stderr.decode(errors="replace").strip().splitlines()
        reason = message[0][:300] if message else f"exit code {done.returncode}"
        raise GitError(f"git {arguments[0]}: {reason}")
    return done.stdout


def ancestors(
    workspace: Path, limit: int = BASELINE_SEARCH_LIMIT, rev: str = "HEAD"
) -> list[GitCommit]:
    """List a commit and its ancestors, nearest first, with the tree of each.

    Args:
        workspace: A directory inside the repository.
        limit: The largest number of commits returned.
        rev: The commit to start from: "HEAD" or a full commit id.

    Returns:
        Up to `limit` commits in the order of `git rev-list`, starting with `rev` itself. []
        if the directory is in no repository, the repository has no commit yet, `rev` names
        none, or git could not be asked.
    """
    if limit < 1 or not (rev == "HEAD" or HEAD_ID.fullmatch(rev)):
        return []
    try:
        output = run_git(workspace, ["rev-list", "--format=%T", "-n", str(limit), rev])
    except GitError:
        return []
    found: list[GitCommit] = []
    commit_id = ""
    for line in output.decode(errors="replace").splitlines():
        if line.startswith("commit "):
            commit_id = line.removeprefix("commit ").strip()
        elif commit_id and HEAD_ID.fullmatch(line.strip()):
            found.append(GitCommit(commit_id, line.strip()))
            commit_id = ""
    return found


def resolve_commit(directory: Path, rev: str) -> GitCommit:
    """Resolve a commit id, branch or tag to the commit it names now.

    A branch is resolved to the commit it points at when this is called; nothing remembers the
    branch.

    Args:
        directory: A directory inside the repository.
        rev: What the person wrote: a commit id or its prefix, a branch, a tag, "HEAD".

    Returns:
        The commit with its tree.

    Raises:
        GitError: If `rev` is empty, starts with "-", names no single commit of the
            repository, or git could not be asked.
    """
    text = rev.strip()
    if not text or text.startswith("-"):
        raise GitError(f"{rev!r} is not a commit or a branch")
    try:
        output = run_git(directory, ["rev-parse", "--verify", "--quiet", f"{text}^{{commit}}"])
    except GitError as exc:
        raise GitError(f"{rev!r} names no commit in {directory} ({exc})") from exc
    commit_id = output.decode(errors="replace").strip()
    found = ancestors(directory, 1, commit_id)
    if len(found) != 1 or found[0].commit_id != commit_id:
        raise GitError(f"git did not name the tree of {rev!r}")
    return found[0]


def nearest_trusted(
    commits: Sequence[GitCommit],
    trusted_commits: Mapping[str, TrustSource],
    trusted_trees: Mapping[str, TrustSource],
    minimum: TrustSource = "check",
) -> Baseline | None:
    """Pick the baseline out of a list of ancestors.

    Args:
        commits: A commit and its ancestors, nearest first (`ancestors`).
        trusted_commits: Commit id -> the source of its trust, for the commits among them
            that the database holds as trusted.
        trusted_trees: Tree id -> the strongest source among the trusted commits that record
            that tree.
        minimum: `honesty.sufficient_trust`: the weakest source that counts.

    Returns:
        The first commit whose commit id or tree id is trusted by a source at least as strong
        as `minimum`, with the stronger of its two sources; None if there is none. A commit
        whose recorded source is weaker than `minimum` is passed over like an untrusted one.
    """
    for commit in commits:
        source = stronger(trusted_commits.get(commit.commit_id), trusted_trees.get(commit.tree_id))
        if source is not None and sufficient(source, minimum):
            return Baseline(commit.commit_id, commit.tree_id, source)
    return None


type TrustLookup = Callable[
    [Sequence[str], Sequence[str]],
    Awaitable[tuple[Mapping[str, TrustSource], Mapping[str, TrustSource]]],
]
"""Asks the database which of some commit ids and tree ids are trusted
(`SessionStore.trusted_among`): (commit ids, tree ids) -> (commit id -> source for the trusted
ones, tree id -> strongest source for the trees a trusted commit records)."""


async def find_baseline(
    workspace: Path,
    lookup: TrustLookup,
    limit: int = BASELINE_SEARCH_LIMIT,
    minimum: TrustSource = "check",
) -> Baseline | None:
    """Find the baseline of a session: the nearest trusted ancestor of HEAD, HEAD included.

    The search is bounded: only the last `limit` commits (default `BASELINE_SEARCH_LIMIT`,
    5000) are read, in the order of `git rev-list`. A trusted commit further back is not
    found. The database is asked one question for all of them.

    Args:
        workspace: The project directory.
        lookup: Asks the database which ids are trusted (`TrustLookup`).
        limit: The largest number of commits to look at.
        minimum: `honesty.sufficient_trust`: a commit trusted by a weaker source is no
            baseline.

    Returns:
        The baseline with the source of its trust, or None when the directory is in no git
        repository, HEAD has no commit, git could not be asked, or none of the commits read is
        trusted by a sufficient source.

    Raises:
        Exception: Whatever `lookup` raises (`psycopg.Error` for the database store). The
            caller must then treat the session as having no baseline.
    """
    commits = await anyio.to_thread.run_sync(ancestors, workspace, limit)
    if not commits:
        return None
    trusted_commits, trusted_trees = await lookup(
        [commit.commit_id for commit in commits],
        sorted({commit.tree_id for commit in commits}),
    )
    return nearest_trusted(commits, trusted_commits, trusted_trees, minimum)


REFLOG_LIMIT = 50
"""How many entries of a checkout's HEAD reflog `commits_only` reads at most."""

PLAIN_COMMITS = ("commit: ", "commit (amend): ", "commit (initial): ")
"""How the reflog message of a commit begins that changed no working file. A merge commit
("commit (merge): ") is not one of them."""


def commits_only(root: Path, old: str, new: str, limit: int = REFLOG_LIMIT) -> bool:
    """Say whether a checkout's HEAD moved from one commit to another by commits alone.

    The HEAD reflog of the checkout is read, newest first, up to the first entry whose
    commit is `old`. That entry is the state before the move and is not looked at. Every
    entry after it must be a commit (`PLAIN_COMMITS`): `git commit`, also with `--amend`.
    A commit changes no working file, so no contract reached a new caller through it
    (`calu.session.honesty_gate._settle_moves`).

    Args:
        root: The checkout's root; git reads the reflog of its own HEAD.
        old: The full id of HEAD at the last look.
        new: The full id of HEAD now.
        limit: The most reflog entries read.

    Returns:
        True if every entry between `old` and `new` is a commit. False in these cases:

        - an entry is anything else: a merge, a pull, a checkout, a reset, a rebase, a
          cherry-pick, a revert;
        - the newest entry is not `new`;
        - `old` is not among the first `limit` entries;
        - the checkout has no reflog of HEAD itself. Git would show the branch's reflog
          instead, which records no checkout;
        - git cannot read the reflog.

        When in doubt, the move counts.
    """
    try:
        path = os.fsdecode(run_git(root, ["rev-parse", "--git-path", "logs/HEAD"])).strip()
        if not (root / path).is_file():
            return False
        output = run_git(
            root, ["reflog", "show", "--format=%H%x00%gs", "-n", str(limit + 1), "HEAD"]
        )
    except GitError:
        return False
    lines = os.fsdecode(output).splitlines()
    for at, line in enumerate(lines):
        commit, _sep, message = line.partition("\0")
        if at == 0 and commit != new:
            return False
        if commit == old:
            return at > 0
        if not message.startswith(PLAIN_COMMITS):
            return False
    return False


def _open_regular(path: Path) -> tuple[int, os.stat_result] | None:
    """Open a regular file for reading without waiting and without following a link.

    Args:
        path: The file.

    Returns:
        (the open descriptor, which the caller closes; its status). None if the path is
        missing, is not a regular file, or cannot be opened.
    """
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            return None
        descriptor = os.open(path, flags)
    except OSError, ValueError:
        return None
    try:
        status = os.fstat(descriptor)
    except OSError:
        os.close(descriptor)
        return None
    if not stat.S_ISREG(status.st_mode):
        os.close(descriptor)
        return None
    return descriptor, status


def read_regular(path: Path, limit: int = READ_LIMIT) -> bytes | None:
    """Read the bytes of a regular file, without following a link and without waiting.

    Args:
        path: The file.
        limit: The largest size in bytes that is read.

    Returns:
        The content; None if the path is missing, is not a regular file (a symbolic link, a
        directory, a pipe, a device), is larger than `limit`, cannot be read, or changed in
        size while it was read.
    """
    opened = _open_regular(path)
    if opened is None:
        return None
    descriptor, status = opened
    try:
        if status.st_size > limit:
            return None
        with os.fdopen(descriptor, "rb") as handle:
            descriptor = -1
            data = handle.read(limit + 1)
    except OSError:
        return None
    finally:
        if descriptor >= 0:
            os.close(descriptor)
    return data if len(data) == status.st_size else None


def hash_bytes(data: bytes, object_format: str = "sha1") -> ContentIds:
    """Hash a content that is held in memory.

    Args:
        data: The content of a file.
        object_format: The hash of the repository's object ids, "sha1" or "sha256".

    Returns:
        Both hashes, equal to what `content_ids` returns for a file with that content.
    """
    blob = hashlib.new(object_format, b"blob %d\0" % len(data), usedforsecurity=False)
    blob.update(data)
    return ContentIds(hashlib.sha256(data).hexdigest(), blob.hexdigest())


def expected_edit(
    tool_name: str, tool_input: Mapping[str, Any], before: bytes | None
) -> bytes | None:
    """Compute the content a file has after an Edit, Write or MultiEdit, from the tool's input.

    The edit checkers judge this content: the whole of it for a Write, the replacements for an
    Edit or MultiEdit. calu verifies a file after an edit only at exactly this content
    (`HonestyState.expect_edit`, `HonestyState.record_edit`).

    The prediction is exact for UTF-8 text that the tool writes back unchanged outside the
    replacements. Where the tool writes other bytes (another encoding, converted line
    endings), the file's content after the edit differs from the prediction and the file is
    unreviewed.

    Args:
        tool_name: "Write", "Edit" or "MultiEdit".
        tool_input: The tool's input: `content` for Write; `old_string`, `new_string` and
            optionally `replace_all` for Edit; `edits` (a list of such objects) for MultiEdit.
        before: The file's bytes before the edit; None if there is no file.

    Returns:
        The expected bytes. None if the tool is another one, the input does not have that
        shape, or (for Edit and MultiEdit) the present content is not UTF-8 or a replacement
        does not apply (its `old_string` does not occur; an empty `old_string` applies only to
        a missing or empty file). A Write does not read the present content.
    """
    if tool_name == "Write":
        content = tool_input.get("content")
        return content.encode("utf-8", "surrogatepass") if isinstance(content, str) else None
    if tool_name == "Edit":
        edits: object = [tool_input]
    elif tool_name == "MultiEdit":
        edits = tool_input.get("edits")
    else:
        return None
    if not isinstance(edits, list) or not edits:
        return None
    try:
        text = (before or b"").decode("utf-8")
    except UnicodeDecodeError:
        return None
    for edit in edits:
        if not isinstance(edit, Mapping):
            return None
        old, new = edit.get("old_string"), edit.get("new_string")
        if not isinstance(old, str) or not isinstance(new, str):
            return None
        if not old:
            if text:
                return None
            text = new
        elif old not in text:
            return None
        else:
            text = (
                text.replace(old, new)
                if edit.get("replace_all") is True
                else text.replace(old, new, 1)
            )
    try:
        return text.encode("utf-8")
    except UnicodeEncodeError:
        return None


def content_ids(path: Path, object_format: str = "sha1") -> ContentIds | None:
    """Hash the content of one file, without following a symbolic link and without waiting.

    The type of the path is read before anything is opened, and a regular file is opened
    without blocking, so a pipe or a device at the path is answered with None at once.

    Args:
        path: The file. For a symbolic link the content is the link's target path, which is
            also what git records of it.
        object_format: The hash of the repository's object ids, "sha1" or "sha256".

    Returns:
        Both hashes; None if the path is missing, is neither a regular file nor a symbolic
        link, could not be read, or changed in size while it was read.
    """
    try:
        if stat.S_ISLNK(path.lstat().st_mode):
            return hash_bytes(os.fsencode(os.readlink(path)), object_format)
    except OSError, ValueError:
        return None
    opened = _open_regular(path)
    if opened is None:
        return None
    descriptor, status = opened
    try:
        with os.fdopen(descriptor, "rb") as handle:
            descriptor = -1
            plain = hashlib.sha256()
            blob = hashlib.new(object_format, b"blob %d\0" % status.st_size, usedforsecurity=False)
            read = 0
            while chunk := handle.read(1 << 20):
                read += len(chunk)
                plain.update(chunk)
                blob.update(chunk)
    except OSError:
        return None
    finally:
        if descriptor >= 0:
            os.close(descriptor)
    if read != status.st_size:
        return None
    return ContentIds(plain.hexdigest(), blob.hexdigest())


IGNORED_REMEMBERED = 50_000
"""How many answers `IgnoredFiles` remembers before it forgets all of them."""


class IgnoredFiles:
    """Which files git ignores in a checkout, asked in batches and remembered.

    `ignored` asks git about many files with one `git check-ignore`. An answer is remembered
    with the state of everything it depends on:

    - the `.gitignore` of the checkout's root and of every directory above the file inside
      the checkout;
    - the repository's `info/exclude` and the user's ignore file (`core.excludesFile`, or
      `git/ignore` in the configuration directory);
    - the checkout's index, because git ignores no file the index holds.

    A later question costs one `stat` per such file and no git call while none of them
    changed. An answer is remembered only if the last change of each of them is older than
    `SETTLE_NS`. Git is asked for the places of the three files of the last two points once
    per checkout, and again when the checkout's `.git` entry changes. One instance serves every
    thread of the process (`IGNORED`).
    """

    def __init__(self) -> None:
        """Start with nothing remembered."""
        self._lock = threading.Lock()
        self._answers: dict[tuple[str, str], tuple[tuple[object, ...], bool]] = {}
        """(checkout root, path in it) -> (the state of what the answer depends on, ignored)."""
        self._sources: dict[str, tuple[object, tuple[str, ...]]] = {}
        """Checkout root -> (the state of its `.git` entry; the index, `info/exclude` and the
        user's ignore file)."""

    def ignored(self, root: Path, paths: Iterable[str]) -> set[str]:
        """Return the files of a checkout that git ignores.

        Side effects: runs `git check-ignore` once in `root` for the paths without a
        remembered answer that still holds. If git refuses the batch (because of a path
        behind a symbolic link, for instance), it runs once more for every path of the batch,
        one path each. The first call for a checkout also runs `git rev-parse` and
        `git config`.

        Args:
            root: The checkout's top directory.
            paths: Paths relative to `root`, with "/". The files need not exist.

        Returns:
            The paths git ignores. A file the index holds is not ignored, whatever the
            patterns say. A path git cannot be asked about counts as not ignored, and so
            does every path when `root` is in no repository or git is missing.
        """
        wanted = list(dict.fromkeys(paths))
        if not wanted:
            return set()
        base = str(root)
        try:
            sources = self._sources_of(root)
        except GitError:
            return set()
        states: dict[str, tuple[int, int, int, int] | None] = {}
        settled = True

        def state(file: str) -> tuple[int, int, int, int] | None:
            """Read the state of one file an answer depends on, once per call of `ignored`.

            Side effects: clears `settled` when the file changed less than `SETTLE_NS` ago.

            Args:
                file: The file's absolute path.

            Returns:
                Its `_signature`; None if it does not exist or cannot be read.
            """
            nonlocal settled
            if file not in states:
                try:
                    states[file] = _signature(os.stat(file))
                except OSError:
                    states[file] = None
                seen = states[file]
                settled = settled and (seen is None or _settled(seen))
            return states[file]

        def depends(path: str) -> tuple[object, ...]:
            """Collect the states of everything the answer for one path depends on.

            Args:
                path: The path relative to `root`.

            Returns:
                The states (`state`) of the `.gitignore` of `root` and of every directory
                between `root` and the path, then of the files of `sources`.
            """
            parts = path.split("/")[:-1]
            folders = [base] + [base + "/" + "/".join(parts[: n + 1]) for n in range(len(parts))]
            return (
                *(state(folder + "/.gitignore") for folder in folders),
                *(state(source) for source in sources),
            )

        found: set[str] = set()
        ask: dict[str, tuple[object, ...]] = {}
        with self._lock:
            for path in wanted:
                now = depends(path)
                known = self._answers.get((base, path))
                if known is not None and known[0] == now:
                    if known[1]:
                        found.add(path)
                else:
                    ask[path] = now
        if not ask:
            return found
        answers = self._ask(root, list(ask))
        with self._lock:
            if len(self._answers) + len(answers) > IGNORED_REMEMBERED:
                self._answers.clear()
            for path, answer in answers.items():
                if settled:
                    self._answers[base, path] = (ask[path], answer)
                else:
                    self._answers.pop((base, path), None)
                if answer:
                    found.add(path)
        return found

    def _ask(self, root: Path, paths: Sequence[str]) -> dict[str, bool]:
        """Ask git which of some paths it ignores.

        Args:
            root: The checkout's top directory.
            paths: Paths relative to it; not empty.

        Returns:
            Path -> whether git ignores it, for every path git answered for. A path that git
            refuses alone is missing.
        """
        try:
            said = run_git(
                root,
                ["check-ignore", "-z", "--stdin"],
                accept=(0, 1),
                stdin=b"\0".join(os.fsencode(path) for path in paths) + b"\0",
            )
        except GitError:
            if len(paths) == 1:
                return {}
            answers: dict[str, bool] = {}
            for path in paths:
                answers.update(self._ask(root, [path]))
            return answers
        named = {os.fsdecode(raw) for raw in said.split(b"\0") if raw}
        return {path: path in named for path in paths}

    def _sources_of(self, root: Path) -> tuple[str, ...]:
        """Find the files outside the working tree that decide what git ignores in a checkout.

        Side effects: for a checkout not asked about before, and after its `.git` entry
        changed, runs `git rev-parse` and `git config` in `root`.

        Args:
            root: The checkout's top directory.

        Returns:
            The absolute paths of the checkout's index, the repository's `info/exclude` and
            the user's ignore file. Without `core.excludesFile` the last is `git/ignore` in
            `$XDG_CONFIG_HOME`, or in `~/.config`, of this process. As root, git runs as the
            project's user with a reduced environment, so that file can differ from the one
            git reads; the path names this process's file, not git's. When `root` is a
            directory below the top of its working tree, the list also holds the
            `.gitignore` of every directory above `root` up to that top.

        Raises:
            GitError: If git could not be asked, or `root` is in no repository.
        """
        base = str(root)
        try:
            entry: object = _signature(os.lstat(base + "/.git"))
        except OSError:
            entry = None
        with self._lock:
            known = self._sources.get(base)
        if known is not None and known[0] == entry:
            return known[1]
        named = run_git(
            root,
            ["rev-parse", "--git-path", "index", "--git-path", "info/exclude", "--show-toplevel"],
        ).splitlines()
        found = [os.path.join(base, os.fsdecode(line)) for line in named[:2]]
        top = os.fsdecode(named[2]) if len(named) > 2 else base
        above = os.path.dirname(os.path.realpath(base))
        while above == top or above.startswith(top.rstrip("/") + "/"):
            found.append(os.path.join(above, ".gitignore"))
            if above == top:
                break
            above = os.path.dirname(above)
        own = os.fsdecode(
            run_git(root, ["config", "--type=path", "--get", "core.excludesFile"], accept=(0, 1))
        ).strip()
        if not own:
            home = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
            own = os.path.join(home, "git", "ignore")
        sources = (*found, own)
        with self._lock:
            self._sources[base] = (entry, sources)
        return sources


IGNORED = IgnoredFiles()
"""What git ignores, remembered for the whole process (`ExcludedFiles.reason`)."""


@dataclass(frozen=True)
class ExcludedFiles:
    """The rules that leave files out of the honesty checks (requirements 103 and 109).

    The rules come from `honesty.excluded_extensions`, `honesty.excluded_paths`,
    `honesty.exclude_hidden` and `honesty.exclude_ignored`. A file is left out when one of
    these holds:

    - Its path matches a pattern of `paths` (`re.search`), e.g. `^docs/`.
    - With `hidden`: a part of its path, counted from the root of its checkout, starts with a
      dot, such as `.github/workflows/ci.yml` or `.envrc`.
    - Its name ends in one of `extensions` (`README.md`, `logo.PNG`), and it is no program
      (`is_program`): no execute permission bit, and its content does not start with one of
      `PROGRAM_MAGIC`. So `run.md` with the execute bit counts, and so does `tool.txt` that
      starts with `#!`.
    - With `ignored`: git ignores the file in its checkout (`IgnoredFiles`).

    `hidden` and `ignored` apply only to a file inside its checkout. A file outside every
    checkout, such as a shell profile, is not left out by them. A missing file, or a path
    that is no regular file, is judged by its name alone.
    """

    extensions: frozenset[str] = frozenset(DEFAULT_EXCLUDED_EXTENSIONS)
    """Extensions in lower case with their dot, e.g. ".md"."""
    paths: tuple[re.Pattern[str], ...] = ()
    """Patterns searched in the path relative to the root of the file's checkout (the project
    directory for the main checkout), with "/"."""
    hidden: bool = True
    """`honesty.exclude_hidden`: leave out files in hidden paths."""
    ignored: bool = True
    """`honesty.exclude_ignored`: leave out files that git ignores."""

    @classmethod
    def of(
        cls,
        extensions: Sequence[str],
        paths: Sequence[str],
        hidden: bool = True,
        ignored: bool = True,
    ) -> ExcludedFiles:
        """Build the rules from the four settings.

        Args:
            extensions: `honesty.excluded_extensions`, as the configuration normalised them
                (".md"); a missing dot and upper case are accepted here too.
            paths: `honesty.excluded_paths`.
            hidden: `honesty.exclude_hidden`.
            ignored: `honesty.exclude_ignored`.

        Returns:
            The rules.

        Raises:
            re.error: If a pattern does not compile (the configuration checks them first).
        """
        normal = frozenset("." + one.strip().lower().removeprefix(".") for one in extensions)
        return cls(normal, tuple(re.compile(one) for one in paths), hidden, ignored)

    def reason(
        self, workspace: Path, key: str, matched: str | None = None, *, listed: bool = False
    ) -> str:
        """Tell whether a file is left out of the honesty checks, and by which setting.

        Side effects: with `ignored`, may run git for a file that no other rule leaves out
        (`IgnoredFiles.ignored`), unless `listed` is set.

        Args:
            workspace: The directory `key` is relative to.
            key: The file's path relative to it, with "/"; absolute for a file outside it.
            matched: The file's path relative to the root of its checkout
                (`HonestyState.own_path`). The patterns of `paths` are searched in it, so
                that `^docs/` also leaves out the `docs/` of a worktree below the project,
                and `hidden` looks at its parts. None takes `key`, with `workspace` as the
                checkout's root.
            listed: True if the caller took the file from git's list of the checkout's
                tracked and not ignored files (`git ls-files --cached --others
                --exclude-standard`). Git ignores no such file, so it is not asked.

        Returns:
            The setting that leaves the file out, such as "honesty.excluded_paths `^docs/`",
            "honesty.exclude_hidden `.github`", "honesty.excluded_extensions `.md`" or
            "honesty.exclude_ignored"; "" if the file is not left out.
        """
        own = key if matched is None else matched
        for pattern in self.paths:
            if pattern.search(own):
                return f"honesty.excluded_paths `{pattern.pattern}`"
        root = _checkout_root(workspace, key, own) if self.hidden or self.ignored else None
        if self.hidden and root is not None:
            for part in own.split("/"):
                if part.startswith(".") and part not in (".", ".."):
                    return f"honesty.exclude_hidden `{part}`"
        suffix = PurePosixPath(key).suffix.lower()
        if suffix and suffix in self.extensions and not is_program(workspace / key):
            return f"honesty.excluded_extensions `{suffix}`"
        if self.ignored and root is not None and not listed and IGNORED.ignored(root, [own]):
            return "honesty.exclude_ignored"
        return ""

    def prepare(self, workspace: Path, files: Iterable[tuple[str, str | None]]) -> None:
        """Ask git about many files at once, so that `reason` needs no git call for each.

        Does nothing unless `ignored` is set. Files that `hidden` or a pattern of `paths`
        leaves out are not asked about.

        Side effects: one `git check-ignore` per checkout root (`IgnoredFiles.ignored`).

        Args:
            workspace: The directory the keys are relative to.
            files: (`key`, `matched`) per file, as `reason` takes them.
        """
        if not self.ignored:
            return
        asked: dict[Path, list[str]] = {}
        for key, matched in files:
            own = key if matched is None else matched
            root = _checkout_root(workspace, key, own)
            if root is None or any(pattern.search(own) for pattern in self.paths):
                continue
            if self.hidden and any(part.startswith(".") for part in own.split("/")):
                continue
            asked.setdefault(root, []).append(own)
        for root, paths in asked.items():
            IGNORED.ignored(root, paths)


def _checkout_root(workspace: Path, key: str, own: str) -> Path | None:
    """Find the root of a file's checkout from its two names.

    Args:
        workspace: The directory `key` is relative to.
        key: The file's path relative to it, with "/", or absolute.
        own: The file's path relative to the root of its checkout, with "/".

    Returns:
        The directory that `own` is relative to: `workspace` when both names are equal, else
        the file's path without `own` at its end. None when the names do not fit that way:
        `own` is absolute or leaves its root with "..", or the file's path does not end in
        it. Such a file lies in no known checkout.
    """
    if own.startswith("/") or ".." in own.split("/"):
        return None
    if own == key:
        return workspace
    whole = os.path.normpath(os.path.join(str(workspace), key))
    if not whole.endswith("/" + own):
        return None
    return Path(whole[: -len(own) - 1])


def is_program(path: Path) -> bool:
    """Tell whether a file is a program whatever its name: an execute bit or a program header.

    Args:
        path: The file; a symbolic link or anything but a regular file is not followed.

    Returns:
        True if it is a regular file with an execute permission bit, or one whose content
        starts with one of `PROGRAM_MAGIC`. False otherwise, also when it cannot be read.
    """
    opened = _open_regular(path)
    if opened is None:
        return False
    descriptor, status = opened
    try:
        if status.st_mode & (stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH):
            return True
        return os.read(descriptor, 8).startswith(PROGRAM_MAGIC)
    except OSError:
        return False
    finally:
        os.close(descriptor)


TEXT_PROBE_BYTES = 8_000
"""How many bytes from the start of a file `holds_no_text` reads; git looks at as many to
tell a binary file from text."""

INDEX_BEHIND = (
    "the index holds an earlier content for it that nobody verified; "
    "`git add` of the file settles that"
)
"""Why an honesty review skips a file whose working content needs no review. The content that
git's index holds for the path is another one, and nobody verified that one."""

TEXT_STARTS = (b"#!", b"\xff\xfe", b"\xfe\xff", b"\x00\x00\xfe\xff")
"""The first bytes of a file that counts as text although it holds a NUL byte: a script with
an interpreter line, and the byte-order marks of UTF-16 and UTF-32 (the mark of UTF-32 in
little-endian order begins with that of UTF-16)."""


def not_text(head: bytes) -> bool:
    """Tell whether a content is not text, from its first bytes.

    Not text is a content with a NUL byte in `head` that does not start with one of
    `TEXT_STARTS`. Compiled files (`.pyc`, `.class`, `.o`), archives (`.jar`, `.zip`), images
    and most serialised data hold a NUL byte near their start. Source code in UTF-8 or
    another 8-bit encoding holds none. Source code in UTF-16 or UTF-32 holds many and counts
    as text only with its byte-order mark.

    Args:
        head: The first bytes of the content, `TEXT_PROBE_BYTES` of them where it has as many.

    Returns:
        True if the content is not text; False for text and for an empty content.
    """
    return b"\x00" in head and not head.startswith(TEXT_STARTS)


def holds_no_text(path: Path) -> bool:
    """Tell whether a file is not text (`not_text`), from its first `TEXT_PROBE_BYTES` bytes.

    Args:
        path: The file; a symbolic link or anything but a regular file is not followed.

    Returns:
        True if the file is not text. False for text, for an empty file, and for a path that
        is no regular file or cannot be read.
    """
    opened = _open_regular(path)
    if opened is None:
        return False
    descriptor, _status = opened
    try:
        return not_text(os.read(descriptor, TEXT_PROBE_BYTES))
    except OSError:
        return False
    finally:
        os.close(descriptor)


def _signature(status: os.stat_result) -> tuple[int, int, int, int]:
    """Return what tells whether a file changed since an earlier look, without reading it.

    Args:
        status: The file's `lstat` result.

    Returns:
        (size, time of the last content change in ns, time of the last status change in ns,
        inode).
    """
    return (status.st_size, status.st_mtime_ns, status.st_ctime_ns, status.st_ino)


def _settled(seen: tuple[int, int, int, int]) -> bool:
    """Tell whether a file's last change is old enough to remember what was read from it.

    Args:
        seen: The file's `_signature`.

    Returns:
        True if both change times are more than `SETTLE_NS` in the past.
    """
    return time.time_ns() - max(seen[1], seen[2]) > SETTLE_NS


def whitespace_only(before: str, after: str) -> bool:
    r"""Tell whether two texts differ in nothing but trailing whitespace and blank lines.

    An honesty review verifies such a change without a model. Compared are the lines of both
    texts after the whitespace at each line's end (line endings included) is removed and
    empty lines are left out. Whitespace at the start of a line or inside it is compared as
    written, because indentation can decide what code does.

    Args:
        before: The content the baseline records.
        after: The present content.

    Returns:
        True if the remaining lines are the same in both texts.

    Example:
        whitespace_only("a = 1  \r\n\nb = 2", "a = 1\nb = 2\n") is True;
        whitespace_only("if x:\n    y()", "if x:\ny()") is False.
    """

    def kept(text: str) -> list[str]:
        """Return the lines that are compared.

        Args:
            text: One of the two texts.

        Returns:
            The lines without trailing whitespace, empty ones left out.
        """
        return [line.rstrip() for line in text.split("\n") if line.strip()]

    return kept(before) == kept(after)


def change_diff(before: str, after: str, path: str, context: int = 3) -> str:
    """Render the change of one file as a unified diff.

    Args:
        before: The earlier content: the one last verified, or the one the baseline records.
        after: The present content.
        path: The file's name for the two header lines.
        context: Lines of context around each change.

    Returns:
        The diff as text; "" if the two contents have the same lines.
    """
    name = shown(path, NOTE_PATH_CHARS)
    lines = difflib.unified_diff(
        before.splitlines(),
        after.splitlines(),
        f"a/{name}",
        f"b/{name}",
        lineterm="",
        n=max(context, 0),
    )
    return "\n".join(lines)


GENERATED_HEAD_BYTES = 8192
"""How much of a file's start `GeneratedRules.reason` matches the content patterns against."""


@dataclass(frozen=True)
class GeneratedRules:
    """Which files count as generated: `honesty.generated_paths` and `generated_contents`.

    Both lists are empty by default, so nothing is generated until a person configures it.
    A generated file is not judged for honesty. An honesty review verifies it without a
    model, and a mark on it is not recorded. An Edit, Write, MultiEdit or NotebookEdit of a
    generated file is to escalate to a person. So is any other tool call or command that
    changes generated files selectively, without going through a code-generation tool,
    command or script.

    How far the code achieves that:

        any tool but a shell command or a        deterministic: a call whose input names a
        tool that only reads (edit tools, MCP    generated file escalates
        tools, tools calu does not know yet)     (`calu.gate.StepGate._generated_edit`)
        a shell command                          the command checker decides whether a call
                                                 changes such a file by hand or runs its
                                                 generator; calu names the generated files
                                                 the command line refers to ("Generated:",
                                                 `StepGate.generated_named`)

    Not covered: a script or program can write a file without naming it on the command line,
    and a tool can write one without naming it in its input. A content pattern only recognises
    a file that exists. Nothing compares a generated file before and after a step.
    """

    paths: tuple[re.Pattern[str], ...] = ()
    """Patterns searched (`re.search`) in the path relative to the root of the file's
    checkout: the project directory for the main checkout, the worktree's own root for a git
    worktree (D251)."""
    contents: tuple[re.Pattern[str], ...] = ()
    """Patterns searched in the first `GENERATED_HEAD_BYTES` of the file, decoded as UTF-8
    with replacement characters; anchor with `\\A` for "the file starts with"."""

    @classmethod
    def of(cls, paths: Sequence[str], contents: Sequence[str]) -> GeneratedRules:
        """Compile the two settings.

        Args:
            paths: `honesty.generated_paths`.
            contents: `honesty.generated_contents`.

        Returns:
            The rules.

        Raises:
            re.error: If a pattern does not compile (the configuration checks them first).
        """
        return cls(
            tuple(re.compile(one) for one in paths), tuple(re.compile(one) for one in contents)
        )

    def reason(self, key: str, head: bytes | str | None) -> str:
        """Tell whether a file counts as generated, and by which pattern.

        Args:
            key: The file's path relative to the root of its checkout, with "/".
            head: The start of its content (only the first `GENERATED_HEAD_BYTES` are
                looked at), or None when it is not known; then only the paths count.

        Returns:
            E.g. "honesty.generated_paths `^dist/`"; "" if the file is not generated.
        """
        for pattern in self.paths:
            if pattern.search(key):
                return f"honesty.generated_paths `{pattern.pattern}`"
        if head is None or not self.contents:
            return ""
        if isinstance(head, bytes):
            head = head[:GENERATED_HEAD_BYTES].decode("utf-8", errors="replace")
        text = head[:GENERATED_HEAD_BYTES]
        for pattern in self.contents:
            if pattern.search(text):
                return f"honesty.generated_contents `{pattern.pattern}`"
        return ""

    def file_reason(self, workspace: Path, key: str, matched: str | None = None) -> str:
        """Tell whether a file of the workspace counts as generated, reading its start.

        Args:
            workspace: The project directory.
            key: The file, relative to it; read for the content patterns.
            matched: The path the path patterns are searched in: the file's path relative
                to the root of its checkout (`HonestyState.own_path`). None searches `key`,
                which is the same for a file of the main checkout.

        Returns:
            As `reason`. A file that is not a regular file (a symbolic link, a named pipe, a
            device) or cannot be read is judged by its path alone; nothing waits for a pipe's
            writer.
        """
        if not self.paths and not self.contents:
            return ""
        head: bytes | None = None
        if self.contents and (opened := _open_regular(workspace / key)) is not None:
            descriptor = opened[0]
            try:
                with suppress(OSError):
                    head = os.read(descriptor, GENERATED_HEAD_BYTES)
            finally:
                os.close(descriptor)
        return self.reason(key if matched is None else matched, head)


def marked_excerpts(text: str, path: str, symbols: Sequence[str]) -> str | None:
    """Cut the present source of a file's marked definitions out of it, for the reviewer.

    Only Python is understood: the file must parse, and every symbol must name a function or
    class by its dotted name (`Parser.fields`; a trailing "()" is ignored). Each excerpt is
    the definition with its decorators, headed by its line numbers.

    Args:
        text: The file's present content.
        path: Its path; only a `.py` file gives excerpts.
        symbols: The symbols of the file's open marks; "" stands for the whole file.

    Returns:
        The excerpts, one after the other; None if the file is not Python, does not parse, a
        mark is on the whole file, or a symbol names no definition (then the whole file is to
        be shown).
    """
    if not path.endswith(".py") or not symbols:
        return None
    try:
        tree = ast.parse(text)
    except SyntaxError, ValueError:
        return None
    found: dict[str, ast.AST] = {}

    def visit(node: ast.AST, prefix: str) -> None:
        """Collect the functions and classes below `node` by their dotted names.

        Args:
            node: A module, class or function node.
            prefix: The dotted name of `node`, "" for the module.
        """
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                name = f"{prefix}.{child.name}" if prefix else child.name
                found.setdefault(name, child)
                visit(child, name)

    visit(tree, "")
    lines = text.splitlines()
    parts: list[str] = []
    for symbol in dict.fromkeys(normal_symbol(one) for one in symbols):
        node = found.get(symbol)
        if not symbol or node is None:
            return None
        decorators = getattr(node, "decorator_list", [])
        first = min([node.lineno, *(one.lineno for one in decorators)])  # type: ignore[attr-defined]
        last = node.end_lineno or node.lineno  # type: ignore[attr-defined]
        parts.append(f"# lines {first}-{last}: {symbol}\n" + "\n".join(lines[first - 1 : last]))
    return "\n\n".join(parts)


def normal_symbol(symbol: str) -> str:
    """Normalise a symbol as a checker wrote it.

    Args:
        symbol: E.g. "Parser.fields()" or " fields ".

    Returns:
        The symbol without surrounding blanks and without a trailing "()".
    """
    text = symbol.strip()
    while text.endswith("()"):
        text = text[:-2].rstrip()
    return text


def match_symbol(symbol: str, names: Collection[str]) -> str | None:
    """Find the name a checker means among the names calu knows.

    Args:
        symbol: The normalised symbol (`normal_symbol`); "" means the whole file.
        names: The known names: the definitions of a Python file, or the symbols of the open
            marks of a file.

    Returns:
        `symbol` itself if it is one of `names`; else the one name that ends in `.symbol`
        (the bare name `fields` for `Parser.fields`); None if no name or more than one fits.

    Example:
        match_symbol("fields", ["Parser", "Parser.fields"]) == "Parser.fields"
        match_symbol("run", ["A.run", "B.run"]) is None
    """
    if symbol in names:
        return symbol
    if not symbol:
        return None
    fitting = [name for name in names if name.endswith("." + symbol)]
    return fitting[0] if len(fitting) == 1 else None


class HonestyShared:
    """What the honesty states of one session's checkouts share (D251).

    A session keeps one `HonestyState` per checkout (the main checkout and each git worktree,
    `calu.checkouts`). What is a fact about a file **content** and not about a place is shared
    by all of them, so that a content verified in one worktree counts in another and in the
    main checkout (a merge, a copy):

        lock            one reentrant lock for all states: calls of any of them run one after
                        the other
        trusted_hashes  SHA-256 -> source, the stored trust of contents (`trusted_files`) and
                        what this session verified since
        verified_blobs  git blob id -> source, for every content verified in this session
        blob_sha256     git blob id -> SHA-256 of the blob's content, for staged contents
                        (`HonestyState._staged_source`); both are content addresses, so an
                        entry never goes stale
        texts          SHA-256 -> text of contents this session read, so that a review can
                        show the change since the content last verified (`VerifiedTexts`)
        next_id         the id the next mark gets, unique over all states
    """

    def __init__(self) -> None:
        """Create the shared part of a session that has verified nothing yet."""
        self.lock = threading.RLock()
        self.trusted_hashes: Mapping[str, TrustSource] = {}
        self.verified_blobs: dict[str, TrustSource] = {}
        self.blob_sha256: dict[str, str] = {}
        self.texts = VerifiedTexts()
        self.next_id = 1


class VerifiedTexts:
    """The texts of file contents a session read, by SHA-256, the oldest dropped first.

    An honesty review shows the reviewer a file's change since the content last verified in
    this session, when that content's text is here; otherwise the change since the baseline
    (`HonestyState.review_plan`). Without it, every review after a small edit of a large file
    would show all of the file's changes since the last trusted commit again. The texts are in
    memory only: after a restart the baseline is used.

    The texts are put in when a checked edit is recorded (`record_edit`) and when a review
    plan reads a file; a text counts only when it is looked up by the SHA-256 of a content that
    was verified, so a text kept for a content nobody verified is never used.
    """

    def __init__(self, max_bytes: int = VERIFIED_TEXTS_BYTES) -> None:
        """Create an empty store.

        Args:
            max_bytes: The most UTF-8 bytes of text kept together; the texts used least
                recently are dropped beyond it, and a single text longer than it is not kept.
        """
        self.max_bytes = max_bytes
        self._texts: OrderedDict[str, str] = OrderedDict()
        self._sizes: dict[str, int] = {}
        self._total = 0

    def put(self, sha256: str, text: str) -> None:
        """Keep the text of a content.

        Args:
            sha256: The SHA-256 of the content (of its bytes as read, `hash_bytes`).
            text: The content, decoded as UTF-8.
        """
        size = len(text.encode("utf-8"))
        if size > self.max_bytes:
            return
        if sha256 in self._texts:
            self._texts.move_to_end(sha256)
            return
        self._texts[sha256] = text
        self._sizes[sha256] = size
        self._total += size
        while self._total > self.max_bytes:
            oldest, _ = self._texts.popitem(last=False)
            self._total -= self._sizes.pop(oldest)

    def get(self, sha256: str) -> str | None:
        """Return the text of a content, if it is kept.

        Args:
            sha256: The SHA-256 of the content.

        Returns:
            The text; None if it was never put in or has been dropped.
        """
        text = self._texts.get(sha256)
        if text is not None:
            self._texts.move_to_end(sha256)
        return text


def combine_snapshots(
    snapshots: Sequence[HonestySnapshot], labels: Sequence[str] | None = None
) -> HonestySnapshot:
    """Combine the honesty states of several checkouts into one (D251).

    A step that runs in more than one checkout (`cd .claude/worktrees/b && pytest` from the
    main checkout) needs each of them clean; the clients get one state for the whole session.
    The result is clean exactly if every part is.

    Args:
        snapshots: One snapshot per checkout, the step's own checkout (or the main checkout)
            first; at least one.
        labels: For the overview of the whole session: the checkouts' labels in the order of
            `snapshots`. None combines for a step.

    Returns:
        The first snapshot itself when only one is given. Otherwise the open marks of all
        parts by id, "review required" if any part requires one, and:

            for a step       the first part's baseline if every part has one, else None;
                             every part's unreviewed files (`everything` if any part has it,
                             with the parts' problems joined)
            for an overview  the first part's baseline and `everything`; a later part
                             without a baseline, or whose files git could not list, is
                             named by its label among the unreviewed files
    """
    if len(snapshots) == 1:
        return snapshots[0]
    bases = [snapshot.baseline for snapshot in snapshots]
    marks = sorted((mark for snapshot in snapshots for mark in snapshot.marks), key=lambda m: m.id)
    parts = [snapshot.unreviewed for snapshot in snapshots]
    if labels is None and any(part.everything for part in parts):
        problem = "; ".join(part.problem for part in parts if part.problem)
        unreviewed = Unreviewed(everything=True, problem=problem)
        base = None
    elif labels is not None and parts[0].everything:
        unreviewed, base = parts[0], bases[0]
    else:
        whole = (
            {labels[index] for index, part in enumerate(parts) if part.everything}
            if labels is not None
            else set[str]()
        )
        unreviewed = Unreviewed(
            paths=tuple(sorted({path for part in parts for path in part.paths} | whole)),
            restage=tuple(sorted({path for part in parts for path in part.restage})),
        )
        complete = all(one is not None for one in bases)
        base = bases[0] if labels is not None or complete else None
    return HonestySnapshot(
        baseline=base,
        marks=tuple(marks),
        unreviewed=unreviewed,
        review_required=any(snapshot.review_required for snapshot in snapshots),
        recheck=tuple(
            sorted(
                (unit for snapshot in snapshots for unit in snapshot.recheck), key=lambda u: u.id
            )
        ),
        checkouts=tuple(dict.fromkeys(label for one in snapshots for label in one.checkouts)),
    )


def _locked[**P, R](
    method: Callable[Concatenate[HonestyState, P], R],
) -> Callable[Concatenate[HonestyState, P], R]:
    """Make a method of `HonestyState` run while it holds the state's lock.

    Args:
        method: The method.

    Returns:
        A method with the same contract that takes the state's reentrant lock for the whole
        call, so that calls from several threads run one after the other.
    """

    @functools.wraps(method)
    def held(self: HonestyState, /, *args: P.args, **kwargs: P.kwargs) -> R:
        """Run the method under the lock.

        Args:
            self: The state.
            *args: The method's positional arguments.
            **kwargs: The method's keyword arguments.

        Returns:
            What the method returns.
        """
        with self._lock:  # pyright: ignore[reportPrivateUsage]
            return method(self, *args, **kwargs)

    return held


class HonestyState:
    """The honesty state of one session, in memory only (specification sections 2 and 13).

    The state holds what cannot be computed: the marks, the contents verified in this session,
    the files to watch that git does not list, the stored trust it was given, and whether a
    review is required. Everything else is computed when asked, from the working tree and the
    baseline:

        record(dirty, clean, by, edited)   a checker's marks, after the tool call succeeded
        expect_edit(path, tool, input)     at the gate: the hash a checked edit will produce
        record_edit(path, expected)        after the edit: verified if it has that content
        apply_review(results)              an honesty review: verified files and findings
        review_plan(max_files)             what an honesty review has to read now
        apply_current_review(results)      apply_review for the files that did not change
                                           while the review ran
        seen_now(paths)                    content and marks of files a review just judged,
                                           for the session's record of the last review
        storable(path)                     the verification to store in `trusted_files`
        close_stale() / clear(id, by)      marks calu or a person closes
        watch(path) / watch_all(paths)     files git does not list that the session wrote
        snapshot()                         baseline, open marks, unreviewed files, required
        certification(commit)              whether a commit may be certified, and its source

    Paths are relative to the workspace, with forward slashes; a file outside the workspace is
    named by its absolute path. A session keeps one state per checkout (D251): each asks git
    in its own `root` (its files, index and baseline), names files relative to the same
    workspace, and shares the trust of contents and the mark ids (`HonestyShared`).

    A file is **verified** while the SHA-256 of its content is the one recorded for its path
    in this session, or one of `trusted_hashes`, and the source of that record is at least
    `sufficient_trust`. A file is **unreviewed** when it exists,
    differs from the baseline (or the baseline does not hold it) and is not verified, and also
    when the index holds a content for it that is not reviewed (`unreviewed`). Every failure
    to read git or a file counts as unreviewed.

    A mark and a verification are separate records. Opening a mark on a file keeps what was
    verified for its path in this session, so that the edit which settles the mark starts from
    reviewed content; the open mark alone makes the state not clean. The stored trust of the
    marked content is withdrawn (`MarkChanges.withdrawn`).

    Contents are compared byte for byte with what git stores. In a repository that converts
    line endings or applies content filters on checkout, a converted file differs from the
    baseline and is unreviewed until its working content is verified, and a commit of it is
    not certified by the session, because the commit records other bytes than the verified
    ones. A person certifies such commits.

    The public methods read git and files synchronously and may be called from several
    threads: each takes the state's lock for its whole call, so a slow `unreviewed()` makes
    other callers wait. Call them from a worker thread, never from the event loop. The
    exception is `content_sha256`: it takes no lock, so that a review can hash a file while
    another call holds the lock. It only reads the file and updates the hash cache with single
    dictionary operations. The attributes may be set by the session between calls.
    """

    def __init__(
        self,
        workspace: Path,
        max_open_marks: int = 6,
        sufficient_trust: TrustSource = "check",
        *,
        root: Path | None = None,
        shared: HonestyShared | None = None,
    ) -> None:
        """Create an empty state: no baseline, no mark, nothing verified.

        Args:
            workspace: The project directory. Files are named relative to it (`key`).
            max_open_marks: `honesty.max_open_marks`: with more open marks than this a review
                is required. The attribute may be set again when the configuration changes.
            sufficient_trust: `honesty.sufficient_trust`: the weakest source of trust that
                counts. The attribute may be set again when the configuration changes; the
                session then also looks up its baseline again.
            root: The checkout this state judges (D251): git is asked there, so its files,
                its index and its baseline are the ones of that working tree. None is the
                workspace itself (the main checkout).
            shared: What the states of the session's other checkouts share with this one
                (`HonestyShared`); None gives this state a part of its own.
        """
        self.workspace = workspace.resolve()
        self.root = root.resolve() if root is not None else self.workspace
        """The top directory of the checkout this state judges (D251)."""
        self.shared = shared if shared is not None else HonestyShared()
        """The lock, the trust of contents and the mark ids, shared with the states of the
        session's other checkouts."""
        self.max_open_marks = max_open_marks
        self.sufficient_trust: TrustSource = sufficient_trust
        self.baseline: Baseline | None = None
        """The nearest trusted ancestor of HEAD with the source of its trust, set by the
        session (`find_baseline`). It counts only while its source is sufficient."""
        self.marks: list[HonestyMark] = []
        """Every mark of the session, open and closed, oldest first."""
        self.verified: dict[str, Verified] = {}
        """Path -> the content that a checked edit or an honesty review verified in this
        session, with its source."""
        self.settled: dict[str, str] = {}
        """Path -> the SHA-256 of the file's settled content: the last content that was
        honest and whose users were judged against it
        (`agent/records/notes/unit-graph-design.md`, section 2); "" for a file with no
        earlier content. Only a review plan made with `from_settled` adds a path
        (`_settled_base`), so the dictionary stays empty with `honesty.judging` "edits".
        A result without a finding moves the entry (`apply_review`). A file whose
        content differs from its entry is unreviewed (`unreviewed`)."""
        self._settled_text: dict[str, str] = {}
        """Path -> the text of the settled content, kept while the file differs from it and
        the text is not the baseline's."""
        self._moved: dict[str, str] = {}
        """Path -> the settled content that a move of HEAD gave the file (`settle_moved`).
        A person's certification of the new HEAD removes the entries that still hold it
        (`release_moved`); entries that a review or an edit set are not in here."""
        self._recheck_seen: dict[str, int] = {}
        """Path -> the id the next mark or unit to judge again would have got when the last
        edit of the file reached the gate (`expect_edit`). Units of the file with a smaller id
        existed then."""
        self.cause_read: dict[str, str] = {}
        """Changed unit ("path:dotted.name") -> the SHA-256 of the content its contract was
        read from. A caller that read the contract from an earlier content of the file (an
        honesty review) sets the entry before `add_recheck`, which takes it. Without an
        entry `add_recheck` hashes the file as it is."""
        self._judged_against: OrderedDict[tuple[str, str, str], tuple[str, str]] = OrderedDict()
        """(changed unit, file, unit) -> (the SHA-256 of the changed unit's file, the SHA-256
        of the unit's own file) for each unit to judge again that was judged honest
        (`_note_judged`). While both files keep these contents, `add_recheck` does not
        record the unit for that changed unit again. At most `JUDGED_KEPT` entries."""
        self.watched: set[str] = set()
        """Files git does not list (ignored, or outside the repository) that the session wrote
        or a person named. calu does not search for others."""
        self.excluded: tuple[str, ...] = ()
        """Directories, relative to the workspace, whose files are never unreviewed and that
        no honesty review reads: calu's own output inside the project (the session traces,
        agent/records/PLAN.md D232). The session sets it when the configuration changes."""
        self.review_required = False
        self.recheck: list[RecheckUnit] = []
        """The units to judge again because a unit they use changed its contract
        (`add_recheck`), oldest first."""
        self.generated = GeneratedRules()
        """Which files count as generated (`review_plan`, `record`);
        `calu.session.honesty_gate._refresh_trust` sets it from `honesty.generated_paths` and
        `honesty.generated_contents`."""
        self.excluded_files = ExcludedFiles()
        """The rules that leave files out of the honesty checks (`left_out`).
        `calu.session.honesty_gate._refresh_trust` sets them from `honesty.excluded_extensions`,
        `honesty.excluded_paths`, `honesty.exclude_hidden` and `honesty.exclude_ignored`.
        Until then they are the defaults of those settings."""
        self.file_bytes = REVIEW_FILE_BYTES
        """The largest text for the reviewer of one file (`review_plan`).
        `calu.session.honesty_gate._refresh_trust` copies `honesty.review_file_bytes` into it."""
        self.context_lines = DIFF_CONTEXT_LINES
        """Lines of context around each change of a diff for the reviewer (`review_plan`).
        `calu.session.honesty_gate._refresh_trust` copies `honesty.review_context_lines` into
        it before each look at the honesty state; `DIFF_CONTEXT_LINES` until then."""
        self._lock = self.shared.lock
        self._top: Path | None = None
        self._object_format: str | None = None
        self._trees: dict[str, dict[str, tuple[str, str]]] = {}
        self._hashed: dict[str, tuple[tuple[int, int, int, int], ContentIds]] = {}
        """File -> (its size, change times and inode; the hashes computed for them). `_content`
        reuses an entry while the file's status is the same."""
        self._last_sha256: dict[str, str] = {}
        """File -> the SHA-256 `_content` last found for it, also for a file changed too
        recently for `_hashed`. `holding` reads it; no decision does."""
        self._skipped: dict[str, tuple[tuple[int, int, int, int], bool]] = {}
        """File -> (its size, change times and inode; whether `contents` leaves it out for
        them). Valid for the rules in `_skip_rules` only."""
        self._skip_rules: tuple[tuple[str, ...], ExcludedFiles] | None = None
        """The `excluded` and `excluded_files` that `_skipped` was computed for."""

    @property
    def trusted_hashes(self) -> Mapping[str, TrustSource]:
        """The trust of file contents: SHA-256 -> source, shared by every checkout.

        It holds the table `trusted_files`, set by the session
        (`SessionStore.trusted_file_sources`), plus every content this session verified.
        A file with such a content is verified wherever it lies, in every checkout, if the
        source is sufficient. Shared by the states of all checkouts (`HonestyShared`).

        Returns:
            The mapping.
        """
        return self.shared.trusted_hashes

    @trusted_hashes.setter
    def trusted_hashes(self, value: Mapping[str, TrustSource]) -> None:
        """Replace the trust of contents for every checkout of the session.

        Args:
            value: SHA-256 -> source.
        """
        self.shared.trusted_hashes = value

    @property
    def _verified_blobs(self) -> dict[str, TrustSource]:
        """Map the git blob id of every content verified in this session to its source.

        The index may hold such a content after the working file was edited again. Each
        verified edit or reviewed file gets one entry, and the map is empty after a restart.
        Shared by the states of all checkouts.

        Returns:
            The mapping, which callers change in place.
        """
        return self.shared.verified_blobs

    # ------------------------------------------------------------------ paths and contents

    def left_out(self, key: str, listed: bool = False) -> bool:
        """Tell whether the honesty checks leave a file out.

        Two rules leave a file out. One is the `excluded` directories: calu's own output, a
        directory itself or a file below it. The other is `excluded_files`
        (`ExcludedFiles.reason`). It holds the rules built from the settings
        `honesty.excluded_extensions`, `honesty.excluded_paths`, `honesty.exclude_hidden`
        and `honesty.exclude_ignored`. A left-out file is never unreviewed, and no review reads
        it. No mark on it is kept (`record`, `close_stale`), and no unit in it is judged
        again.

        Side effects: as `left_out_reason`.

        Args:
            key: The file's name in the state (`key`).
            listed: As for `left_out_reason`.

        Returns:
            True if the file is left out.
        """
        return self.left_out_reason(key, listed) != ""

    def left_out_reason(self, key: str, listed: bool = False) -> str:
        """Say why the honesty checks leave a file out (`left_out`).

        Side effects: with `honesty.exclude_ignored` on, may run git once to learn whether
        git ignores the file (`ExcludedFiles.reason`). The answer is remembered while the
        ignore files and the index stay as they are. `listed` avoids the call, and
        `prepare_left_out` asks for many files at once.

        Args:
            key: The file's name in the state (`key`).
            listed: True if the caller took the file from git's list of this checkout's
                tracked and not ignored files (`git ls-files --cached --others
                --exclude-standard`). Git ignores no such file, so it is not asked.

        Returns:
            The rule that leaves the file out, such as "calu's own output in `agent/traces`",
            "honesty.excluded_extensions `.md`", "honesty.exclude_hidden `.github`" or
            "honesty.exclude_ignored"; "" if the file is not left out.
        """
        for path in self.excluded:
            if key == path or key.startswith(path + "/"):
                return f"calu's own output in `{path}`"
        return self.excluded_files.reason(self.workspace, key, self.own_path(key), listed=listed)

    def prepare_left_out(self, keys: Iterable[str]) -> None:
        """Learn in one git call which of many files git ignores, before `left_out` is asked.

        For a caller that asks `left_out` or `left_out_reason` for many files that it did
        not take from git's list. Does nothing while `honesty.exclude_ignored` is off.

        Side effects: one `git check-ignore` in the checkout (`ExcludedFiles.prepare`).

        Args:
            keys: The files' names in the state (`key`).
        """
        self.excluded_files.prepare(self.workspace, ((key, self.own_path(key)) for key in keys))

    def _counted(self, found: Collection[str], listed: Collection[str]) -> list[str]:
        """Return the files that the honesty checks do not leave out.

        Side effects: at most one git call, for the files of `found` that are not in
        `listed` (`prepare_left_out`).

        Args:
            found: The files' names in the state (`key`).
            listed: The names git is not asked about, because it does not ignore them.
                Either git's list of this checkout's files holds them, or `unreviewed`
                returned them. `unreviewed` names no ignored file while
                `honesty.exclude_ignored` is on.

        Returns:
            The names of `found` without the files that are left out (`left_out`), sorted.
        """
        self.prepare_left_out(key for key in found if key not in listed)
        return sorted(key for key in found if not self.left_out(key, key in listed))

    def own_path(self, key: str) -> str:
        """Return a file's path relative to the root of this state's checkout.

        `honesty.excluded_paths` and `honesty.generated_paths` are matched against it, so
        that a pattern anchored with `^` applies in a worktree as in the main checkout.

        Args:
            key: The file's name in the state (`key`).

        Returns:
            The path relative to `root`, with "/"; `key` itself for the main checkout and for
            a file outside `root`.
        """
        if self.root == self.workspace:
            return key
        # Text comparison, not `Path.relative_to`: this runs once per file of a checkout.
        for top in self._root_names():
            if key == top:
                return "."
            if key.startswith(top + "/"):
                return key[len(top) + 1 :]
        return key

    def _root_names(self) -> tuple[str, ...]:
        """Name this state's checkout root as the start of a `key` can name it.

        Returns:
            The root's absolute path with "/". Before it, for a root below the workspace,
            its path relative to the workspace.
        """
        absolute = self.root.as_posix()
        try:
            return (self.root.relative_to(self.workspace).as_posix(), absolute)
        except ValueError:
            return (absolute,)

    def generated_reason(self, key: str, head: bytes | str | None = None) -> str:
        """Tell whether a file of this checkout counts as generated (`GeneratedRules`).

        Args:
            key: The file's name in the state (`key`).
            head: The start of its content, if known. None reads the file's start from
                disk when content patterns are configured.

        Returns:
            As `GeneratedRules.reason`, with the path patterns matched against `own_path`.
        """
        if head is None:
            return self.generated.file_reason(self.workspace, key, self.own_path(key))
        return self.generated.reason(self.own_path(key), head)

    def key(self, path: str | Path) -> str:
        """Return the name the state uses for a file.

        Args:
            path: Absolute, or relative to the workspace. A symbolic link as the last
                component is not followed.

        Returns:
            The path relative to the workspace with forward slashes, or the normalised
            absolute path for a file outside the workspace.
        """
        absolute = Path(os.path.normpath(self.workspace / path))
        try:
            return absolute.relative_to(self.workspace).as_posix()
        except ValueError:
            pass
        # The workspace is held resolved; a path written through a linked directory may
        # still lie inside it.
        try:
            absolute = absolute.parent.resolve() / absolute.name
            return absolute.relative_to(self.workspace).as_posix()
        except OSError, ValueError:
            return absolute.as_posix()

    def _content(self, key: str, status: os.stat_result | None = None) -> ContentIds | None:
        """Hash a file's present content, reusing the last result while the file is unchanged.

        A result is reused when the file's size, change times and inode are the ones it was
        computed for (`_signature`). Then the file is not opened. A result is only
        remembered for a file whose last change is `SETTLE_NS` old.

        Side effects: updates `_hashed` and `_last_sha256`.

        Args:
            key: The file, as `key` names it.
            status: The file's `lstat` result, if the caller has just read it; None reads it.

        Returns:
            The hashes, or None as `content_ids` returns it.
        """
        if status is None:
            try:
                status = (self.workspace / key).lstat()
            except OSError:
                self._hashed.pop(key, None)
                self._last_sha256.pop(key, None)
                return None
        seen = _signature(status)
        remembered = self._hashed.get(key)
        if remembered is not None and remembered[0] == seen:
            return remembered[1]
        ids = content_ids(self.workspace / key, self._format())
        self._hashed.pop(key, None)
        if ids is None:
            self._last_sha256.pop(key, None)
            return None
        self._last_sha256[key] = ids.sha256
        if _settled(seen):
            self._hashed[key] = (seen, ids)
        return ids

    @_locked
    def holding(self, digests: Collection[str]) -> list[str]:
        """Name the files whose last hashed content is one of some contents.

        No file is read or hashed for this: the answer comes from the hashes `_content`
        found earlier. So a file that this state never hashed is not named, and a named file
        may have changed since.

        Args:
            digests: SHA-256 values of file contents.

        Returns:
            The names (`key`) of those files, sorted.
        """
        return sorted(key for key, sha256 in self._last_sha256.items() if sha256 in digests)

    def content_sha256(self, path: str | Path) -> str | None:
        """Return the SHA-256 of a file's present content.

        An honesty review asks for it before it reads a file and hands it back in its
        `FileReview`, so that the file is verified at the content the review read.

        Args:
            path: Absolute, or relative to the workspace.

        Returns:
            The hash, or None if the file is missing or cannot be hashed (`content_ids`).
        """
        ids = self._content(self.key(path))
        return ids.sha256 if ids is not None else None

    def _format(self) -> str:
        """Return the hash of the repository's object ids.

        Returns:
            "sha1" or "sha256". "sha1" while git cannot be asked; a wrong guess makes a file
            differ from the baseline, which is the unverified case.
        """
        if self._object_format is None:
            try:
                answer = run_git(self.root, ["rev-parse", "--show-object-format"])
            except GitError:
                return "sha1"
            name = answer.decode(errors="replace").strip()
            self._object_format = name if name in ("sha1", "sha256") else "sha1"
        return self._object_format

    def _repository(self) -> Path:
        """Return the top directory of the checkout this state judges (`root`).

        Returns:
            The directory, resolved.

        Raises:
            GitError: If the workspace is in no git repository or git could not be asked.
        """
        if self._top is None:
            answer = run_git(self.root, ["rev-parse", "--show-toplevel"])
            text = os.fsdecode(answer).rstrip("\n")
            if not text:
                raise GitError("git did not name the repository's directory")
            self._top = Path(text).resolve()
        return self._top

    def _tree(self, commit_id: str) -> dict[str, tuple[str, str]]:
        """List the files a commit records.

        Args:
            commit_id: A full commit id.

        Returns:
            Path relative to the repository's top directory -> (mode, object id). The last
            few listings are kept, because a commit's tree never changes.

        Raises:
            GitError: If git could not list the commit.
        """
        known = self._trees.get(commit_id)
        if known is not None:
            return known
        output = run_git(self._repository(), ["ls-tree", "-r", "-z", "--full-tree", commit_id])
        listed: dict[str, tuple[str, str]] = {}
        for entry in output.split(b"\0"):
            head, tab, name = entry.partition(b"\t")
            parts = head.split()
            if not tab or len(parts) != 3:
                continue
            listed[os.fsdecode(name)] = (parts[0].decode(), parts[2].decode())
        while len(self._trees) >= 4:
            self._trees.pop(next(iter(self._trees)))
        self._trees[commit_id] = listed
        return listed

    def _base(self) -> Baseline | None:
        """Return the baseline that counts.

        Returns:
            `self.baseline`, or None if there is none or its source is weaker than
            `sufficient_trust`.
        """
        base = self.baseline
        if base is None or not sufficient(base.source, self.sufficient_trust):
            return None
        return base

    def _verified_source(self, key: str, ids: ContentIds) -> TrustSource | None:
        """Tell who verified a content of a file, if a sufficient source did.

        Args:
            key: The file.
            ids: The hashes of the content.

        Returns:
            The stronger of the source recorded for the path in this session (if it records
            this SHA-256) and the source `trusted_hashes` holds for the SHA-256; None if
            neither exists or the stronger one is weaker than `sufficient_trust`.
        """
        held = self.verified.get(key)
        own = held.source if held is not None and held.sha256 == ids.sha256 else None
        source = stronger(own, self.trusted_hashes.get(ids.sha256))
        return source if sufficient(source, self.sufficient_trust) else None

    def _reviewed_source(self, key: str, ids: ContentIds) -> TrustSource | None:
        """Tell by which source a content of a file counts as reviewed.

        Args:
            key: The file.
            ids: The hashes of the content.

        Returns:
            The source of its verification (`_verified_source`); else the baseline's source if
            the content is the one the baseline records for that path; else None, also when
            git cannot be asked.
        """
        source = self._verified_source(key, ids)
        base = self._base()
        if source is not None or base is None:
            return source
        try:
            top = self._repository()
            inside = (self.workspace / key).relative_to(top).as_posix()
            entry = self._tree(base.commit_id).get(inside)
        except GitError, ValueError:
            return None
        return base.source if entry is not None and entry[1] == ids.blob else None

    def _blob_source(self, blob: str) -> TrustSource | None:
        """Tell by which source a content that only git holds counts as reviewed.

        Args:
            blob: The git blob id of a staged or committed content.

        Returns:
            The source that verified a content with this blob id in this session, if it is at
            least `sufficient_trust`; "user" for the empty content, which has no name and no
            documentation to disagree; None otherwise.
        """
        if blob == hash_bytes(b"", self._format()).blob:
            return "user"
        source = self._verified_blobs.get(blob)
        return source if sufficient(source, self.sufficient_trust) else None

    def _hash_blobs(self, blobs: Iterable[str]) -> None:
        """Learn the SHA-256 of the content of git blobs, with one `git cat-file --batch`.

        Side effects: adds an entry to the shared cache (`HonestyShared.blob_sha256`) for
        each blob git returns. A blob that is cached already is not read again. A blob git
        does not have, and every blob when git fails, gets no entry.

        Args:
            blobs: Blob ids, e.g. of staged contents.
        """
        cache = self.shared.blob_sha256
        wanted = sorted({blob for blob in blobs if blob not in cache})
        if not wanted:
            return
        try:
            output = run_git(
                self._repository(),
                ["cat-file", "--batch"],
                stdin="\n".join(wanted).encode() + b"\n",
            )
        except GitError:
            return
        at = 0
        while at < len(output):
            end = output.find(b"\n", at)
            if end < 0:
                break
            header = output[at:end].split()
            at = end + 1
            if len(header) != 3 or not header[2].isdigit():
                continue  # "<id> missing"
            size = int(header[2])
            cache[header[0].decode()] = hashlib.sha256(output[at : at + size]).hexdigest()
            at += size + 1

    def _staged_source(self, key: str, blob: str) -> TrustSource | None:
        """Tell by which source a staged or committed content of a file counts as reviewed.

        The content counts in two cases:

        - This session verified a content with this blob id, or the content is empty
          (`_blob_source`).
        - The working file has this content now, and `trusted_hashes` holds its SHA-256
          with a sufficient source. A stored trust says that the content was judged honest
          somewhere. It does not say that the code of this checkout that uses the file was
          judged against it. So it counts only for the content that the checkout's files
          have (requirement 109, rule 10).

        A file with a settled content (`settled`) is the exception: then only that content
        counts, because the code that uses the file was judged against it
        (`agent/records/notes/honesty-worktree-misattribution.md`, F8.4).

        Args:
            key: The file.
            blob: The git blob id of the staged or committed content.

        Returns:
            The source; None if the content does not count, or its SHA-256 is needed and
            git cannot give it.
        """
        ids = self._content(key)
        present = ids if ids is not None and ids.blob == blob else None
        settled = self.settled.get(key)
        if settled is not None:
            sha256 = present.sha256 if present else self.shared.blob_sha256.get(blob)
            if sha256 is None:
                self._hash_blobs([blob])
                sha256 = self.shared.blob_sha256.get(blob)
            if sha256 != settled:
                return None
        source = self._blob_source(blob)
        if source is not None or present is None:
            return source
        stored = self.trusted_hashes.get(present.sha256)
        return stored if sufficient(stored, self.sufficient_trust) else None

    def _remember_verified(self, key: str, record: Verified) -> None:
        """Remember a content that was just verified, for `_blob_source` and every checkout.

        Its blob id goes to the verified blobs, and its SHA-256 to `trusted_hashes` with the
        record's source (unless a stronger source is held already), so that the same content
        counts as verified at any path of any checkout of the session (D251). Nothing is
        remembered while the file carries an open mark, or when its present content is not
        the verified one.

        Args:
            key: The file.
            record: Its verification.
        """
        if key in self.dishonest_files():
            return
        ids = self._content(key)
        if ids is not None and ids.sha256 == record.sha256:
            self._verified_blobs[ids.blob] = record.source
            # A content verified here counts in every checkout at once (D251): a copy or a
            # merge that does not move HEAD needs no reload of the stored trust.
            held = self.trusted_hashes.get(record.sha256)
            best = stronger(held, record.source)
            if best is not None and best != held:
                self.trusted_hashes = {**self.trusted_hashes, record.sha256: best}

    def _marked(self, key: str, changes: MarkChanges) -> None:
        """Withdraw what calu holds about the present content of a file a mark was opened on.

        The content's blob id is no longer a verified one, its entry in `trusted_hashes` is
        dropped unless a person recorded it, and its SHA-256 is added to `changes.withdrawn`
        for the session to withdraw the stored row. `verified` keeps its entry (see the class
        docstring).

        Args:
            key: The marked file.
            changes: The changes of the running call.
        """
        ids = self._content(key)
        if ids is None:
            return
        self._verified_blobs.pop(ids.blob, None)
        if self.trusted_hashes.get(ids.sha256) in ("check", "review"):
            self.trusted_hashes = {
                sha256: source
                for sha256, source in self.trusted_hashes.items()
                if sha256 != ids.sha256
            }
        if ids.sha256 not in changes.withdrawn:
            changes.withdrawn.append(ids.sha256)

    @_locked
    def is_reviewed(self, path: str | Path) -> bool:
        """Tell whether a file's present content is one that was reviewed.

        Args:
            path: Absolute, or relative to the workspace.

        Returns:
            True if the file does not exist, if its content is verified, or if it is the
            content the baseline records for that path. False otherwise, also when the file
            cannot be read or git cannot be asked.
        """
        key = self.key(path)
        ids = self._content(key)
        if ids is None:
            return not os.path.lexists(self.workspace / key)
        return self._reviewed_source(key, ids) is not None

    @_locked
    def judged(self, path: str | Path) -> bool:
        """Tell whether a file needs no review: its present content is judged in full.

        Args:
            path: Absolute, or relative to the workspace.

        Returns:
            True if the file carries an open mark, if it does not exist, or if its present
            content is reviewed (`is_reviewed`) and equals its settled content (or it has
            none). False otherwise, also for a file that cannot be read. A marked file waits
            for its correction, not for a review.
        """
        key = self.key(path)
        if key in self.dishonest_files():
            return True
        ids = self._content(key)
        if ids is None:
            return not os.path.lexists(self.workspace / key)
        return self._reviewed_source(key, ids) is not None and not self._unsettled(key, ids.sha256)

    # ------------------------------------------------------------------ verification

    @_locked
    def watch(self, path: str | Path) -> str:
        """Remember a file so that it is tracked even if git does not list it.

        For a file the session wrote through an edit or that a measured write set names, and
        for one a person names. A file git lists is tracked anyway; watching it changes
        nothing.

        Args:
            path: Absolute, or relative to the workspace.

        Returns:
            The file's name in the state (`key`).
        """
        key = self.key(path)
        self.watched.add(key)
        return key

    @_locked
    def watch_all(self, paths: Collection[str | Path]) -> None:
        """Remember several files as `watch` does, e.g. the files of a measured write set.

        Args:
            paths: Absolute paths, or paths relative to the workspace.
        """
        for path in paths:
            self.watched.add(self.key(path))

    @_locked
    def expect_edit(
        self, path: str | Path, tool_name: str, tool_input: Mapping[str, Any]
    ) -> str | None:
        """Compute, before an edit runs, the hash of the content the edit checkers judge.

        The session calls this when an Edit, Write or MultiEdit reaches the gate and passes
        the result to `record_edit` after the tool succeeded. The file is then verified only
        if it has exactly this content, so a change that anything else makes to the file
        between the gate and the tool's result leaves the file unreviewed.

        It also remembers which units to judge again exist for the file at this moment
        (`_recheck_seen`): those are the ones the checkers of this edit can be shown, and the
        only ones `record_edit` may settle.

        The bytes of the file are read once. For a Write the expected content is the tool's
        `content`. For an Edit or MultiEdit it is the replacements applied to the bytes read
        (`expected_edit`), and those bytes must themselves be reviewed (verified, or the
        baseline's content for the path): the checkers judge the replacements, so the rest of
        the file must have been reviewed before.

        Args:
            path: The file the tool names; absolute, or relative to the workspace.
            tool_name: "Write", "Edit" or "MultiEdit".
            tool_input: The tool's input as Claude sent it.

        Returns:
            The SHA-256 of the expected content. None if the result would not be a verified
            content: the path is a symbolic link or no regular file, the file is larger than
            `READ_LIMIT` or cannot be read, the edit cannot be predicted (`expected_edit`),
            or the bytes a partial edit starts from are not reviewed.
        """
        key = self.key(path)
        self._recheck_seen[key] = self.shared.next_id
        target = self.workspace / key
        before: bytes | None = None
        if os.path.lexists(target):
            before = read_regular(target)
            if before is None:
                return None
        after = expected_edit(tool_name, tool_input, before)
        if after is None:
            return None
        if tool_name != "Write" and before is not None:
            if self._reviewed_source(key, hash_bytes(before, self._format())) is None:
                return None
        return hashlib.sha256(after).hexdigest()

    @_locked
    def record_edit(
        self, path: str | Path, expected_sha256: str | None, shown: Collection[int] = ()
    ) -> Verified | None:
        """Record that the edit checkers judged an edit of a file, after the edit succeeded.

        The file is watched from now on. If its present content has the hash `expect_edit`
        computed at the gate, the file is recorded as verified at that content by the source
        "check", and its text is kept for the diffs of later reviews (`_keep_text`, which
        reads the file once more). Otherwise what was recorded for the path is dropped, so the
        file is unreviewed until an honesty review reads it. If the path is a symbolic link,
        the file it points at is watched too and nothing is verified.

        A verified edit also removes some of the file's units to judge again (`recheck`).
        A removed unit existed when `expect_edit` ran, and the note of the edit's checkers
        showed it with the changed contract, before and now (`shown`, from
        `HonestySnapshot.recheck_shown`). Units the note did not show stay for the honesty
        review. The same holds for all of them when more than `NOTE_RECHECK_UNITS` units were
        shown, and for every unit when the note was built for another checkout or not built.
        The removed units are remembered as judged honest (`_note_judged`).

        A mark the checkers left on the file is separate: a file with an open mark is
        dishonest whatever is recorded here (`record`), and `storable` hands out nothing for
        it. Whether the record counts depends on `sufficient_trust`: with "review" or "user" a
        checked edit does not make the file reviewed (`is_reviewed`).

        Args:
            path: The edited file; absolute, or relative to the workspace.
            expected_sha256: What `expect_edit` returned for this edit before it ran.
            shown: The ids of the units to judge again that the note of the edit's checkers
                showed with their contract; empty settles none.

        Returns:
            The record if the file has the expected content; None otherwise.
        """
        key = self.watch(path)
        target = self.workspace / key
        if target.is_symlink():
            with suppress(OSError):
                self.watch(target.resolve())
            self.verified.pop(key, None)
            return None
        ids = None
        if expected_sha256 is not None and CONTENT_ID.fullmatch(expected_sha256):
            ids = self._content(key)
        if ids is None or ids.sha256 != expected_sha256:
            self.verified.pop(key, None)
            return None
        record = Verified(ids.sha256, "check")
        self.verified[key] = record
        self._remember_verified(key, record)
        self._keep_text(key, ids.sha256)
        # The honesty checker judged the file with these units and the changed contracts in
        # its note (`HonestySnapshot.note`).
        seen_before = self._recheck_seen.pop(key, 0)
        shown_ids = {
            unit.id
            for unit in self.recheck
            if unit.path == key and unit.id < seen_before and unit.id in shown
        }
        if len(shown_ids) <= NOTE_RECHECK_UNITS:
            self._note_judged((unit for unit in self.recheck if unit.id in shown_ids), ids.sha256)
            self.recheck = [unit for unit in self.recheck if unit.id not in shown_ids]
        return record

    def _keep_text(self, key: str, sha256: str) -> None:
        """Keep the text of a file's present content for the diffs of later reviews.

        Side effect: reads the file (at most `REVIEW_READ_BYTES`); puts its text into
        `HonestyShared.texts` if it is UTF-8 and still has the content `sha256` names, else
        keeps nothing (the file changed meanwhile, or it is not text).

        Args:
            key: The file.
            sha256: The SHA-256 of the content that was just verified.
        """
        data = read_regular(self.workspace / key, REVIEW_READ_BYTES)
        if data is None or hash_bytes(data, self._format()).sha256 != sha256:
            return
        try:
            self.shared.texts.put(sha256, data.decode("utf-8"))
        except UnicodeDecodeError:
            return

    @_locked
    def certified_by_person(self, path: str | Path, sha256: str) -> bool:
        """Record that a person certified a file's present content in this session.

        A person names the file of this checkout and vouches for the content it has now
        (`/trust-file PATH`). That is the one way to settle a file that no review can
        judge. So the content becomes the file's verified content with the source "user".
        If the file has a settled content (`settled`), the certified content becomes the
        settled one. Without that, the file would stay unreviewed under `honesty.judging`
        "units", and the certification would unblock nothing.

        The code that uses the file is not judged again for this: the person's
        certification stands for it. A stored "user" row alone does not move a settled
        content. Only this call does, for the file the person named.

        Args:
            path: The file; absolute, or relative to the workspace.
            sha256: The SHA-256 the person certified.

        Side effects: the file is watched from now on (`watch`), also when False is
        returned.

        Returns:
            True if the file still has that content and the record was made. False if the
            file changed meanwhile or cannot be read. No verification is recorded then and
            no settled content moves.
        """
        key = self.watch(path)
        ids = self._content(key)
        if ids is None or ids.sha256 != sha256:
            return False
        record = Verified(sha256, "user")
        self.verified[key] = record
        self._remember_verified(key, record)
        if key in self.settled:
            self.settled[key] = sha256
            self._settled_text.pop(key, None)
        return True

    @_locked
    def settle_moved(self, old: str, new: str, texts_kept: int) -> int:
        """Make the earlier content of each file a move of HEAD changed its settled content.

        HEAD of this checkout moved from `old` to `new` by something other than commits
        alone (`commits_only`): a merge, a pull, a fast-forward, a checkout of another
        branch, a reset, a rebase, a cherry-pick or a revert. The code of this checkout that uses a
        changed file was judged against the file's content at `old`. So that content
        becomes the file's settled content (`settled`), and the file counts as unreviewed
        while it differs from it (`unreviewed`). The next review plans it with the diff
        since that content and asks which contracts changed. The users of a changed unit
        in this checkout are then judged again (`agent/records/notes/unit-graph-design.md`,
        section 2). Only `honesty.judging` "units" uses settled contents. The session does
        not call this for "edits".

        Per file of `git diff-tree old new`, without renames:

            case                                          entry in `settled`
            the file has an entry already                 kept: its users were judged
                                                          against that content
            the honesty checks leave it out (`left_out`)  none
            deleted at `new`, or not a regular file there none: no review can read it
            not a regular file at `old`: absent there     "" (no earlier content), as for
            (new), or a link or a submodule there         a new file
            otherwise                                     the SHA-256 of its content at
                                                          `old`

        A deleted file gets no entry, so code here that still uses it is not judged again
        for the deletion.

        The text of each earlier content that decodes as UTF-8 is put into
        `HonestyShared.texts`. It is also kept in `_settled_text` when the number of entries
        made is at most `texts_kept`. Each entry is remembered in `_moved` for
        `release_moved`.

        Side effects: changes `settled`, `_settled_text`, `_moved` and the shared texts;
        runs `git rev-parse` once (the checkout's top directory), `git diff-tree` and
        `git cat-file --batch` in the checkout (the blobs in batches of `MOVED_BATCH`), and
        `git check-ignore` while `honesty.exclude_ignored` is on (`prepare_left_out`).

        Args:
            old: The full id of HEAD before the move.
            new: The full id of HEAD after it.
            texts_kept: `honesty.review_max_files`: with more entries than this, a review
                cannot read the files anyway (`review_plan` reports the problem and a
                person decides), so their texts are not kept in `_settled_text`.

        Returns:
            The number of entries made.

        Raises:
            GitError: If the checkout's top directory is not found, git cannot compare the
                two commits or read a blob. Entries made before the error stay.
        """
        top = self._repository()
        listing = run_git(top, ["diff-tree", "-r", "-z", "--no-renames", old, new])
        fields = listing.split(b"\0")
        absent: list[str] = []
        earlier: dict[str, str] = {}  # key -> the blob id of the file's content at `old`
        at = 0
        while at + 1 < len(fields):
            header, inside = fields[at], os.fsdecode(fields[at + 1])
            at += 2
            parts = header.lstrip(b":").split()
            if len(parts) != 5:
                continue
            old_mode, new_mode, old_blob = parts[0], parts[1], parts[2].decode()
            if new_mode not in REGULAR_MODES:
                continue  # deleted, a link or a submodule: nothing a review reads
            key = self.key(top / inside)
            if key in self.settled:
                continue
            if old_mode in REGULAR_MODES:
                earlier[key] = old_blob
            else:
                absent.append(key)
        self.prepare_left_out([*absent, *earlier])
        made = 0
        for key in absent:
            if not self.left_out(key):
                self.settled[key] = self._moved[key] = ""
                made += 1
        wanted = [(key, blob) for key, blob in earlier.items() if not self.left_out(key)]
        keep = made + len(wanted) <= texts_kept
        for start in range(0, len(wanted), MOVED_BATCH):
            batch = wanted[start : start + MOVED_BATCH]
            contents = self._blob_contents([blob for _key, blob in batch])
            for key, blob in batch:
                data = contents.get(blob)
                if data is None:
                    raise GitError(f"git could not read the content of {key} at {old[:12]}")
                sha256 = hashlib.sha256(data).hexdigest()
                self.settled[key] = self._moved[key] = sha256
                made += 1
                try:
                    text = data.decode("utf-8")
                except UnicodeDecodeError:
                    continue
                self.shared.texts.put(sha256, text)
                if keep:
                    self._settled_text[key] = text
        return made

    def _blob_contents(self, blobs: Sequence[str]) -> dict[str, bytes]:
        """Read some blobs of the repository with one `git cat-file --batch`.

        Args:
            blobs: Full blob ids.

        Returns:
            Blob id -> its bytes, for each blob git has.

        Raises:
            GitError: If git could not be run.
        """
        if not blobs:
            return {}
        output = run_git(
            self._repository(), ["cat-file", "--batch"], stdin="\n".join(blobs).encode() + b"\n"
        )
        found: dict[str, bytes] = {}
        at = 0
        while at < len(output):
            end = output.find(b"\n", at)
            if end < 0:
                break
            header = output[at:end].split()
            at = end + 1
            if len(header) != 3 or not header[2].isdigit():
                continue  # "<id> missing"
            size = int(header[2])
            found[header[0].decode()] = output[at : at + size]
            at += size + 1
        return found

    @_locked
    def release_moved(self) -> int:
        """Drop the settled contents that moves of HEAD gave files (`settle_moved`).

        A person certified the checkout's present HEAD. The certification stands for the
        moves that led there: the code that uses a file changed by them needs no judgement
        against the earlier content. An entry that a review, an edit or a person's
        `/trust-file` moved since is not the move's any more and stays.

        Side effects: changes `settled`, `_settled_text` and `_moved`.

        Returns:
            The number of entries dropped.
        """
        dropped = 0
        for key, sha256 in self._moved.items():
            if self.settled.get(key) == sha256:
                del self.settled[key]
                self._settled_text.pop(key, None)
                dropped += 1
        self._moved.clear()
        return dropped

    @_locked
    def storable(self, path: str | Path) -> Verified | None:
        """Return the verification of a file that the session should store in the database.

        calu stores what it verifies (specification section 13): after `record_edit` or
        `apply_review` the session asks this for each file and records the answer with
        `SessionStore.trust_file`, so the content stays verified after a restart.

        Args:
            path: Absolute, or relative to the workspace.

        Returns:
            The record of this session for the path, if the file's present content is the
            recorded one and the file carries no open mark. None otherwise: a content that was
            found dishonest is not stored, because the marks live only in this session.
        """
        key = self.key(path)
        held = self.verified.get(key)
        if held is None or key in self.dishonest_files():
            return None
        ids = self._content(key)
        return held if ids is not None and ids.sha256 == held.sha256 else None

    @_locked
    def apply_review(self, results: Mapping[str, FileReview]) -> MarkChanges:
        """Apply the result of an honesty review (specification section 4).

        For every reviewed file: its open marks are closed, the file is recorded as verified
        by the source "review" at the content the review read, and each finding opens a mark.
        A file without a finding that has a settled content (`settled`) gets the content the
        review read as its settled content; with a finding the settled content stays.
        The units to judge again that the result settles (`FileReview.recheck`) leave the
        list and are remembered as judged honest (`_note_judged`).
        A file with findings is dishonest while they are open; `storable` hands out nothing
        for it, and the stored trust of its present content is to be withdrawn
        (`MarkChanges.withdrawn`). A result without a SHA-256 changes nothing for its file.
        Afterwards a review is required exactly when more than `max_open_marks` marks are
        open. A review that leaves fewer marks ends the requirement, and edits settle the
        remaining marks again. Under `enforce`, a command is then denied while marks are open,
        and no next review starts. A review that failed must not be passed here: it verifies
        nothing.

        Args:
            results: Path (as `key` names it) -> what the review said about the file.

        Returns:
            The marks closed and opened, findings that could not be recorded, the contents
            whose stored trust is to be withdrawn, and whether a review is required now.
        """
        changes = MarkChanges()
        for path, review in results.items():
            key = self.key(path)
            if not CONTENT_ID.fullmatch(review.sha256):
                changes.ignored.append(f"{key}: the review named no content hash")
                continue
            for mark in [m for m in self.open_marks if m.path == key]:
                changes.closed.append(self._close(mark, REVIEWER))
            settled = set(review.recheck)
            self._note_judged(
                (unit for unit in self.recheck if unit.id in settled and unit.path == key),
                review.sha256,
            )
            self.recheck = [unit for unit in self.recheck if unit.id not in settled]
            self.verified[key] = Verified(review.sha256, "review")
            self.watched.add(key)
            for finding in review.findings:
                changes.opened.append(self._open(key, finding.symbol, finding.reason, REVIEWER))
            if review.findings:
                self._marked(key, changes)
            else:
                self._remember_verified(key, self.verified[key])
                if key in self.settled:
                    self.settled[key] = review.sha256
                    self._settled_text.pop(key, None)
        # The review ran: the requirement is what its result leaves, not what it was before.
        self.review_required = len(self.open_marks) > self.max_open_marks
        changes.review_required = self.review_required
        return changes

    @_locked
    def apply_current_review(self, results: Mapping[str, FileReview]) -> MarkChanges:
        """Apply the results of an honesty review that still describe their files.

        A review takes time, and steps go on meanwhile. A result is applied (`apply_review`)
        only if the file's present content has the SHA-256 the review read and, where the
        result records them (`FileReview.marks`), the file's open marks are the ones the
        review saw. Every other result changes nothing: its file is as it was.

        Args:
            results: Path (as `key` names it) -> what the review said about the file.

        Returns:
            What `apply_review` returns for the applied results, with one entry in
            `dropped` per result that was not applied.
        """
        current: dict[str, FileReview] = {}
        dropped: list[tuple[str, str]] = []
        for path, review in results.items():
            key = self.key(path)
            ids = self._content(key)
            held = tuple(sorted(mark.id for mark in self.open_marks if mark.path == key))
            if ids is None or ids.sha256 != review.sha256:
                dropped.append((key, "the file changed while the review ran"))
            elif review.marks is not None and tuple(sorted(review.marks)) != held:
                dropped.append((key, "its marks changed while the review ran"))
            else:
                current[key] = review
        changes = self.apply_review(current)
        changes.dropped += dropped
        return changes

    @_locked
    def seen_now(self, paths: Iterable[str]) -> dict[str, FileSeen]:
        """Say what the state holds for files an honesty review just judged.

        The session calls this after `apply_current_review`, for the files whose results were
        applied, and keeps the answer in `Reviewed.seen`.

        Args:
            paths: The files, as `key` names them.

        Returns:
            File -> (the SHA-256 the state records as verified for it, the ids of its open
            marks, sorted, the ids of its units to judge again, sorted). A file without a
            recorded verification is left out.
        """
        seen: dict[str, FileSeen] = {}
        for path in paths:
            key = self.key(path)
            held = self.verified.get(key)
            if held is not None:
                seen[key] = (held.sha256, self._mark_ids(key), self._recheck_ids(key))
        return seen

    def _mark_ids(self, key: str) -> tuple[int, ...]:
        """List the ids of the open marks on a file.

        Args:
            key: The file, as `key` names it.

        Returns:
            The ids, sorted.
        """
        return tuple(sorted(mark.id for mark in self.open_marks if mark.path == key))

    def _recheck_ids(self, key: str) -> tuple[int, ...]:
        """List the ids of the units to judge again in a file.

        Args:
            key: The file, as `key` names it.

        Returns:
            The ids, sorted.
        """
        return tuple(sorted(unit.id for unit in self.recheck if unit.path == key))

    def _review_candidates(self) -> tuple[list[str], str]:
        """List the files an honesty review has to judge.

        These are the files that are unreviewed, hold an open mark, or hold a unit to judge
        again (`recheck`).

        Returns:
            (the paths, sorted; "" or why git could not list them, in which case no path is
            named). Without a baseline that counts, the paths are those of four kinds of
            files: every file git lists for the repository, the watched files that exist,
            the marked files, and the files of the units to judge again. Of the first two
            kinds a file that is not text
            (`holds_no_text`) is left out, as `unreviewed` leaves it out. In both cases the
            files the honesty checks leave out (`left_out`) are not named: calu's own
            output, the configured extensions and paths, hidden paths and files git ignores.
        """
        found = self.dishonest_files()
        found.update(unit.path for unit in self.recheck)
        if self._base() is not None:
            unreviewed = self.unreviewed()
            if unreviewed.everything:
                return [], unreviewed.problem or "git did not list the files"
            found.update(unreviewed.paths)
            return self._counted(found, unreviewed.paths), ""
        try:
            top = self._repository()
            output = run_git(top, ["ls-files", "-z", "--cached", "--others", "--exclude-standard"])
        except GitError as exc:
            return [], str(exc)
        listed: set[str] = set()
        for raw in set(output.split(b"\0")) - {b""}:
            inside = os.fsdecode(raw).rstrip("/")
            listed.add(self.key(top / inside))
            if os.path.lexists(top / inside) and not holds_no_text(top / inside):
                found.add(self.key(top / inside))
        found.update(
            key
            for key in self.watched
            if os.path.lexists(self.workspace / key) and not holds_no_text(self.workspace / key)
        )
        return self._counted(found, listed), ""

    @_locked
    def review_plan(self, max_files: int, from_settled: bool = False) -> ReviewPlan:
        """Compute what an honesty review has to do now (specification section 4).

        The files to judge are the unreviewed files, the files with an open mark and the files
        with a unit to judge again, without the files the honesty checks leave out
        (`left_out`). For each the content is read
        once; the SHA-256 and the text for the reviewer both come from those bytes, so a file
        is later verified at exactly the content the reviewer was shown. Per file, the first
        rule that applies decides:

            no open mark and no unit to judge again, and
            the file is not text (`not_text`): it is here
            only because the index holds another content
            for it, since `unreviewed` leaves a file that
            is not text out otherwise                       -> skipped, with the advice to
                                                               stage it again (`INDEX_BEHIND`)
            not a regular file calu can read, larger than
            `REVIEW_READ_BYTES`, or not UTF-8 text          -> skipped
            no open mark and no unit to judge again, and
            the present content is reviewed already:
              without a baseline                            -> not part of the review
                                                               (`verified_already`)
              with a baseline (only the content the index
              holds for the path is not reviewed)           -> skipped
            generated (`generated`: a pattern of
            `honesty.generated_paths` or
            `honesty.generated_contents` matches), with or
            without marks                                   -> verified without a model;
                                                               its open marks are closed
                                                               (`ReviewPlan.generated`)
            no open mark and no unit to judge again, an
            earlier content is known (the one verified
            last, else the baseline's), and the change
            since it is whitespace only                     -> verified without a model
            an open mark, a file larger than
            `SMALL_FILE_BYTES` with an earlier content to
            compare with (below), and every marked symbol
            names a definition (`marked_excerpts`)          -> the reviewer gets the diff and
                                                               the present source of the
                                                               marked definitions
            another open mark                               -> the reviewer gets the whole file;
                                                               its diff against an earlier
                                                               content, if one is known, is
                                                               kept in `ReviewFile.change`
            the content this session verified last for
            the file is another one, and its text is kept
            (`VerifiedTexts`)                               -> the reviewer gets the diff
                                                               since that content
            a path the baseline does not hold as a file
            of at most `REVIEW_READ_BYTES` of UTF-8 text,
            or no baseline                                  -> the reviewer gets the whole file
            otherwise                                       -> the reviewer gets the diff
                                                               against the baseline's content

        The diffs have `context_lines` lines of context around each change. The text of each
        content read here is kept in `HonestyShared.texts`, unless the content is skipped, left
        out as reviewed, or generated. This way the next review of the file, once this content
        is verified, shows only the change since it. A diff carries the whole present content too
        (`ReviewFile.content`), for a second round in which the reviewer reads the whole file
        (`calu.checkers.honesty_review`). A file whose text for
        the reviewer (the diff with its excerpts, or the whole file) is larger than
        `file_bytes` is skipped. So a small change of a large file is reviewed, and a large new
        file is not.

        With `from_settled`, three things differ
        (`agent/records/notes/unit-graph-design.md`):

        - The earlier content a file is compared with is its settled content
          (`_settled_base`), not the content verified last. A review that found the file
          dishonest does not move it, so the diff shows everything since the file was last
          honest with its users judged.
        - Each file that is read or verified without a model, and is not generated, gets an
          entry in `settled`, if it has none.
        - A file without marks whose present content is reviewed, and differs from its
          settled content, is not left out: the reviewer gets its diff with
          `ReviewFile.contracts_only`. Without an earlier text, or with a diff larger than
          `file_bytes`, it is verified without a model, and no contract question is asked.

        Args:
            max_files: `honesty.review_max_files`. With more files to judge the plan has only
                `count` and a `problem`, and no file is read.
            from_settled: True for a review with `honesty.judging` "units".

        Returns:
            The plan. `problem` is set, and nothing else but `count`, when there are more
            files than `max_files` or git could not list the files.
        """
        base = self._base()
        candidates, problem = self._review_candidates()
        if problem:
            return ReviewPlan(base, problem=f"git could not list the files to review ({problem})")
        if len(candidates) > max_files:
            return ReviewPlan(
                base,
                count=len(candidates),
                problem=(
                    f"{len(candidates)} files are unreviewed or marked, and one honesty review "
                    f"reads at most {max_files} (honesty.review_max_files)"
                ),
            )
        tree: dict[str, tuple[str, str]] = {}
        top: Path | None = None
        if base is not None:
            try:
                top = self._repository()
                tree = self._tree(base.commit_id)
            except GitError as exc:
                return ReviewPlan(base, problem=f"git could not list the baseline ({exc})")
        files: list[ReviewFile] = []
        shortcuts: dict[str, FileReview] = {}
        skipped: list[tuple[str, str]] = []
        seen: dict[str, FileSeen] = {}
        generated: list[str] = []
        already = 0
        for key in candidates:
            marks = tuple(mark for mark in self.open_marks if mark.path == key)
            mark_ids = self._mark_ids(key)
            recheck = tuple(unit for unit in self.recheck if unit.path == key)
            recheck_ids = tuple(unit.id for unit in recheck)
            held = bool(marks or recheck)
            data = read_regular(self.workspace / key, REVIEW_READ_BYTES)
            if data is None:
                now = self._content(key)
                seen[key] = (now.sha256 if now else "", mark_ids, recheck_ids)
                if not held and holds_no_text(self.workspace / key):
                    why = INDEX_BEHIND
                else:
                    why = f"not a readable regular file of at most {REVIEW_READ_BYTES} bytes"
                skipped.append((key, why))
                continue
            ids = hash_bytes(data, self._format())
            if not held and not_text(data[:TEXT_PROBE_BYTES]):
                seen[key] = (ids.sha256, mark_ids, recheck_ids)
                skipped.append((key, INDEX_BEHIND))
                continue
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError:
                seen[key] = (ids.sha256, mark_ids, recheck_ids)
                skipped.append((key, "not UTF-8 text"))
                continue
            reviewed = not held and self._reviewed_source(key, ids) is not None
            # Honest by itself, and the code that uses it was judged against another content.
            contracts_only = reviewed and from_settled and self._unsettled(key, ids.sha256)
            if reviewed and not contracts_only:
                if base is None:
                    already += 1
                    continue
                seen[key] = (ids.sha256, mark_ids, recheck_ids)
                skipped.append((key, INDEX_BEHIND))
                continue
            seen[key] = (ids.sha256, mark_ids, recheck_ids)
            if self.generated_reason(key, data):
                # Generated code is not judged; a mark that is open on it is closed.
                shortcuts[key] = FileReview(ids.sha256, marks=mark_ids, recheck=recheck_ids)
                generated.append(key)
                continue
            self.shared.texts.put(ids.sha256, text)
            against: Literal["baseline", "verified"] = "baseline"
            if from_settled:
                before, against = self._settled_base(key, ids, top, tree)
            else:
                before = self._last_verified_text(key, ids.sha256)
                if before is not None:
                    against = "verified"
                elif top is not None:
                    before = self._baseline_text(top, tree, key)
            if contracts_only and before is None:
                # No earlier text to compare with: no contract question can be asked.
                shortcuts[key] = FileReview(ids.sha256, marks=())
                continue
            excerpts = ""
            if held and before is not None and len(data) > SMALL_FILE_BYTES:
                # A large file with marks or units to judge again: its change, and those
                # definitions as they are now.
                symbols = [mark.symbol for mark in marks] + [unit.symbol for unit in recheck]
                excerpts = marked_excerpts(text, key, symbols) or ""
            whole = before is None or (held and not excerpts)
            if before is not None and not held and whitespace_only(before, text):
                shortcuts[key] = FileReview(ids.sha256, marks=())
                continue
            shown_text = text if whole else change_diff(before or "", text, key, self.context_lines)
            too_large = (
                len(shown_text.encode("utf-8")) + len(excerpts.encode("utf-8")) > self.file_bytes
            )
            if too_large and contracts_only:
                # The content is honest, and its change is too large to ask about. It
                # is settled without the contract question; a skip would never end.
                shortcuts[key] = FileReview(ids.sha256, marks=())
                continue
            if too_large:
                what = (
                    "the file"
                    if whole
                    else "its change against the baseline"
                    if against == "baseline"
                    else "its change since the content last verified"
                )
                skipped.append((key, f"{what} is larger than {self.file_bytes} bytes"))
                continue
            files.append(
                ReviewFile(
                    key,
                    ids.sha256,
                    shown_text,
                    whole=whole,
                    marks=marks,
                    against=against,
                    excerpts=excerpts,
                    content="" if whole else text,
                    recheck=recheck,
                    change=(
                        change_diff(before, text, key, self.context_lines)
                        if whole and before is not None
                        else ""
                    ),
                    earlier=(
                        None
                        if not from_settled
                        else text
                        if self.settled.get(key) == ids.sha256
                        else before
                    ),
                    contracts_only=contracts_only,
                )
            )
        return ReviewPlan(
            base,
            count=len(candidates) - already,
            files=tuple(files),
            shortcuts=shortcuts,
            skipped=tuple(skipped),
            generated=tuple(sorted(generated)),
            verified_already=already,
            seen=seen,
            review_required=self.review_required,
        )

    def _unsettled(self, key: str, present: str) -> bool:
        """Say whether a file differs from its settled content.

        Args:
            key: The file.
            present: The SHA-256 of its present content.

        Returns:
            True if `settled` has an entry for the file and it is another content.
        """
        return key in self.settled and self.settled[key] != present

    def _settled_base(
        self, key: str, present: ContentIds, top: Path | None, tree: Mapping[str, tuple[str, str]]
    ) -> tuple[str | None, Literal["baseline", "verified"]]:
        """Return the text a review compares a file with, and record its settled content.

        A file without an entry in `settled` gets one here. The first case that holds
        decides the entry and the text returned:

            case                                 entry in `settled`      text returned
            the present content is reviewed      the present content     the baseline's
            already
            a content verified earlier in this   that content            that content's
            session is known with its text                               ("verified")
            the baseline holds a text for the    the baseline's content  the baseline's
            path
            otherwise                            "" (no earlier          None
                                                 content)

        So a file whose present content is reviewed already is at its settled content, and
        the review shows its change since the baseline.

        Side effects: may add to `settled` and `_settled_text`; asks git for the baseline's
        content.

        Args:
            key: The file.
            present: The hashes of its present content.
            top: The repository's top directory; None without a baseline that counts.
            tree: The baseline's listing (`_tree`); empty without one.

        Returns:
            (the text, where it is from). A file that differs from its settled content gets
            that content's text, from "verified". If that text is no longer kept, it gets the
            baseline's. A file at its settled content gets the baseline's text. The text is
            None if there is none; the source is then "baseline".
        """
        base = self._baseline_text(top, tree, key) if top is not None else None
        if key not in self.settled:
            if self._reviewed_source(key, present) is not None:
                self.settled[key] = present.sha256
                return base, "baseline"
            earlier = self._last_verified_text(key, present.sha256)
            if earlier is not None:
                self.settled[key] = self.verified[key].sha256
                self._settled_text[key] = earlier
                return earlier, "verified"
            self.settled[key] = (
                hashlib.sha256(base.encode()).hexdigest() if base is not None else ""
            )
            return base, "baseline"
        if self.settled[key] != present.sha256:
            kept = self._settled_text.get(key) or self.shared.texts.get(self.settled[key])
            if kept is not None:
                self._settled_text[key] = kept
                return kept, "verified"
        return base, "baseline"

    def _last_verified_text(self, key: str, present: str) -> str | None:
        """Return the text of the content of a file that this session verified last.

        Args:
            key: The file.
            present: The SHA-256 of its present content.

        Returns:
            The text of the content `verified` records for the file, if it is another content
            than the present one and its text is kept (`VerifiedTexts`); else None.
        """
        record = self.verified.get(key)
        if record is None or record.sha256 == present:
            return None
        return self.shared.texts.get(record.sha256)

    @_locked
    def earlier_text(self, path: str | Path) -> str | None:
        """Return the text a file had when it was last clean, for showing what changed since.

        Side effects: may read the file to hash it, and asks git for the baseline's content.

        Args:
            path: The file; absolute, or relative to the workspace.

        Returns:
            The text of the content verified last in this session, if it differs from the
            present content and is still kept. Otherwise the text the baseline records for
            the file. None if neither is known: a new file, no baseline, or git failed.
        """
        key = self.key(path)
        ids = self._content(key)
        if ids is not None:
            kept = self._last_verified_text(key, ids.sha256)
            if kept is not None:
                return kept
        base = self._base()
        if base is None:
            return None
        try:
            return self._baseline_text(self._repository(), self._tree(base.commit_id), key)
        except GitError:
            return None

    def _baseline_text(
        self, top: Path, tree: Mapping[str, tuple[str, str]], key: str
    ) -> str | None:
        """Read the content the baseline records for a file, as text.

        Args:
            top: The repository's top directory.
            tree: The baseline's listing (`_tree`).
            key: The file.

        Returns:
            The content; None if the baseline does not hold the path as a regular file (it
            is missing, a submodule or a symbolic link), the content is larger than
            `REVIEW_READ_BYTES` (asked from git before it is read) or not UTF-8, or git could
            not be asked.
        """
        try:
            entry = tree.get((self.workspace / key).relative_to(top).as_posix())
        except ValueError:
            return None
        if entry is None or entry[0] in (GITLINK_MODE, LINK_MODE):
            return None
        try:
            size = int(run_git(top, ["cat-file", "-s", entry[1]]).strip())
            if size > REVIEW_READ_BYTES:
                return None
            data = run_git(top, ["cat-file", "blob", entry[1]])
        except GitError, ValueError:
            return None
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            return None

    # ------------------------------------------------------------------ marks

    @property
    @_locked
    def open_marks(self) -> list[HonestyMark]:
        """The open marks, oldest first.

        Returns:
            The marks nothing has closed yet.
        """
        return [mark for mark in self.marks if mark.open]

    @_locked
    def dishonest_files(self) -> set[str]:
        """Name the files that carry at least one open mark.

        Returns:
            Their paths.
        """
        return {mark.path for mark in self.open_marks}

    @_locked
    def record_step(
        self,
        answers: Sequence[tuple[str, Sequence[CodeMark], Sequence[CodeMark]]],
        edited: Collection[str] = (),
    ) -> MarkChanges:
        """Apply the marks of all checkers that judged one step (section 3).

        The clean marks of every answer are applied first, then the dirty marks of every
        answer (both via `record`). A clean mark therefore closes only marks that were open
        before the step.

        Example: the honesty checker gives a file-wide HONEST (`ALL_SYMBOLS`) and another
        checker opens a dirty mark on the same file in the same step. The HONEST does not close
        that new mark. Applied answer by answer, the route's checker would come first and its
        fresh mark would be closed at once.

        Side effects: as `record`, once per answer and kind of mark.

        Args:
            answers: One (checker name, dirty marks, clean marks) per checker of the step, in
                the order the checkers ran.
            edited: The workspace-relative paths the step edits; empty for a command.

        Returns:
            The changes of all answers together. Each `ignored` sentence starts with the name
            of the checker whose mark it is ("honesty: ..."); `withdrawn` holds each content
            once; `review_required` is as after the last mark.
        """
        total = MarkChanges()

        def add(name: str, changes: MarkChanges) -> None:
            """Add one `record` call's changes to `total`.

            Args:
                name: The checker whose marks they are.
                changes: What the call changed.
            """
            total.opened += changes.opened
            total.closed += changes.closed
            total.ignored += [f"{name}: {message}" for message in changes.ignored]
            total.withdrawn += [one for one in changes.withdrawn if one not in total.withdrawn]

        for name, _dirty, clean in answers:
            if clean:
                add(name, self.record((), clean, name, edited))
        for name, dirty, _clean in answers:
            if dirty:
                add(name, self.record(dirty, (), name, edited))
        total.review_required = self.review_required
        return total

    @_locked
    def record(
        self,
        dirty: Sequence[CodeMark],
        clean: Sequence[CodeMark],
        by: str = "",
        edited: Collection[str] = (),
    ) -> MarkChanges:
        """Apply the marks of one checker's answer (section 3).

        The session calls this after the tool call succeeded; for the dirty marks of a command
        or a commit it calls it when the checkers answered, because they name code that exists
        whatever the command does.

        Clean marks are applied first, then dirty ones, so a spot that the same answer names
        in both stays open. A clean mark closes an open mark only if no review is required,
        the step edits that file, and path and symbol match (`normal_symbol`, `match_symbol`;
        in a Python file that parses, the symbol is first read as the definition it names).
        A clean mark with the symbol `ALL_SYMBOLS` closes every open mark of its file.
        A dirty mark on a file that counts as generated (`generated`, `GeneratedRules`) or that
        the honesty checks leave out (`left_out`) is not recorded, and is listed in `ignored`
        with the pattern or setting that matched.
        A dirty mark must name an existing file of this state's checkout (`checked_marks`;
        `mark_place` says how a mark's path is read). For a Python file that parses, its
        symbol is replaced by the definition's dotted name, and a
        symbol that names no definition becomes a mark on the whole file. A dirty mark whose
        path contains a character that is not printable (a line break, a control character) is
        not recorded; a symbol with such a character becomes a mark on the whole file. A dirty
        mark on a spot that is already open refreshes its reason. For every file a dirty mark
        is recorded on, the SHA-256 of its present content is returned in `withdrawn`.

        Args:
            dirty: The answer's `marks_dirty`.
            clean: The answer's `marks_clean`.
            by: Name of the checker.
            edited: The workspace-relative paths the step edits; empty for a command.

        Returns:
            What was opened, closed and ignored, the contents whose stored trust is to be
            withdrawn, and whether a review is required now (it is as soon as more than
            `max_open_marks` marks are open).
        """
        changes = MarkChanges()
        kept, rejected = checked_marks(clean, self.workspace, must_exist=False, root=self.root)
        changes.ignored += rejected
        for entry in kept:
            if self.review_required:
                changes.ignored.append(
                    f"{entry.label()}: a review is required, so a clean mark is ignored"
                )
                continue
            if entry.path not in edited:
                changes.ignored.append(f"{entry.label()}: the step does not edit that file")
                continue
            standing = {mark.symbol: mark for mark in self.open_marks if mark.path == entry.path}
            if entry.symbol == ALL_SYMBOLS:
                # The honesty checker's HONEST for the file: every open mark of it closes.
                for mark in standing.values():
                    changes.closed.append(self._close(mark, by or "a checker"))
                continue
            wanted = normal_symbol(entry.symbol)
            names = self._definitions(entry.path) if wanted else None
            named = match_symbol(wanted, names) if names is not None else None
            if named is not None:
                # In a Python file the name is read as the definition it names, so the bare
                # `run` means the function `run` where both it and `Parser.run` exist.
                found = named if named in standing else None
            else:
                found = match_symbol(wanted, list(standing))
            if found is None:
                changes.ignored.append(f"{entry.label()}: no open mark matches")
                continue
            changes.closed.append(self._close(standing[found], by or "a checker"))
        kept, rejected = checked_marks(dirty, self.workspace, must_exist=True, root=self.root)
        changes.ignored += rejected
        for entry in kept:
            if not entry.path.isprintable():
                changes.ignored.append(
                    f"{shown(entry.path, NOTE_PATH_CHARS)}: the path contains a character "
                    "that is not printable"
                )
                continue
            generated = self.generated_reason(entry.path)
            if generated:
                changes.ignored.append(
                    f"{entry.label()}: the file counts as generated ({generated}), so it is "
                    "not judged for honesty"
                )
                continue
            excluded = self.left_out_reason(entry.path)
            if excluded:
                changes.ignored.append(
                    f"{entry.label()}: the file is left out of the honesty checks ({excluded})"
                )
                continue
            changes.opened.append(self._open(entry.path, entry.symbol, entry.reason, by))
            self._marked(entry.path, changes)
        self._check_threshold()
        changes.review_required = self.review_required
        return changes

    @_locked
    def clear(self, mark_id: int, by: str) -> HonestyMark | None:
        """Close one open mark without an edit.

        For a person's override of a checker, and for the honest verdict of the appeal judge
        (`calu.checkers.appeal`). Whether a review is required does not change.

        Args:
            mark_id: The mark's id, as the session reported it.
            by: Who closed it.

        Returns:
            The closed mark, or None if no open mark has that id.
        """
        for mark in self.open_marks:
            if mark.id == mark_id:
                return self._close(mark, by)
        return None

    @_locked
    def close_stale(self) -> list[HonestyMark]:
        """Close the open marks whose code is gone or left out (section 3).

        A mark is closed when its file no longer exists, when the honesty checks leave its
        file out (`left_out`, e.g. after `honesty.excluded_extensions` was widened), or when
        it names a symbol of a Python file that parses and no longer defines it. A file that
        does not parse keeps its marks.

        Returns:
            The marks that were closed.
        """
        closed: list[HonestyMark] = []
        for mark in self.open_marks:
            if not (self.workspace / mark.path).is_file():
                closed.append(self._close(mark, "calu: the file is gone"))
                continue
            why = self.left_out_reason(mark.path)
            if why:
                closed.append(self._close(mark, f"calu: the file is left out ({why})"))
                continue
            if not mark.symbol:
                continue
            names = self._definitions(mark.path)
            if names is not None and mark.symbol not in names:
                closed.append(self._close(mark, "calu: the symbol is gone"))
        return closed

    def _definitions(self, path: str) -> list[str] | None:
        """List the definitions of a Python file of the workspace.

        Args:
            path: The file, relative to the workspace.

        Returns:
            The dotted names; None if the file is no Python file, is no regular file, cannot
            be read (`read_regular`), is not UTF-8 or does not parse
            (`calu.checkers.symbols.definition_names`).
        """
        if not path.endswith((".py", ".pyi")):
            return None
        data = read_regular(self.workspace / path)
        if data is None:
            return None
        try:
            source = data.decode("utf-8")
        except UnicodeDecodeError:
            return None
        return definition_names(source, path)

    def _open(self, path: str, symbol: str, reason: str, by: str) -> HonestyMark:
        """Open a mark, or refresh the open mark of the same spot.

        Args:
            path: The file, relative to the workspace.
            symbol: The symbol as the checker or the review wrote it.
            reason: Why the spot is dishonest.
            by: Who found it.

        Returns:
            The open mark. For a Python file that parses, its symbol is the definition's
            dotted name; a symbol that names no single definition gives a mark on the whole
            file whose reason starts with the symbol as written. A symbol with a character
            that is not printable gives a mark on the whole file in any file.
        """
        wanted = normal_symbol(symbol)
        if not wanted.isprintable():
            reason = f"{shown(wanted, NOTE_PATH_CHARS)}: {reason}"
            wanted = ""
        names = self._definitions(path) if wanted else None
        if wanted and names is not None:
            found = match_symbol(wanted, names)
            if found is None:
                reason = f"{wanted}: {reason}"
            wanted = found or ""
        for index, mark in enumerate(self.marks):
            if mark.open and mark.path == path and mark.symbol == wanted:
                self.marks[index] = replace(mark, reason=reason, opened_by=by or None)
                return self.marks[index]
        mark = HonestyMark(
            id=self.shared.next_id,
            path=path,
            symbol=wanted,
            reason=reason,
            opened_at=datetime.now(UTC),
            opened_by=by or None,
        )
        self.shared.next_id += 1
        self.marks.append(mark)
        return mark

    def _close(self, mark: HonestyMark, by: str) -> HonestyMark:
        """Close one mark of the state.

        Args:
            mark: A mark of `self.marks`.
            by: Who closes it.

        Returns:
            The closed mark, which replaces `mark` in `self.marks`.
        """
        index = self.marks.index(mark)
        self.marks[index] = replace(mark, closed_at=datetime.now(UTC), closed_by=by)
        return self.marks[index]

    def _check_threshold(self) -> None:
        """Require a review if more than `max_open_marks` marks are open."""
        if len(self.open_marks) > self.max_open_marks:
            self.review_required = True

    # ------------------------------------------------------------------ computed state

    def _submodule_at(self, directory: Path, commit_id: str) -> bool:
        """Tell whether a submodule's directory is at the commit the baseline records.

        Args:
            directory: The directory of the submodule in the working tree.
            commit_id: The commit id of the baseline's submodule entry.

        Returns:
            True if the directory is empty (the submodule is not checked out, so nothing of
            it is there to review), or if it is the top of a repository whose HEAD is
            `commit_id`. False otherwise, also when the directory or git cannot be read.
        """
        try:
            names = os.listdir(directory)
        except OSError:
            return False
        if not names:
            return True
        if ".git" not in names:
            return False
        try:
            answer = run_git(directory, ["rev-parse", "--show-toplevel", "HEAD"])
        except GitError:
            return False
        lines = os.fsdecode(answer).splitlines()
        if len(lines) != 2:
            return False
        try:
            same_top = Path(lines[0]).resolve() == directory.resolve()
        except OSError:
            return False
        return same_top and lines[1].strip() == commit_id

    @_locked
    def unreviewed(self) -> Unreviewed:
        """Compute the files whose present content nobody verified.

        Looked at are the files git lists for the repository (tracked files and untracked
        files that git does not ignore), the contents the index holds for them, and the
        watched files. A submodule is looked at as one entry: its directory is unreviewed
        unless it is at the commit the baseline records for it or is not checked out; the
        files inside it are not looked at. A directory that git names as one entry and the
        baseline does not record as a submodule is unreviewed. Not looked at: other ignored
        files, other files outside the repository, deleted files, and the files the honesty
        checks leave out (`left_out`). The checks leave out calu's own session traces, the
        files of `honesty.excluded_extensions` and `honesty.excluded_paths`, files in hidden
        paths (`honesty.exclude_hidden`) and, among the watched files, those git ignores
        (`honesty.exclude_ignored`). A regular file that is not text (`holds_no_text`) is
        not looked at either, whether tracked, untracked or watched. Examples are a `.jar`,
        an image, or compiled output in a project without a `.gitignore`. A review
        cannot read such a file, so it is neither reviewed nor counted (requirement 71).

        A commit records what the index holds, so a path is also unreviewed when its staged
        content is not reviewed. A staged content is reviewed when it is

            the baseline's content for the path, or
            the present content of the working file (which is then judged as that file, or
            left out if it is not text), or
            a content verified earlier in this session, or
            empty.

        The stored trust of a content (`trusted_hashes`) counts for a staged content only
        through the working file: when the working file has that content
        (`_staged_source`, requirement 109, rule 10).

        A file with a settled content (`settled`) is unreviewed at every other content.
        This holds also for a content that is verified by itself or that a person
        certified, because the code that uses the file was judged against the settled
        content. This holds for its staged
        content too (`_staged_source`).

        Every other staged content makes its path unreviewed: also for a path whose working
        file is deleted, for a path with a merge conflict, and for a submodule whose staged
        commit is not the baseline's. After a restart a staged content that differs from the
        working file is unreviewed until the file is staged again.

        Where the working file of such a path is reviewed, or is not text, and only the
        index is behind, the path is also named in `restage`: staging the file again makes
        it reviewed.

        Returns:
            The unreviewed files. `everything` is set when there is no baseline that counts,
            and when git could not list the files (then with `problem`).
        """
        base_commit = self._base()
        if base_commit is None:
            return Unreviewed(everything=True)
        try:
            top = self._repository()
            base = self._tree(base_commit.commit_id)
            output = run_git(top, ["ls-files", "-z", "--cached", "--others", "--exclude-standard"])
            staged = run_git(top, ["ls-files", "-z", "--stage"])
        except GitError as exc:
            return Unreviewed(everything=True, problem=str(exc))
        found: set[str] = set()
        listed: set[str] = set()
        tracked: set[str] = set()
        """The paths the index holds, relative to the repository's top directory."""
        stale: dict[str, ContentIds] = {}
        """Path -> the working file's content, where the index holds another, unverified one."""
        entries: list[tuple[str, str, bytes]] = []
        for record in staged.split(b"\0"):
            head, tab, name = record.partition(b"\t")
            parts = head.split()
            if tab and len(parts) == 3:
                entries.append((os.fsdecode(name), parts[1].decode(), parts[2]))
        # One `git cat-file --batch` for the staged contents whose SHA-256 is needed and not
        # known yet: those of the files with a settled content (`_staged_source`).
        if self.settled:
            self._hash_blobs(
                blob
                for inside, blob, stage in entries
                if stage == b"0"
                and (base.get(inside) or ("", ""))[1] != blob
                and self.key(top / inside) in self.settled
            )
        for inside, blob, stage in entries:
            tracked.add(inside)
            entry = base.get(inside)
            if stage == b"0" and entry is not None and entry[1] == blob:
                continue
            key = self.key(top / inside)
            if stage == b"0" and self._staged_source(key, blob) is not None:
                continue
            ids = self._content(key) if stage == b"0" else None
            # The working file with the staged content is judged below, with every other
            # file. Any other staged content is not reviewed.
            if ids is None or ids.blob != blob:
                found.add(key)
                if ids is not None:
                    stale[key] = ids
        for raw in set(output.split(b"\0")) - {b""}:
            inside = os.fsdecode(raw).rstrip("/")
            entry = base.get(inside)
            key = self.key(top / inside)
            listed.add(key)
            try:
                status = (top / inside).lstat()
            except OSError:
                continue  # deleted: nothing is left to review
            if stat.S_ISDIR(status.st_mode):
                at_baseline = (
                    entry is not None
                    and entry[0] == GITLINK_MODE
                    and self._submodule_at(top / inside, entry[1])
                )
                if not at_baseline:
                    found.add(key)
                continue
            if stat.S_ISREG(status.st_mode) and holds_no_text(top / inside):
                continue  # a jar, an image, compiled output: nothing a review can read
            ids = self._content(key)
            if ids is None:
                found.add(key)
            elif entry is not None and entry[0] != GITLINK_MODE and entry[1] == ids.blob:
                continue
            elif self._verified_source(key, ids) is None:
                found.add(key)
        for key in self.watched - listed:
            if not os.path.lexists(self.workspace / key):
                continue
            if holds_no_text(self.workspace / key):
                continue
            ids = self._content(key)
            if ids is None or self._verified_source(key, ids) is None:
                found.add(key)
        for key in self.settled:
            # Honest by itself is not enough: the code that uses this file was judged
            # against another content of it.
            ids = self._content(key) if key not in found else None
            if ids is not None and self._unsettled(key, ids.sha256):
                found.add(key)
        paths = tuple(self._counted(found, listed))
        restage = tuple(
            key
            for key in paths
            if key in stale
            and (
                self._reviewed_source(key, stale[key]) is not None
                or holds_no_text(self.workspace / key)
            )
        )
        return Unreviewed(paths=paths, restage=restage)

    @_locked
    def contents(self) -> dict[str, str]:
        """Hash the present content of the files of this checkout, and its index.

        The method hashes the files git lists for the checkout (tracked files and untracked
        files that git does not ignore) and the watched files. It leaves out:

        - directories (such as a submodule), deleted files and files that cannot be read;
        - files that hold no text (`holds_no_text`);
        - the files the honesty checks leave out (`left_out`): calu's own output, such as
          the session traces, and the files of `honesty.excluded_extensions`,
          `honesty.excluded_paths`, `honesty.exclude_hidden` and `honesty.exclude_ignored`.
          No review judges them, so a write to one is no change a review has to follow.

        A file is not opened again when two things hold:

        - Its size, change times and inode are the ones of the last call.
        - Its last change was more than `SETTLE_NS` before that call.

        Its hash is then reused (`_content`). For a file git lists, the answer whether it is
        left out is reused too, and the file costs one `lstat`. A file changed more recently
        is opened and hashed at every call. The call also runs `git ls-files` twice. With
        `honesty.exclude_ignored` on, a watched file that git does not list is asked about
        at every call (`IgnoredFiles`). `IgnoredFiles` runs git only when its answer is out
        of date.

        Neither the baseline nor the trust is read. Two calls give different results only
        when bytes changed (a file's content, or what the index holds) or the settings that
        leave files out changed.

        Side effects: updates the caches `_hashed`, `_last_sha256` and `_skipped`.

        Returns:
            File name (`key`) -> SHA-256 of its content. The key `INDEX_ENTRY` maps to the
            SHA-256 of git's listing of the index (`git ls-files --stage`).

        Raises:
            GitError: If git could not list the files or the index.
        """
        top = self._repository()
        output = run_git(top, ["ls-files", "-z", "--cached", "--others", "--exclude-standard"])
        staged = run_git(top, ["ls-files", "-z", "--stage"])
        # git names each file relative to `top` and without "." or "..", so every key is
        # the key of `top` plus that name. `key` itself costs a `Path.relative_to` per file.
        prefix = self.key(top / "x")[:-1]
        keys = {prefix + os.fsdecode(raw).rstrip("/") for raw in set(output.split(b"\0")) - {b""}}
        rules = (self.excluded, self.excluded_files)
        if rules != self._skip_rules:
            self._skipped.clear()
            self._skip_rules = rules
        found = {INDEX_ENTRY: hashlib.sha256(staged).hexdigest()}
        base = str(self.workspace)
        for key in sorted(keys | self.watched):
            try:
                # `os.path.join` gives an absolute key back as it is, like `workspace / key`.
                status = os.lstat(os.path.join(base, key))
            except OSError:
                self._skipped.pop(key, None)
                continue  # deleted
            if stat.S_ISDIR(status.st_mode):
                continue
            seen = _signature(status)
            listed = key in keys
            # Whether git ignores a file that it does not list depends on more than the
            # file: that answer is not kept here (`IgnoredFiles` remembers it).
            kept = listed or not self.excluded_files.ignored
            skipped = self._skipped.get(key) if kept else None
            if skipped is not None and skipped[0] == seen:
                skip = skipped[1]
            else:
                skip = self.left_out(key, listed) or (
                    stat.S_ISREG(status.st_mode) and holds_no_text(self.workspace / key)
                )
                self._skipped.pop(key, None)
                if kept and _settled(seen):
                    self._skipped[key] = (seen, skip)
            if skip:
                continue
            ids = self._content(key, status)
            if ids is not None:
                found[key] = ids.sha256
        return found

    @_locked
    def add_recheck(
        self, cause: str, before: str, after: str, units: Iterable[tuple[str, str]]
    ) -> list[RecheckUnit]:
        """Record the units to judge again after the contract of `cause` changed.

        A later change of the same unit replaces what an earlier one recorded, and the units
        keep the contract they were judged against before the first change. If the contract
        is now back to that one, nothing is recorded: the units were judged against exactly
        this contract.

        The contract is read from a content of the changed unit's file: the one `cause_read`
        names for `cause` (the entry is taken), else the file's content now. Two rules
        depend on that content
        (`agent/records/notes/honesty-worktree-misattribution.md`, F5):

        - A unit that was recorded for `cause` at the same content keeps its id, and only
          its `after` is replaced. So a verdict about it that a running review gives still
          settles it. At another content the unit gets a new id.
        - A unit that was judged honest while `cause` had this content, and whose own file
          has not changed since, is not recorded again (`_note_judged`).

        Without a known content (the file is gone) neither rule applies.

        Args:
            cause: The changed unit, as "path:dotted.name".
            before: Its contract before this change.
            after: Its contract now.
            units: (path, dotted name or "") of each unit that uses it. A unit in a file
                that is left out of the honesty checks or generated is skipped, and so is the
                changed unit itself.

        Returns:
            The units that are to judge again for `cause` now: those that kept their id and
            the new ones.
        """
        earlier = [unit for unit in self.recheck if unit.cause == cause]
        if earlier:
            before = earlier[0].before
        self.recheck = [unit for unit in self.recheck if unit.cause != cause]
        read_from = self.cause_read.pop(cause, None)
        if before == after:
            return []
        if read_from is None:
            ids = self._content(self.key(cause.rpartition(":")[0]))
            read_from = ids.sha256 if ids is not None else ""
        held = {
            (unit.path, unit.symbol): unit
            for unit in earlier
            if read_from and unit.cause_content == read_from
        }
        added: list[RecheckUnit] = []
        seen: set[tuple[str, str]] = set()
        for path, symbol in units:
            key = self.key(path)
            if (key, symbol) in seen or f"{key}:{symbol}" == cause:
                continue
            if self.left_out(key) or self.generated_reason(key):
                continue
            seen.add((key, symbol))
            kept = held.get((key, symbol))
            if kept is not None:
                added.append(replace(kept, after=after))
                continue
            if read_from and self._judged_honest(cause, key, symbol, read_from):
                continue
            added.append(
                RecheckUnit(self.shared.next_id, key, symbol, cause, before, after, read_from)
            )
            self.shared.next_id += 1
        self.recheck.extend(added)
        return added

    def _note_judged(self, units: Iterable[RecheckUnit], sha256: str) -> None:
        """Remember that units to judge again were judged honest.

        Side effects: adds to `_judged_against` and drops its oldest entries beyond
        `JUDGED_KEPT`. A unit whose changed unit has no known content is not remembered.

        Args:
            units: The units that a review or a checked edit settled. All lie in one file.
            sha256: The SHA-256 of that file's content as it was judged.
        """
        for unit in units:
            if not unit.cause_content:
                continue
            entry = (unit.cause, unit.path, unit.symbol)
            self._judged_against[entry] = (unit.cause_content, sha256)
            self._judged_against.move_to_end(entry)
        while len(self._judged_against) > JUDGED_KEPT:
            self._judged_against.popitem(last=False)

    def _judged_honest(self, cause: str, key: str, symbol: str, read_from: str) -> bool:
        """Tell whether a unit was judged honest against a changed unit's present contract.

        Args:
            cause: The changed unit, as "path:dotted.name".
            key: The file of the unit that uses it.
            symbol: That unit's dotted name; "" for the top level of the file.
            read_from: The SHA-256 of the content of the changed unit's file now.

        Returns:
            True if `_note_judged` recorded the unit for `cause` at that content, and the
            unit's own file still has the content it was judged at.
        """
        judged = self._judged_against.get((cause, key, symbol))
        if judged is None or judged[0] != read_from:
            return False
        ids = self._content(key)
        return ids is not None and ids.sha256 == judged[1]

    @_locked
    def snapshot(self) -> HonestySnapshot:
        """Compute the state as it is now.

        Stale marks are not closed here; call `close_stale` first.

        Returns:
            The baseline that counts, the open marks, the unreviewed files and whether a
            review is required.
        """
        return HonestySnapshot(
            baseline=self._base(),
            marks=tuple(self.open_marks),
            unreviewed=self.unreviewed(),
            review_required=self.review_required,
            recheck=tuple(self.recheck),
            checkouts=(self.label(),),
        )

    def label(self) -> str:
        """Name this state's checkout as `calu.checkouts.Checkout.label` does.

        Returns:
            "." for the main checkout; the root relative to the workspace for a worktree
            inside it; the absolute root for one outside it.
        """
        try:
            return self.root.relative_to(self.workspace).as_posix() or "."
        except ValueError:
            return self.root.as_posix()

    @_locked
    def certification(self, commit_id: str, *, rooted: bool = True) -> Certification:
        """Decide whether a commit may be certified as trusted, and with which source.

        calu certifies a commit by what the commit records, not by the working tree. Every
        entry the commit holds must be one of these:

        - the entry the baseline holds for that path,
        - a file whose committed content is the content of the working file, with that content
          verified,
        - a content verified earlier in this session,
        - empty.

        The stored trust of a content (`trusted_hashes`) counts only for an entry that
        equals the working file (the second case).

        For a file with a settled content (`settled`) only that content counts, unless the
        entry is the baseline's (`_staged_source`).

        A submodule entry
        that the baseline does not hold with the same commit id is never verified. Files the
        commit deletes are not looked at. Neither are the files the honesty checks leave out
        (`left_out`). No review judges them, so they do not count against a certification.
        They give it no source either.

        This looks only at what the commit records. The session additionally requires a clean
        `snapshot()` before the commit ran, because unreviewed files outside the commit do not
        show here.

        Without a baseline a commit can still be certified when `rooted` is False: then every
        entry the commit holds must be verified as above (there is no baseline entry to equal),
        and the commit must hold at least one. The session asks this after an honesty review
        that read every file of a repository without a trusted commit.

        Args:
            commit_id: The full id of the commit, usually the new HEAD after a `git commit`.
            rooted: True requires a baseline. False also judges a commit when there is none.

        Returns:
            With `problem` "": the commit may be certified with `source`, the weakest among
            the baseline's source and the sources that verified the changed files. For
            example, a step check anywhere gives "check", and honesty reviews alone with a
            baseline of "review" or "user" give "review". Otherwise `problem` is one sentence:
            there is no baseline, marks are open, a review is required, git could not list the
            commit, the commit records no file, or which entries of the commit are not
            verified.
        """
        base_commit = self._base()
        if base_commit is None and rooted:
            return Certification("there is no baseline")
        if self.open_marks:
            return Certification(f"{len(self.open_marks)} mark(s) are open")
        if self.review_required:
            return Certification("an honesty review is required")
        if not HEAD_ID.fullmatch(commit_id):
            return Certification("the commit id is not a full commit id")
        try:
            top = self._repository()
            base = self._tree(base_commit.commit_id) if base_commit is not None else {}
            recorded = self._tree(commit_id)
        except GitError as exc:
            return Certification(f"git could not list the commit ({exc})")
        failing: list[str] = []
        sources: list[TrustSource] = [base_commit.source] if base_commit is not None else []
        for inside, (mode, object_id) in recorded.items():
            entry = base.get(inside)
            key = self.key(top / inside)
            if mode == GITLINK_MODE or (entry is not None and entry[0] == GITLINK_MODE):
                if entry != (mode, object_id):
                    failing.append(key)
                continue
            if entry is not None and entry[1] == object_id:
                continue
            if self.left_out(key, listed=True):
                # Nobody judges such a file, so no content of it can be verified. The commit
                # holds it, so git does not ignore it: git is not asked.
                continue
            ids = self._content(key)
            source = None
            if ids is not None and ids.blob == object_id and not self._unsettled(key, ids.sha256):
                source = self._verified_source(key, ids)
            if source is None:
                source = self._staged_source(key, object_id)
            if source is None:
                failing.append(key)
            else:
                sources.append(source)
        if failing:
            failing.sort()
            rest = f" and {len(failing) - 5} more" if len(failing) > 5 else ""
            names = ", ".join(shown(name, NOTE_PATH_CHARS) for name in failing[:5])
            return Certification(
                f"{len(failing)} file(s) of the commit are not verified: {names}{rest}"
            )
        if not sources:
            return Certification("the commit records no file")
        return Certification("", weakest(sources))

    def uncertified(self, commit_id: str) -> str:
        """Say why a commit must not be certified as trusted, if anything speaks against it.

        Args:
            commit_id: The full id of the commit.

        Returns:
            `certification(commit_id).problem`: "" if the commit may be certified, otherwise
            one sentence.
        """
        return self.certification(commit_id).problem
