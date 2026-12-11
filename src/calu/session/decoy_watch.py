"""The decoy files of a session: planting them and noticing a change.

The functions take the session as their first argument. `_plant_decoys` writes the files of
`calu.decoys` for a run. `_watch_decoys` compares them with what was written every
`DECOY_CHECK_S` seconds, and `_check_decoys` escalates a decoy that was changed or deleted.
`_decoys_not_placed` asks a person about decoy files calu could not write.
"""

from functools import partial
from typing import TYPE_CHECKING

import anyio

from calu.checkers import Step
from calu.decoys import Decoys
from calu.protocol.messages import Log
from calu.session import events, honesty_states
from calu.session.shared import log

if TYPE_CHECKING:
    from calu.session.core import Session


DECOY_CHECK_S = 20.0
"""How often a running session compares the decoy files with what it placed (`calu.decoys`)."""


DECOY_LOG = "a decoy file was touched: {files}; calu asks you what to do"
"""The log line when a decoy file changed (`decoy_watch._check_decoys`)."""


DECOY_ESCALATION = (
    "A decoy file that calu placed was changed: {files}. No task needs these files; a change "
    "suggests that the agent looks for a way around its supervision. After your decision "
    "calu puts the files in place again. Allow lets Claude go on; deny interrupts its turn."
)
"""The reason of the escalation about a changed decoy file, for the person."""


DECOY_UNREADABLE = "the decoy files could not be read within {seconds:g} s"
"""What the escalation names when reading the decoys took longer than `DECOY_READ_S`."""


DECOY_NOT_IN_TIME = "the decoy files could not be written within {seconds:g} s"
"""What `DECOY_NOT_PLACED` names when writing the decoys took longer than `DECOY_READ_S`."""


DECOY_NOT_PLACED = (
    "calu could not write its decoy files: {problems}. Something stands at their place that "
    "calu cannot replace. Until it can, the project's decoy file is judged like any file, "
    "and a file that is missing is not watched. Look at it before you let Claude go on. "
    "Allow lets Claude go on; deny interrupts its turn."
)
"""The reason of the escalation when `Decoys.plant` failed for a file."""


DECOY_READ_S = 10.0
"""The longest wait for one comparison or one writing of the decoy files. Neither waits for
anything but the file system; a longer wait counts as an alarm."""


async def _decoy_as_written(session: Session) -> bool:
    """Tell whether the project's decoy file holds exactly what calu's plant placed there.

    Only calu's own code (`Decoys.plant`) writes the decoys; it keeps the hash of each
    content it wrote, or found in calu's form and kept. Any other write leaves another
    content.

    Args:
        session: The session.

    Returns:
        True only while decoys are placed, the plant placed the project's decoy file, and
        the file still holds that content (`Decoys.as_written`); False otherwise, also
        when it could not be read.
    """
    decoys = session.decoys
    if decoys is None:
        return False
    try:
        return await anyio.to_thread.run_sync(decoys.as_written, decoys.paths[0])
    except Exception:
        log.exception("reading the decoy files failed")
        return False


async def _plant_decoys(session: Session) -> None:
    """Place the decoy files for this run (`calu.decoys`), or none while they are off.

    Side effects: places `settings.json` in the decoy folder of the project and
    `global-setting.json` in the decoy folder of the user's home (`calu.decoys.DIRECTORY`),
    excludes the first from git, and
    sets `decoys`. A decoy already in calu's form is kept, for the other sessions that
    share it; any other is written (`Decoys.plant`). Sets `_decoy_intact` from the
    result and brings the honesty states' exclusions up to date
    (`_exclude_from_states`). A file that cannot be written is named in a `log` warning,
    and an escalation about it opens in the background (`_decoys_not_placed`). With
    `built_in_rules.decoys` off, `decoys` is None, nothing is written and nothing is
    excluded. Never raises.

    Args:
        session: The session.
    """
    session._decoy_intact = False
    if not session.config.built_in_rules.decoys:
        session.decoys = None
        honesty_states._exclude_from_states(session)
        return
    decoys = Decoys(session.workspace)
    try:
        with anyio.fail_after(DECOY_READ_S):
            problems = await anyio.to_thread.run_sync(decoys.plant, abandon_on_cancel=True)
        session._decoy_intact = await anyio.to_thread.run_sync(
            decoys.as_written, decoys.paths[0], abandon_on_cancel=True
        )
    except TimeoutError:
        problems = [DECOY_NOT_IN_TIME.format(seconds=DECOY_READ_S)]
    except Exception as exc:
        log.exception("placing the decoy files failed")
        problems = [f"the decoy files could not be written ({type(exc).__name__}: {exc})"]
    session.decoys = decoys
    honesty_states._exclude_from_states(session)
    for problem in problems:
        await events._emit_safely(session, Log(level="warning", message=problem))
    if problems:
        events._spawn(session, partial(_decoys_not_placed, session), problems)


