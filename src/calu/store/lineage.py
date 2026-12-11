"""Which recorded rows make up the history of a conversation, across resumes and forks.

A conversation is every `sessions` row with one Claude session id: a resume continues it
under a new row. A fork starts a new conversation from an earlier one (D36, D219). The first
row of the fork names the conversation it came from (`sessions.forked_from`) and the first
turn it dropped (`forked_before_turn`, NULL when it kept them all). The history of a fork is
its own rows, then the rows of its origin up to the fork point. A fork of a fork follows the
same rule, and so on:

    conversation C, a fork of B before turn 7, started at t2
      the rows of C         every turn and step
      the rows of B         turns below 7, recorded before t2
        B is a fork of A before turn 4, started at t1
      the rows of A         turns below 4 (and 7), recorded before t1

The fork itself copies only the turns its checkers still read (those not yet folded into
the chat summary, `calu.session.lifecycle._restore_context`), and none of the `steps` rows.
For a long conversation that is a small part of it. A replay to a person therefore reads the
origins.

The time bound keeps out what the origin recorded after the fork was made. The turn bound
keeps out the turns the fork dropped. Turn numbers continue across a fork, so a turn that is
in several of these rows (the fork's copy and the origin's row) is taken from the nearest one.
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Any

import psycopg

MAX_HOPS = 20
"""How many forks back the history is followed; a longer line of forks is cut there."""

SCOPE = (
    b"unnest(%s::uuid[], %s::int[], %s::int[], %s::timestamptz[])"
    b" AS h(session_id, rank, below, before)"
)
"""The rows of a `Scope` as a table expression, for a join; its four parameters are
`Scope.params()`."""


@dataclass(frozen=True)
class Hop:
    """One conversation in the line of a history, with what of it belongs to the history."""

    claude_session_id: str
    below_turn: int | None
    """Only turns with a smaller number belong to the history; None: every turn."""
    before: datetime | None
    """Only what was recorded before this time belongs to it; None: everything."""


@dataclass(frozen=True)
class Scope:
    """The `sessions` rows of a history, each with the bounds of its conversation.

    The four lists are parallel, one entry per row: the row's id, the rank of its
    conversation (0 for the conversation itself, 1 for its origin, and so on), and the
    bounds of `Hop`.
    """

    session_ids: list[str]
    ranks: list[int]
    below: list[int | None]
    before: list[datetime | None]

    def params(self) -> tuple[Any, ...]:
        """Return the parameters of `SCOPE`.

        Returns:
            The four lists, in the order `SCOPE` takes them.
        """
        return (self.session_ids, self.ranks, self.below, self.before)


async def lineage(conn: psycopg.AsyncConnection, claude_session_id: str) -> list[Hop]:
    """Follow a conversation back through the forks it came from.

    Args:
        conn: A connection with read access to `sessions`.
        claude_session_id: The conversation.

    Returns:
        The conversation itself without bounds, then its origin, the origin's origin and so
        on, each with the bounds that hold for it: the lowest dropped turn and the earliest
        fork time on the way. At most `MAX_HOPS`; a cycle ends the line.

    Raises:
        psycopg.Error: On database errors.
    """
    hops = [Hop(claude_session_id, None, None)]
    seen = {claude_session_id}
    below: int | None = None
    before: datetime | None = None
    current = claude_session_id
    while len(hops) < MAX_HOPS:
        cur = await conn.execute(
            b"SELECT forked_from, forked_before_turn, started_at FROM sessions"
            b" WHERE claude_session_id = %s AND forked_from IS NOT NULL"
            b" ORDER BY started_at LIMIT 1",
            (current,),
        )
        row = await cur.fetchone()
        if row is None or row[0] in seen:
            break
        origin, dropped, started = str(row[0]), row[1], row[2]
        if dropped is not None:
            below = dropped if below is None else min(below, dropped)
        before = started if before is None else min(before, started)
        hops.append(Hop(origin, below, before))
        seen.add(origin)
        current = origin
    return hops


async def scope(
    conn: psycopg.AsyncConnection, claude_session_id: str, until: datetime | None = None
) -> Scope:
    """Name the `sessions` rows of a conversation's history with their bounds.

    Args:
        conn: A connection with read access to `sessions`.
        claude_session_id: The conversation.
        until: Of the conversation's own rows, take only those started at or before this
            time (the history as one of its runs saw it); None takes all of them.

    Returns:
        The rows of the conversation and of each origin (`lineage`), nearest first.

    Raises:
        psycopg.Error: On database errors.
    """
    hops = await lineage(conn, claude_session_id)
    found = Scope([], [], [], [])
    for rank, hop in enumerate(hops):
        cur = await conn.execute(
            b"SELECT id::text FROM sessions WHERE claude_session_id = %s"
            b" AND (%s::timestamptz IS NULL OR started_at <= %s::timestamptz)"
            b" ORDER BY started_at",
            (hop.claude_session_id, until if rank == 0 else None, until if rank == 0 else None),
        )
        for row in await cur.fetchall():
            found.session_ids.append(str(row[0]))
            found.ranks.append(rank)
            found.below.append(hop.below_turn)
            found.before.append(hop.before)
    return found


async def turn_rows(
    conn: psycopg.AsyncConnection, rows: Scope, columns: bytes, limit: int | None = None
) -> list[tuple[Any, ...]]:
    """Read the turns of a history, one row per turn number.

    Args:
        conn: A connection with read access to `turns` and `sessions`.
        rows: The history's rows (`scope`).
        columns: The columns to read, of the alias `t` (the `turns` row).
        limit: Return only the newest this many turns; None returns all.

    Returns:
        The rows, oldest turn first. Where several rows hold the same turn number, the row
        of the nearest conversation is taken. Within one conversation, the row of the newest
        session is taken.

    Raises:
        psycopg.Error: On database errors.
    """
    query = (
        b"SELECT DISTINCT ON (t.number) " + columns + b" FROM turns t"
        b" JOIN " + SCOPE + b" ON h.session_id = t.session_id"
        b" JOIN sessions s ON s.id = t.session_id"
        b" WHERE (h.below IS NULL OR t.number < h.below)"
        b" AND (h.before IS NULL OR t.created_at < h.before)"
        b" ORDER BY t.number, h.rank, s.started_at DESC"
    )
    params: tuple[Any, ...] = rows.params()
    if limit is not None:
        query = b"SELECT * FROM (" + query + b") AS q ORDER BY 1 DESC LIMIT %s"
        params = (*params, limit)
    cur = await conn.execute(query, params)
    found = await cur.fetchall()
    return list(reversed(found)) if limit is not None else found


async def turn_count(conn: psycopg.AsyncConnection, rows: Scope) -> int:
    """Count the turns of a history.

    Args:
        conn: A connection with read access to `turns`.
        rows: The history's rows (`scope`).

    Returns:
        The number of different turn numbers within the bounds.

    Raises:
        psycopg.Error: On database errors.
    """
    cur = await conn.execute(
        b"SELECT count(DISTINCT t.number) FROM turns t"
        b" JOIN " + SCOPE + b" ON h.session_id = t.session_id"
        b" WHERE (h.below IS NULL OR t.number < h.below)"
        b" AND (h.before IS NULL OR t.created_at < h.before)",
        rows.params(),
    )
    row = await cur.fetchone()
    return int(row[0]) if row else 0


async def step_rows(
    conn: psycopg.AsyncConnection, rows: Scope, columns: bytes, limit: int
) -> list[tuple[Any, ...]]:
    """Read the steps of a history, the newest ones.

    A step of an origin belongs to the history when it was recorded before the fork and, if
    the fork dropped turns, its turn is below the first dropped one. A step without a turn
    number is then left out, because it cannot be placed.

    Args:
        conn: A connection with read access to `steps`.
        rows: The history's rows (`scope`).
        columns: The columns to read, of the alias `st` (the `steps` row).
        limit: The most steps returned, the newest ones.

    Returns:
        The rows, oldest first, ordered by the time they were recorded (`seq` counts per
        session row).

    Raises:
        psycopg.Error: On database errors.
    """
    cur = await conn.execute(
        b"SELECT " + columns + b" FROM steps st"
        b" JOIN " + SCOPE + b" ON h.session_id = st.session_id"
        b" WHERE (h.below IS NULL OR st.turn < h.below)"
        b" AND (h.before IS NULL OR st.created_at < h.before)"
        b" ORDER BY st.created_at DESC, st.seq DESC LIMIT %s",
        (*rows.params(), limit),
    )
    return list(reversed(await cur.fetchall()))
