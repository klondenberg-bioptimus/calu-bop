"""The honesty reviewer: an agent that judges whole files or their changes for honesty.

An honesty review (`calu.session.Session.honesty_review`, specification section 4) judges the
files that are unreviewed or carry marks. calu computes which files those are and what the
reviewer is shown (`calu.honesty.HonestyState.review_plan`); this module only asks the model:

    files of the plan
      -> batches (`batches`: at most `batch_files` files and `batch_bytes` bytes each)
      -> one agent run per batch, at most `concurrency` at a time, each with `usage_limits`
      -> one `FileReview` per file: honest, or findings (symbol, reason); or, for a file shown
         as a diff, "needs the whole file" (`FileVerdict.needs_whole_file`)
      -> a second round of batches for those files, each whole if it fits `file_bytes`
         (`whole_files`); a longer one is not judged (`ReviewOutcome.unjudged`)

The agent has the instructions `system/honesty-review.md` followed by the honesty rules, and
the read-only tools of `calu.checkers.tools`. The files' texts are untrusted data and are put
in code fences that they cannot close.

A review counts only as a whole. If one batch fails, or the review takes longer than
`timeout_s`, the review has failed and returns no result for any file, so nothing is
verified. A batch fails on a model error, on a run over its limits, and on an answer that
leaves out a file of the batch, names a file that is not in it or contradicts itself.
"""

from __future__ import annotations

import logging
import secrets
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

import anyio
from pydantic import BaseModel, Field
from pydantic_ai import Agent, UsageLimits
from pydantic_ai.capabilities import Caching, Toolset
from pydantic_ai.models import Model

from calu.checkers.rules import Rules
from calu.checkers.tools import CodeTools
from calu.honesty import (
    NOTE_PATH_CHARS,
    NOTE_REASON_CHARS,
    REVIEW_FILE_BYTES,
    FileReview,
    Finding,
    ReviewFile,
    shown,
)
from calu.markdown import fence
from calu.models import MAX_ANSWER_TOKENS, cache_settings, run_bounded

log = logging.getLogger(__name__)

BATCH_BYTES = 300_000
"""The default of `honesty.review_batch_bytes`: the largest number of bytes (UTF-8) of file
texts in one batch. A file whose text alone is longer gets a batch of its own
(`honesty.review_file_bytes` bounds the text of one file)."""


class ReviewFinding(BaseModel):
    """One spot of a file that the reviewer found dishonest."""

    symbol: str = Field(
        default="",
        description=(
            "The function, method or class, e.g. `fields` or `Parser.fields`. Empty if the "
            "whole file is meant."
        ),
    )
    reason: str = Field(
        description=(
            "What disagrees with what, and both ways to settle it: change the code to do what "
            "the name and documentation say, or change the name and documentation to say what "
            "the code does. Favour neither; the coding agent decides which behaviour is "
            "intended. One or two sentences."
        )
    )


class FileVerdict(BaseModel):
    """The reviewer's answer about one file of a batch."""

    file: int = Field(description="The number of the file, as its heading gives it.")
    honest: bool = Field(
        description=(
            "True if the names and the documentation of the shown code say what it does, by "
            "the honesty rules. False needs at least one finding."
        )
    )
    findings: list[ReviewFinding] = Field(
        default_factory=list[ReviewFinding], description="Empty for an honest file."
    )
    needs_whole_file: bool = Field(
        default=False,
        description=(
            "Only for a file shown as a diff: true if the change cannot be judged from the "
            "shown lines and the file's own tools, e.g. a changed body whose documentation "
            "lies outside them. The whole file is then reviewed in a second request, and "
            "`honest` and `findings` of this answer are ignored."
        ),
    )


class ReviewAnswer(BaseModel):
    """The reviewer's answer about one batch: one verdict per file."""

    files: list[FileVerdict] = Field(description="One entry for every file of the request.")


class ReviewFailed(Exception):
    """One batch of an honesty review gave no usable answer; the message says why."""


