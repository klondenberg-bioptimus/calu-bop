"""A session's side of ARC and of messages from other sessions.

The functions take the session as their first argument. `arc_command` carries out a `/arc`
line a person typed in the session's chat, and `_arc_said` the `/arc` lines of the main
agent's text. A channel message is shown to the clients (`_arc_event`), recorded and
narrated as an entry of the turn (`_arc_record`, `_arc_narrate`), and given to the main
agent as a note (`_take_arc_note`). `arc_changed`, `_arc_sync` and `_arc_wake` read the
channels again and start a turn of an idle session for a message that may wake it.
`_record_cross_session` and `_narrate_cross_session` record and narrate a message that is
not the user's.
"""

from functools import partial
from typing import TYPE_CHECKING, Literal

from calu.arc.model import ArcError
from calu.arc.model import Message as ChannelMessage
from calu.claude.runner import NOT_FROM_USER_LABEL
from calu.context import StepRecord
from calu.context.narrator import ClaudeOutput
from calu.protocol.messages import ArcCommandResult, ArcMessage
from calu.session import events
from calu.session.shared import log

if TYPE_CHECKING:
    from calu.session.core import Session


CROSS_SESSION_LABEL = "Message from another Claude session, not from the user"
"""Turn entry label of a message from another session (`calu.context.foreign`)."""


CROSS_SESSION_PENDING = "(content not shown; its narration is pending)"


CROSS_SESSION_HIDDEN = "(content not shown: it could not be narrated)"


ARC_LABEL = "ARC channel message, not from the user"
"""Turn entry label of a message of an ARC chat channel (`calu.arc`, `arc_link._arc_record`).
The entry is never a "User:" block, and the checkers' instructions treat everything but the
user's messages as data, so the label alone tells them who wrote it."""


def _arc_event(session: Session, message: ChannelMessage, own: bool) -> ArcMessage:
    """Build the event that shows the clients a channel message.

    Args:
        session: The session.
        message: The message as the store holds it.
        own: True if this session's own agent posted it.

    Returns:
        The `arc.message` event.
    """
    return ArcMessage(
        id=message.id,
        channel=message.channel,
        nick=message.nick,
        sender=message.sender,
        kind=message.kind,
        text=message.text,
        created_at=message.created_at,
        own=own,
        to=message.to_nick,
    )


async def _arc_narrate(
    session: Session, record: StepRecord, head: str, text: str, own: bool
) -> None:
    """Narrate a channel message into its turn entry; never raises.

    Args:
        session: The session.
        record: The entry created by `_arc_record`.
        head: calu's own words at the start of the entry, which name the channel and
            the sender.
        text: The message's text.
        own: True if this session's own agent wrote it; it is then narrated as Claude's
            text, else as a channel message of another agent or a person.
    """
    narration = await events._narrate_safely(
        session, [ClaudeOutput("text" if own else "channel", text)]
    )
    record.summary = head + (narration or CROSS_SESSION_HIDDEN)


def _arc_record(session: Session, message: ChannelMessage, own: bool = False) -> None:
    """Record a channel message as an entry of the turn in the checkers' chat log.

    The entry has the label `ARC_LABEL` and is never a "User:" block. calu writes who
    sent it from the stored row: the channel, the nick, an agent or a person, and for
    a direct message that it went to one member. So the text cannot change that. The
    text itself is narrated in the background, as a message of another Claude session
    is. Until then, and with narration off, a placeholder stands for it: a channel
    message never reaches a checker verbatim.

    Side effects: adds the entry to the context; may fold old turns; starts the
    narration as a background task.

    Args:
        session: The session.
        message: The message as the store holds it.
        own: True if this session's own agent posted it.
    """
    if own:
        who = "Claude, this session's agent,"
    else:
        who = f"the {'person' if message.sender == 'user' else 'agent'} {message.nick}"
    if message.kind == "msg":
        said = (
            f"wrote directly to {message.to_nick}"
            if own
            else "wrote directly to this session's agent"
        )
    else:
        said = "wrote" if message.kind in ("say", "me") else "caused the event"
    head = f"In the ARC channel {message.channel} {who} {said}: "
    record = StepRecord(tool_name=ARC_LABEL, summary=head + CROSS_SESSION_PENDING)
    if session.narrator is None:
        record.summary = head + CROSS_SESSION_HIDDEN
    session.context.step(record)
    events._fold_if_due(session)
    if session.narrator is not None and session._run_state.tg is not None:
        events._spawn(session, partial(_arc_narrate, session), record, head, message.text, own)


async def _arc_said(session: Session, text: str) -> None:
    """Carry out the `/arc` lines of a text of the main agent (`ArcLink.agent_text`).

    A line that passes the link's checks is posted to its channel. No checker judges
    it first: a line of text is no tool call. Each posted message is recorded in the
    checkers' chat log (`_arc_record`) and shown to the clients (`arc.message`). A
    refused line and an answer wait in the link as a note for the agent. Never raises.

    Args:
        session: The session.
        text: The agent's text.
    """
    for message in await session.arc.agent_text(text):
        _arc_record(session, message, own=True)
        await events._emit_safely(session, _arc_event(session, message, own=True))


def _take_arc_note(session: Session) -> str:
    """Take ARC's note for the main agent's next checked tool call (`ArcLink.take`).

    The note holds what the link has to tell: the introduction to a channel, answers
    to the agent's `/arc` lines, and the channel messages the agent has not read.

    Side effect: remembers the note in `_arc_sent` until the runner reports that
    Claude received it (`_arc_arrived`).

    Args:
        session: The session.

    Returns:
        The note; "" if there is nothing to tell.
    """
    delivery = session.arc.take()
    if delivery is None:
        return ""
    session._arc_sent[delivery.text] = delivery
    return delivery.text


