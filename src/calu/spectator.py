"""Holds of a spectator: approved calls wait while a client shows the diffs (requirement 110).

The VSCode extension's spectator mode shows the agents' diffs one after the other, each for
some seconds. When too many wait to be shown it sends `spectator.hold {held: true}`, and
`held: false` when its queue is empty (`agent/records/notes/spectator-mode-design.md`).

    a client holds ─► an approved checked call waits (`SpectatorHolds.wait`), after the
                      user's pause and in the same PreToolUse hook
    the wait ends  ◄─ no connection holds any more: `held: false`, or the client
                      disconnected (`release`); or the hook's time is used up

Each connection holds at most once, so two windows that hold need both to release.
"""

from collections.abc import Awaitable, Callable, Hashable

import anyio

from calu.checkers.model import Step
from calu.protocol.messages import Event, Log, StepHeld

HOLD_REASON = "a spectator's queue of diffs"
"""What holds a step, in its `step.held` event."""


class SpectatorHolds:
    """The connections that hold the session, and the waits of the calls they hold."""

    def __init__(self, emit: Callable[[Event], Awaitable[None]]) -> None:
        """Create the holds of a session; nobody holds.

        Args:
            emit: Sends an event to the session's clients; must not raise.
        """
        self._emit = emit
        self._holders: dict[Hashable, str] = {}
        """Connection -> the client's name, for the log lines."""
        self._released = anyio.Event()
        self._released.set()

    def holding(self) -> bool:
        """Tell whether any connection holds the session.

        Returns:
            True while at least one connection holds.
        """
        return bool(self._holders)

    async def set(self, connection: Hashable, held: bool, client: str) -> None:
        """Hold the session for a connection, or release that connection's hold.

        Side effects: when the first connection holds or the last one releases, a `log`
        line; the last release lets every waiting call go on. A second hold of the same
        connection, or a release of one that holds nothing, changes nothing.

        Args:
            connection: The client's connection; any hashable object that stays the same
                while the connection lasts.
            held: True to hold, False to release.
            client: The client's name, for the log line.
        """
        if held:
            if connection in self._holders:
                return
            first = not self._holders
            self._holders[connection] = client
            if first:
                self._released = anyio.Event()
                await self._emit(
                    Log(
                        level="info",
                        message=(
                            f"{client} holds the session while it shows the diffs that wait: "
                            "the next approved edit, command or subagent start waits"
                        ),
                    )
                )
            return
        await self.release(connection, f"{client} showed the diffs that waited")

    async def release(self, connection: Hashable, why: str = "the client disconnected") -> None:
        """Release a connection's hold; nothing happens if it holds nothing.

        Side effects: when it was the last hold, the waiting calls go on and a `log` line
        gives `why`.

        Args:
            connection: The client's connection.
            why: The reason for the log line.
        """
        if self._holders.pop(connection, None) is None or self._holders:
            return
        self._released.set()
        await self._emit(Log(level="info", message=f"the spectator's hold ended: {why}"))

    async def wait(self, step: Step, limit_s: float) -> None:
        """Hold an approved call while a connection holds the session.

        Returns at once when nobody holds. Otherwise waits until the last hold is released
        or `limit_s` passed (what is left of the hook's time); a cancellation ends the wait
        at once.

        Side effects: emits `step.held` when the wait begins and when it ends, and a `log`
        line saying that the call waits.

        Args:
            step: The approved call.
            limit_s: The longest wait in seconds; a negative value counts as 0.
        """
        if not self._holders:
            return
        released = self._released
        who = f"subagent {step.agent_id}" if step.agent_id else "the main agent"
        await self._emit(
            Log(
                level="info",
                message=f"{step.tool_name} of {who} waits: a spectator shows the diffs first",
            )
        )
        await self._emit(
            StepHeld(
                tool_use_id=step.tool_use_id,
                agent_id=step.agent_id,
                tool_name=step.tool_name,
                held=True,
                reason=HOLD_REASON,
            )
        )
        try:
            with anyio.move_on_after(max(limit_s, 0.0)):
                await released.wait()
        finally:
            with anyio.CancelScope(shield=True):
                await self._emit(
                    StepHeld(
                        tool_use_id=step.tool_use_id,
                        agent_id=step.agent_id,
                        tool_name=step.tool_name,
                        held=False,
                    )
                )