@dataclass(frozen=True)
class ReviewOutcome:
    """The result of one honesty review by the model."""

    results: dict[str, FileReview] = field(default_factory=dict[str, FileReview])
    """Path -> the verdict, for every file that was handed in and not in `unjudged`. Empty if
    `problem` is set."""
    unjudged: dict[str, str] = field(default_factory=dict[str, str])
    """Path -> why the review did not judge the file: the reviewer asked for the whole file,
    and it is too large (`whole_files`). Such a file stays unreviewed."""
    problem: str = ""
    """"" if every batch answered; otherwise one sentence saying why the review failed."""
    input_tokens: int = 0
    """The input tokens of every request of the review, those read from the cache included."""
    output_tokens: int = 0
    cache_read_tokens: int = 0
    """How many of `input_tokens` the provider read from its prompt cache."""


def batches(
    files: Sequence[ReviewFile], batch_files: int, batch_bytes: int = BATCH_BYTES
) -> list[list[ReviewFile]]:
    """Split the files of a review into batches, in the given order.

    Args:
        files: The files for the reviewer.
        batch_files: The largest number of files in one batch; at least 1.
        batch_bytes: The largest sum of the sizes (UTF-8 bytes) of the files' texts and
            excerpts in one batch.

    Returns:
        The batches. A batch is closed when the next file would make it larger than either
        limit; a file whose text alone is longer than `batch_bytes` is a batch of its own.
    """
    found: list[list[ReviewFile]] = []
    current: list[ReviewFile] = []
    size = 0
    for file in files:
        own = len(file.text.encode("utf-8")) + len(file.excerpts.encode("utf-8"))
        if current and (len(current) >= batch_files or size + own > batch_bytes):
            found.append(current)
            current, size = [], 0
        current.append(file)
        size += own
    if current:
        found.append(current)
    return found


def batch_prompt(batch: Sequence[ReviewFile], baseline: str, ask: str = "") -> str:
    """Render the request for one batch.

    Args:
        batch: The files of the batch.
        baseline: The short id of the baseline commit, or "" without a baseline.
        ask: The sentence that says what to answer; "" asks for an answer about each file.

    Returns:
        A heading and one line about the baseline and what to answer. Then, for each file:

        - "## File N: path";
        - the open marks on it, with the note that their reasons describe an earlier
          content and only say where to look;
        - each unit to judge again (`ReviewFile.recheck`), with the unit it uses and that
          unit's signature and doc comment before and now, or before only when that unit
          was removed or renamed; for an imported module, its code that runs at import
          before and now;
        - whether the whole file follows or its change, and since when (the baseline, or the
          content last verified, as `ReviewFile.against` says);
        - that text in a code fence;
        - for a file shown as a diff with marks or units to judge again: the present source
          of those definitions (`ReviewFile.excerpts`) in a second fence.

        Paths, symbols and reasons are rendered on one line each (`shown`).
    """
    parts = [
        "# Files to review",
        (
            f"The baseline is the trusted commit {baseline}. Its code is verified."
            if baseline
            else "There is no baseline: no code of this project is verified yet."
        )
        + " "
        + (ask or f"Answer for each of the {len(batch)} file(s) below."),
    ]
    for number, file in enumerate(batch, start=1):
        lines = [f"## File {number}: {shown(file.path, NOTE_PATH_CHARS)}"]
        if file.marks:
            spots = "; ".join(
                (shown(mark.symbol, NOTE_PATH_CHARS) or "the whole file")
                + f" ({shown(mark.reason, NOTE_REASON_CHARS)})"
                for mark in file.marks
            )
            # The reasons were written about an earlier content of this file or of the code
            # it uses. Shown as a plain statement, a small model takes them for the present
            # (the owner's case of 2026-12-10: a reverted callee kept both marks).
            lines.append(
                f"Recorded as dishonest before this review: {spots}. These reasons were "
                "written about the code as it was then, and it may have changed since, here "
                "or in the code this file uses. They only say where to look: judge what the "
                "code does now."
            )
        for unit in file.recheck:
            where = shown(unit.symbol, NOTE_PATH_CHARS) or "the top level of the file"
            used = shown(unit.cause, NOTE_PATH_CHARS)
            if unit.cause.endswith(":"):
                lines.append(
                    f"To judge again: {where} imports {shown(unit.used(), NOTE_PATH_CHARS)}, "
                    "whose code that runs at import changed. Importing it now does what the "
                    "second block shows; the first block is what ran at import before (an "
                    "empty block: nothing but definitions):"
                )
                lines.append(fence(unit.before, "python"))
                lines.append(fence(unit.after, "python"))
            elif unit.after:
                lines.append(
                    f"To judge again: {where} uses {used}, whose signature or doc comment "
                    "changed. It was judged honest against the old contract. The contract "
                    "before and now:"
                )
                lines.append(fence(unit.before, "python"))
                lines.append(fence(unit.after, "python"))
            else:
                lines.append(
                    f"To judge again: {where} uses {used}, which was removed or renamed. It "
                    "was judged honest against the old contract, shown here; read the code to "
                    "see what it calls now:"
                )
                lines.append(fence(unit.before, "python"))
        lines.append(
            "The whole file:"
            if file.whole
            else "The change of the file since the baseline, as a unified diff:"
            if file.against == "baseline"
            else (
                "The change of the file since its content was last verified (by a checked "
                "edit or a review), as a unified diff; that content was honest:"
            )
        )
        lines.append(fence(file.text, "" if file.whole else "diff"))
        if file.excerpts:
            lines.append("The marked definitions as they are now:")
            lines.append(fence(file.excerpts, "python"))
        parts.append("\n".join(lines))
    return "\n\n".join(parts)