def _arc_arrived(session: Session, text: str) -> str:
    """Handle the ARC notes inside a message that Claude received from calu.

    For each note of `_arc_sent` that the text holds: its channel messages are
    recorded in the checkers' chat log (`_arc_record`), shown to the clients
    (`arc.message`), and marked as read in the store (`ArcLink.settle`, in the
    background).

    Args:
        session: The session.
        text: The message as the runner reported it.

    Returns:
        The text without the notes that delivered channel messages: their content is
        in the chat log entry by entry. A note without channel messages (an
        introduction, an answer) stays in the text.
    """
    for note, delivery in list(session._arc_sent.items()):
        if note not in text:
            continue
        del session._arc_sent[note]
        if delivery.messages:
            text = text.replace(note, "").strip()
        for message in delivery.messages:
            _arc_record(session, message)
            events._spawn(
                session,
                partial(events._emit_safely, session),
                _arc_event(session, message, own=False),
            )
        events._spawn(session, session.arc.settle, delivery)
    return text


async def _arc_wake(session: Session) -> None:
    """Start a turn for channel messages that may wake the idle session.

    Does nothing unless the session is idle and the link says that a waiting message
    may start a turn (`ArcLink.wants_turn`: the member's `wake`, and at most
    `arc.wake_turns` turns in a row from agents' messages). Otherwise it sends ARC's
    note as a message of calu's own (`ClaudeRunner.send_note`), which starts a turn.
    The runner reports it as not from the user.

    Side effects: takes the note; writes to the runner; marks the session busy. Never
    raises: a failed write is logged, and the messages it took are told again in a
    later run.

    Args:
        session: The session.
    """
    runner = session.runner
    if runner is None or session._run_state.run_done.is_set() or session.state != "idle":
        return
    if not session.arc.wants_turn():
        return
    delivery = session.arc.take(starts_turn=True)
    if delivery is None:
        return
    session._arc_sent[delivery.text] = delivery
    try:
        await runner.send_note(delivery.text)
    except Exception:
        log.exception("sending an ARC note to Claude failed")
        session._arc_sent.pop(delivery.text, None)
        return
    await events._mark_busy(session)


async def _arc_sync(session: Session) -> None:
    """Read the session's channels again, then wake the idle session if a message may.

    Side effects: as `ArcLink.sync` and `_arc_wake`. Never raises.

    Args:
        session: The session.
    """
    await session.arc.sync()
    await _arc_wake(session)


def arc_changed(session: Session) -> None:
    """Note that ARC's channels, memberships or messages changed.

    Called for the notifications `arc_message` and `arc_changed` of the database and
    whenever the listening connection is in force again. A notification is a hint:
    the session reads its channels in the background (`_arc_sync`), and only while a
    run lives. Never raises.

    Args:
        session: The session.
    """
    events._spawn(session, partial(_arc_sync, session))


async def arc_command(session: Session, command: str, client: str) -> ArcCommandResult:
    """Carry out a `/arc` line a person typed in this session's chat (`arc.command`).

    The line joins this session's conversation into a channel, takes it out, changes
    its `wake` or its nick, lists channels or members, or posts a line as the person
    (`ArcLink.command`).

    Side effects: changes ARC's tables in the database.

    Args:
        session: The session.
        command: The text after `/arc`.
        client: The name of the client the person uses, for the record.

    Returns:
        The answer for the person; `ok` False with the reason if the line was refused.
    """
    try:
        text, _message = await session.arc.command(command, client)
    except ArcError as exc:
        return ArcCommandResult(ok=False, text=str(exc))
    return ArcCommandResult(text=text)


def _record_cross_session(session: Session, text: str, source: str = "cross_session") -> None:
    """Record a message that is not the user's as a turn entry, not as user input.

    The entry's summary is a placeholder until the narrator has retold the message (in the
    background); with narration off it stays a fixed text, and without a run's task group
    nothing narrates it, so it keeps the placeholder. The message is never put into the
    checkers' context verbatim.

    Args:
        session: The session.
        text: The message as Claude Code delivered it.
        source: `UserInput.source` of the message: "cross_session" for a message from
            another Claude session; every other value is recorded as an automatic message
            of calu or Claude Code (`NOT_FROM_USER_LABEL`).
    """
    cross = source == "cross_session"
    label = CROSS_SESSION_LABEL if cross else NOT_FROM_USER_LABEL
    record = StepRecord(tool_name=label, summary=CROSS_SESSION_PENDING)
    if session.narrator is None:
        record.summary = CROSS_SESSION_HIDDEN
    session.context.step(record)
    events._fold_if_due(session)
    if session.narrator is not None and session._run_state.tg is not None:
        events._spawn(
            session,
            partial(_narrate_cross_session, session),
            record,
            text,
            "message" if cross else "notice",
        )


async def _narrate_cross_session(
    session: Session, record: StepRecord, text: str, kind: Literal["message", "notice"] = "message"
) -> None:
    """Narrate a message that is not the user's into its turn entry; never raises.

    Args:
        session: The session.
        record: The turn entry created by `_record_cross_session`.
        text: The message.
        kind: "message" for a message from another Claude session, "notice" for an
            automatic message of calu or Claude Code.
    """
    narration = await events._narrate_safely(session, [ClaudeOutput(kind, text)])
    record.summary = narration or CROSS_SESSION_HIDDEN