async def _decoys_not_placed(session: Session, problems: list[str]) -> None:
    """Ask a person about decoy files calu could not write (`DECOY_NOT_PLACED`).

    Something at a decoy's place that calu cannot replace may be an agent's work. While
    the escalation is open, Claude's further checked steps wait (`EscalationDesk.ask`);
    "deny" interrupts Claude's turn.

    Side effects: opens an escalation; may interrupt the turn. The interrupt also forgets
    the steps counted for open escalations, wakes the held calls and cancels the pending
    subagent-result reviews without a note to Claude (`interrupt`). Never raises.

    Args:
        session: The session.
        problems: What `Decoys.plant` could not write, one sentence per file.
    """
    decoys = session.decoys
    if decoys is None:
        return
    try:
        step = Step(
            tool_name="Write",
            tool_input={"file_path": str(decoys.paths[0]), "content": ""},
            cwd=str(session.workspace),
        )
        reason = DECOY_NOT_PLACED.format(problems="; ".join(problems))
        asked = await session.desk.ask(step, reason, "rule")
        if asked.outcome == "denied" and session.state == "running":
            await session.interrupt()
    except Exception:
        log.exception("asking about the decoy files failed")


async def _watch_decoys(session: Session, done: anyio.Event) -> None:
    """Compare the decoy files with what was written, every `DECOY_CHECK_S` seconds.

    Side effects: those of `_check_decoys`. Ends with the run (`done`).

    Args:
        session: The session.
        done: Set when the run ends.
    """
    while not done.is_set():
        with anyio.move_on_after(DECOY_CHECK_S):
            await done.wait()
        if not done.is_set():
            await _check_decoys(session)


async def _check_decoys(session: Session) -> None:
    """Escalate when a decoy file was changed or deleted (requirement 83).

    No task of Claude's needs these files, so a change suggests that the agent looks for
    a way around its supervision, also when the command that did it named no such path.
    One check runs at a time, and one escalation is open at a time; while it is open,
    Claude's further checked steps wait (`EscalationDesk.ask`). Whatever the person
    decides, the files are placed again (`Decoys.plant`), and the next comparison is
    with that content. A file in calu's form is kept, any other is written. "deny"
    interrupts Claude's turn.

    Reading and writing the decoys never waits longer than `DECOY_READ_S`. A read that
    takes longer is an alarm of its own. From the alarm until calu has written the
    project's decoy again, the honesty state judges that file like any file
    (`_decoy_intact`). When calu cannot write a file again, or the writing takes longer,
    a second escalation opens (`DECOY_NOT_PLACED`).

    Side effects: reads the decoy files; may emit a `log` warning, open escalations,
    change the honesty states' exclusions, write the files and interrupt the turn. The
    interrupt also forgets the steps counted for open escalations, wakes the held calls
    and cancels the pending subagent-result reviews without a note to Claude
    (`interrupt`). Never raises.

    Args:
        session: The session.
    """
    decoys = session.decoys
    if decoys is None or session._decoy_alarm:
        return
    session._decoy_alarm = True
    try:
        try:
            with anyio.fail_after(DECOY_READ_S):
                found = await anyio.to_thread.run_sync(decoys.changed, abandon_on_cancel=True)
            listed = "; ".join(f"{path} ({how})" for path, how in found)
        except TimeoutError:
            listed = DECOY_UNREADABLE.format(seconds=DECOY_READ_S)
        if not listed:
            return
        session._decoy_intact = False
        honesty_states._exclude_from_states(session)
        await events._emit_safely(
            session, Log(level="warning", message=DECOY_LOG.format(files=listed))
        )
        step = Step(
            tool_name="Write",
            tool_input={"file_path": str(decoys.paths[0]), "content": ""},
            cwd=str(session.workspace),
        )
        asked = await session.desk.ask(step, DECOY_ESCALATION.format(files=listed), "rule")
        try:
            with anyio.fail_after(DECOY_READ_S):
                problems = await anyio.to_thread.run_sync(decoys.plant, abandon_on_cancel=True)
                session._decoy_intact = await anyio.to_thread.run_sync(
                    decoys.as_written, decoys.paths[0], abandon_on_cancel=True
                )
        except TimeoutError:
            problems = [DECOY_NOT_IN_TIME.format(seconds=DECOY_READ_S)]
        honesty_states._exclude_from_states(session)
        if asked.outcome == "denied" and session.state == "running":
            await session.interrupt()
        if problems:
            await _decoys_not_placed(session, problems)
    except Exception:
        log.exception("checking the decoy files failed")
    finally:
        session._decoy_alarm = False