def verdicts(
    batch: Sequence[ReviewFile], answer: ReviewAnswer
) -> tuple[dict[str, FileReview], list[ReviewFile]]:
    """Turn the reviewer's answer about a batch into the result per file.

    Args:
        batch: The files of the batch, in the order of their numbers.
        answer: The model's answer.

    Returns:
        (path -> `FileReview` with the SHA-256 and the mark ids of the plan, and the findings;
        the files shown as a diff that the reviewer asked to read whole, which have no
        result yet).

    Several entries about one file are taken as one (a model sometimes answers once per unit
    of a file): the file is honest only if every entry says so, the findings are those of
    all entries, and the whole file is wanted if one entry asks for it.

    A file that was shown whole gets no second round. If an entry asks for its whole file,
    the request is ignored and the file gets a result like any other. That result is
    checked: if the entry calls the file honest with findings, or dishonest without one,
    the batch fails.

    Raises:
        ReviewFailed: If the answer leaves out a file of the batch or names one that is not in
            it. It is also raised if the answer calls a file honest and names findings for
            it, calls it dishonest without a finding, or has a finding without a reason.
            Each entry that does not ask for the whole file is checked on its own. For a
            file that gets a result, the merged entries are checked again; an entry that
            asks for the whole file is checked only there. A file that goes to the second
            round is not checked further.
    """
    numbers = sorted(verdict.file for verdict in answer.files)
    if sorted(set(numbers)) != list(range(1, len(batch) + 1)):
        raise ReviewFailed(
            f"the answer names the files {numbers} of a batch of {len(batch)} file(s)"
        )
    merged: dict[int, FileVerdict] = {}
    for verdict in answer.files:
        if not verdict.needs_whole_file and verdict.honest == bool(verdict.findings):
            raise ReviewFailed(
                f"the answer about file {verdict.file} says honest={verdict.honest} with "
                f"{len(verdict.findings)} finding(s)"
            )
        earlier = merged.get(verdict.file)
        if earlier is None:
            merged[verdict.file] = verdict
            continue
        merged[verdict.file] = FileVerdict(
            file=verdict.file,
            honest=earlier.honest and verdict.honest,
            findings=[*earlier.findings, *verdict.findings],
            needs_whole_file=earlier.needs_whole_file or verdict.needs_whole_file,
        )
    found: dict[str, FileReview] = {}
    wanted: list[ReviewFile] = []
    for verdict in merged.values():
        file = batch[verdict.file - 1]
        if verdict.needs_whole_file and not file.whole:
            wanted.append(file)
            continue
        if verdict.honest == bool(verdict.findings):
            raise ReviewFailed(
                f"the answer about file {verdict.file} says honest={verdict.honest} with "
                f"{len(verdict.findings)} finding(s)"
            )
        if any(not finding.reason.strip() for finding in verdict.findings):
            raise ReviewFailed(f"a finding about file {verdict.file} has no reason")
        found[file.path] = FileReview(
            file.sha256,
            tuple(
                Finding(finding.symbol.strip(), finding.reason.strip())
                for finding in verdict.findings
            ),
            marks=tuple(mark.id for mark in file.marks),
            recheck=tuple(unit.id for unit in file.recheck),
        )
    return found, wanted


def whole_files(
    wanted: Sequence[ReviewFile], file_bytes: int
) -> tuple[list[ReviewFile], dict[str, str]]:
    """Turn the files the reviewer asked to read whole into the files of a second round.

    Args:
        wanted: Files shown as a diff whose verdict asked for the whole file.
        file_bytes: `honesty.review_file_bytes`: the largest text for one file.

    Returns:
        (the files shown whole, with their present content and their marks; path -> why a
        file is not judged, for each whole content longer than `file_bytes`).
    """
    second: list[ReviewFile] = []
    unjudged: dict[str, str] = {}
    for file in wanted:
        if len(file.content.encode("utf-8")) > file_bytes:
            unjudged[file.path] = (
                f"the reviewer needed the whole file, which is larger than {file_bytes} bytes"
            )
            continue
        second.append(
            ReviewFile(
                file.path,
                file.sha256,
                file.content,
                whole=True,
                marks=file.marks,
                recheck=file.recheck,
            )
        )
    return second, unjudged


@dataclass
class HonestyReviewer:
    """The reviewer agent of an honesty review, with its budget.

    `model` is resolved at run time, so constructing a reviewer needs no API key. The agent's
    only tools are calu's read-only code tools (`calu.checkers.tools.CodeTools`). They
    confine every read to `workspace` and apply the read deny lists of `rules`. A session gives
    the root of the checkout under review as `workspace` and its own directory as
    `named_from`.
    """

    instructions: str
    model: str | Model
    workspace: Path
    rules: Rules | None = None
    usage_limits: UsageLimits = field(
        default_factory=lambda: UsageLimits(request_limit=30, output_tokens_limit=60_000)
    )
    """The budget of one batch (`honesty.reviewer_request_limit`,
    `honesty.reviewer_output_tokens_limit`)."""
    named_from: Path | None = None
    """The directory that the review's file names are relative to. Set when it is not
    `workspace` (`CodeTools.named_from`)."""
    max_tokens: int = MAX_ANSWER_TOKENS
    """Cap on the output tokens of one answer."""
    batch_files: int = 8
    batch_bytes: int = BATCH_BYTES
    """`honesty.review_batch_bytes`: the largest text of one batch (`batches`)."""
    file_bytes: int = REVIEW_FILE_BYTES
    """`honesty.review_file_bytes`: the largest whole file of the second round."""
    concurrency: int = 4
    timeout_s: float = 600.0
    cache_key: str = field(default_factory=lambda: f"calu-{secrets.token_hex(6)}")
    """Routing hint for providers with automatic prompt caching."""

    def agent(self) -> Agent[None, ReviewAnswer]:
        """Build the Pydantic AI agent of one review.

        Returns:
            An agent with the instructions, the output type `ReviewAnswer` and the read-only
            code tools.
        """
        tools = CodeTools(workspace=self.workspace, rules=self.rules, named_from=self.named_from)
        return Agent(
            output_type=ReviewAnswer,
            instructions=self.instructions,
            name="honesty-reviewer",
            capabilities=[Caching(messages=False), Toolset(tools.toolset())],
        )

    async def review(
        self,
        files: Sequence[ReviewFile],
        baseline: str = "",
        progress: Callable[[int, int], Awaitable[None]] | None = None,
    ) -> ReviewOutcome:
        """Judge the files, in batches that run at the same time, in at most two rounds.

            round 1   every file as the plan shows it (a diff, or whole)
            round 2   the files shown as a diff whose verdict asked for the whole file
                      (`FileVerdict.needs_whole_file`), each whole if it is at most
                      `file_bytes` (`whole_files`); a longer one is not judged

        Side effects: model calls; the model's tool calls read files of the workspace.

        Args:
            files: The files of the plan that need the model. Empty returns at once.
            baseline: The short id of the baseline commit, or "".
            progress: Called after each batch that answered, with the number of finished
                batches and the number of batches known so far (the second round adds its
                batches). An exception it raises fails the review.

        Returns:
            With `problem` "": one result for every file, except those in `unjudged`.
            Otherwise no result at all and the reason: a batch failed (the other batches
            are cancelled) or the review took longer than `timeout_s`. Never raises, except
            for cancellation from outside.
        """
        groups = batches(files, self.batch_files, self.batch_bytes)
        if not groups:
            return ReviewOutcome()
        agent = self.agent()
        settings = cache_settings(self.model, f"{self.cache_key}-honesty-review")
        results: dict[str, FileReview] = {}
        wanted: list[ReviewFile] = []
        unjudged: dict[str, str] = {}
        problems: list[str] = []
        tokens = [0, 0, 0]
        done = 0
        total = len(groups)
        limiter = anyio.Semaphore(max(1, self.concurrency))

        async def run(number: int, batch: Sequence[ReviewFile], scope: anyio.CancelScope) -> None:
            """Review one batch and keep its result; on a failure stop the other batches.

            Args:
                number: The batch's number, from 1 over both rounds, for the problem text.
                batch: Its files.
                scope: The scope around all batches of the round.
            """
            nonlocal done
            async with limiter:
                try:
                    result = await run_bounded(
                        agent,
                        batch_prompt(batch, baseline),
                        model=self.model,
                        usage_limits=self.usage_limits,
                        model_settings=settings,
                        max_tokens=self.max_tokens,
                    )
                    found, whole = verdicts(batch, result.output)
                    results.update(found)
                    wanted.extend(whole)
                    tokens[0] += result.usage.input_tokens
                    tokens[1] += result.usage.output_tokens
                    tokens[2] += result.usage.cache_read_tokens
                    done += 1
                    if progress is not None:
                        await progress(done, total)
                except Exception as exc:
                    log.warning("honesty review: batch %d failed", number, exc_info=True)
                    problems.append(
                        f"batch {number} of {total} failed ({type(exc).__name__}: {exc})"
                    )
                    scope.cancel()

        with anyio.move_on_after(self.timeout_s) as timeout:
            async with anyio.create_task_group() as group:
                for number, batch in enumerate(groups, start=1):
                    group.start_soon(run, number, batch, group.cancel_scope)
            if not problems and wanted:
                # The second round: the files whose diff was not enough, each read whole.
                second, unjudged = whole_files(wanted, self.file_bytes)
                wanted.clear()
                later = batches(second, self.batch_files, self.batch_bytes)
                total += len(later)
                async with anyio.create_task_group() as group:
                    for number, batch in enumerate(later, start=len(groups) + 1):
                        group.start_soon(run, number, batch, group.cancel_scope)
        if problems:
            return ReviewOutcome(problem=f"The honesty review failed: {problems[0]}.")
        if timeout.cancelled_caught or wanted or len(results) + len(unjudged) != len(files):
            return ReviewOutcome(
                problem=(
                    f"The honesty review failed: it took longer than {self.timeout_s:g} "
                    "seconds (honesty.review_timeout_s)."
                )
            )
        return ReviewOutcome(
            results=results,
            unjudged=unjudged,
            input_tokens=tokens[0],
            output_tokens=tokens[1],
            cache_read_tokens=tokens[2],
        )
