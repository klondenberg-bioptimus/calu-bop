"""The full-screen client of a running session (`calu attach` on a terminal).

    Link (connection worker) ──Change──► CaluApp._changed ──► the widgets render the model
              ▲                                                        │
              └──────── Actions.request ◄── keys, slash commands, palette, clicks

The app holds no session data: `calu.tui.model.SessionModel` does. The app holds what belongs
to this view only -- the selected agent tab, the send mode of the composer, which open decision
the card shows, whether the side questions are open -- and turns keys into calls of
`calu.tui.actions.Actions`.

The screen, top to bottom: status bar, agent tabs, the transcript with the decision card under
it while something waits for the user (and the side panel beside both on a wide terminal), the
composer over the full width, a line of keys. Nothing that asks for a decision takes the
keyboard away: the card sits between transcript and composer, the transcript stays scrollable
and the composer usable.

Keys while the composer is empty and a decision is open: `a a` allows, `d d` denies, `n n`
writes a note first, `w w` shows what the checker saw; for a question `1`-`9` choose, `o o`
writes an own answer and Enter sends. Every letter needs a second press. For `n`, `w` and `o`
Enter does as well. Any other key after the first press types both characters, so a reply
that begins with one of these letters is typed, not taken as a command. `alt+a`, `alt+d`,
`alt+n`, `alt+w` act at once whatever the composer holds.

Every decision is bound to the escalation it was begun for. The second press, the answer to
a yes-or-no question and the keys of the detail screen name that escalation's id. They do
nothing if it is no longer open. For `CARD_SETTLE_S` after the card began to show another
item, the keys that decide are ignored.
"""

import getpass
import os
import shlex
import shutil
import signal
import socket
import subprocess
import time
from collections.abc import Callable, Coroutine, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any, ClassVar, Literal

import anyio
from pydantic import ValidationError
from rich.markdown import Markdown
from rich.text import Text
from textual import events
from textual.app import App, ComposeResult, SuspendNotSupported
from textual.binding import Binding, BindingType
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.geometry import Size
from textual.widgets import Static

from calu import asuser, herd
from calu.acp.modes import LADDER, PERMISSION_NAMES
from calu.checkouts import WORKTREES, checkout_name
from calu.controls import visible
from calu.homes import tilde_path
from calu.protocol.messages import (
    ENDED_WITH_SESSION,
    SWITCHABLE_PERMISSION_MODES,
    UsagePanelResult,
)
from calu.session_requests import SessionRequest
from calu.tui import completion, gittool, render, settings
from calu.tui.actions import Actions, Outcome
from calu.tui.adminaccess import (
    MODES,
    AdminAccess,
    AdminFailed,
    PasswordNeeded,
    Served,
    StoreAdmin,
    weakens,
)
from calu.tui.capabilities import CAPABILITIES, Capabilities
from calu.tui.commands import (
    CLAUDE_COMMANDS,
    COMMANDS,
    CaluCommands,
    Command,
    argument_completions,
    by_slash,
    completions,
    is_claude_command,
)
from calu.tui.connection import Connector, Link
from calu.tui.difftools import unified_text
from calu.tui.export import transcript_markdown
from calu.tui.model import (
    ALL,
    MAIN,
    Block,
    Change,
    Decision,
    Notice,
    SessionModel,
    StepBlock,
    TextBlock,
    TurnEndBlock,
)
from calu.tui.screens.checkers import CheckersScreen
from calu.tui.screens.confirm import ConfirmScreen
from calu.tui.screens.detail import DetailScreen, proposed_diffs
from calu.tui.screens.diff import DiffScreen
from calu.tui.screens.password import PasswordScreen
from calu.tui.screens.text import TextScreen
from calu.tui.theme import CALU_DARK, CALU_LIGHT, DARK, Palette, palette_for
from calu.tui.widgets.chrome import (
    AgentTabs,
    Buttons,
    KeyLine,
    Line,
    Lines,
    NewBelow,
    PanelList,
    Picked,
    StatusLine,
)
from calu.tui.widgets.composer import Composer
from calu.tui.widgets.transcript import Transcript

WIDE = 110
"""From this width on the side panel is a column; below it opens over the transcript (`f2`)."""

TALL = 30
"""Below this height the decision card and the composer are kept lower."""

FLUSH_S = 0.05
"""Changes of the model are drawn at most once per this many seconds (20 times per second)."""

CARD_SETTLE_S = 0.5
"""For this long after the card began to show another item, the keys that decide (`a`, `d`,
`alt+a`, `alt+d`, a digit, Enter on a question) are ignored: a key aimed at the item that was
there a moment ago must not reach the one that took its place."""

HOLD_S = 0.15
"""The second press of `a` or `d` is carried out this long after it. A third press of the
same key within that time means the key is held down and repeats: nothing is decided."""

REPEAT_QUIET_S = 0.5
"""After a held key was recognised, that letter is ignored until it has been quiet for this
long."""

STORED_SESSIONS = 200
"""How many stored sessions of the project `/sessions` asks for; the picker filters them as
the user types."""

RESIZE_S = 0.1
"""The transcript is laid out again this long after the last of a burst of resizes."""

TOAST_S = 10.0
"""A notice with the same text as one shown less than this many seconds ago is counted, not
shown again."""

ARM_KEYS = {"a": "allow", "d": "deny", "n": "note", "w": "detail", "o": "own"}
"""The plain letters of the decision card and what the second press of each does."""

ARM_LETTER = {name: letter for letter, name in ARM_KEYS.items()}

MODE_ANNOUNCE_S = 4.0
"""How long the client waits for the session to announce a mode it has stored for it."""

DOUBLE_ESCAPE_S = 1.0
"""Escape pressed twice within this many seconds interrupts the running turn."""

MODELS = ("default", "fable", "opus", "sonnet", "haiku")
"""Claude Code's model aliases offered by the model picker; `/model <id>` takes any model id."""

EFFORTS = ("default", "low", "medium", "high", "xhigh", "max")
"""The efforts a session can be started with."""

SPINNER = "◐◓◑◒"
"""Shown before the state word while the session works, one character per second."""


@dataclass
class TuiOptions:
    """How the client starts."""

    after_seq: int = 0
    """The first subscription continues after this sequence number (0: everything buffered)."""
    show_thinking: bool = True
    """Whether thinking is shown in full at the start; `alt+t` changes it."""
    theme: str = DARK
    bell: bool = True
    """Ring the terminal bell when a new decision waits."""
    toasts: bool = True
    """Show a short notice for what happened elsewhere (a decision by another client, a
    warning of the session, a changed supervision level)."""
    panel_width: int = 36
    """Columns of the side panel on a wide terminal."""
    git_tool: str = ""
    """`git_tool` of `tui.toml`: the command line `f4` starts ("" picks an installed one)."""
    keys: dict[str, str] = field(default_factory=dict)
    """Binding id -> the keys that replace its default (`[keys]` of `tui.toml`)."""
    settings_path: Path | None = None
    """Where `/theme`, `/bell` and `alt+t` store their choice; None stores nothing."""
    history_path: Path | None = None
    """Where the sent texts are kept between runs; None keeps them for this run only."""
    history: bool = True
    """Whether the stored history of the session is shown above the replayed events."""
    problems: list[str] = field(default_factory=list)
    """What was wrong with the settings file; shown once after the start."""
    read_name: bool = False
    """Whether the client reads the attached session's name from the database when it has
    attached, if that needs no password (`CaluApp._read_name`). `calu attach` sets it; tests
    and the demo leave it off, so that they open no database connection."""
    gone: Callable[[], bool] | None = None
    """Tells whether the session's process is known to be gone; a broken connection then
    ends the client at once (`Link`). None keeps trying for a few minutes."""


@dataclass
class Ask:
    """A yes-or-no question shown in the composer's header until `y`, `n`, Enter or Escape."""

    prompt: str
    yes: Callable[[], None]
    no: Callable[[], None] | None = None
    escalation_id: str | None = None
    """The escalation the question is about; the question is dropped when it closes."""
    enter_cancels: bool = False
    """True if Enter answers nothing (as Escape); False if Enter means no."""
    keys: str = "y yes · n no · esc cancels"
    """What the keys do, shown after the question."""


def _digit_bindings() -> list[BindingType]:
    """Build the bindings `alt+1` to `alt+9` and `alt+0` for the agent tabs.

    Returns:
        One binding per digit; `alt+0` selects the view of all agents.
    """
    return [
        Binding(
            f"alt+{digit}", f"tab_number({digit})", show=False, priority=True, id=f"tab-{digit}"
        )
        for digit in range(10)
    ]


class CaluApp(App[None]):
    """The full-screen client (see the module docstring)."""

    CSS_PATH = "tui.tcss"
    TITLE = "calu"
    COMMANDS: ClassVar = {CaluCommands}
    COMMAND_PALETTE_BINDING = "ctrl+p"
    AUTO_FOCUS = "#composer"
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("ctrl+d", "detach", "detach", show=False, priority=True, id="detach"),
        Binding("escape", "escape", show=False, priority=True, id="escape"),
        Binding("tab", "cycle_mode(1)", show=False, priority=True, id="mode-next"),
        Binding("shift+tab", "cycle_mode(-1)", show=False, priority=True, id="mode-previous"),
        Binding("pageup", "scroll(-1.0)", show=False, priority=True, id="page-up"),
        Binding("pagedown", "scroll(1.0)", show=False, priority=True, id="page-down"),
        Binding("shift+up", "scroll_line(-1)", show=False, priority=True, id="line-up"),
        Binding("shift+down", "scroll_line(1)", show=False, priority=True, id="line-down"),
        Binding("ctrl+home", "top", show=False, priority=True, id="top"),
        Binding("ctrl+end", "follow", show=False, priority=True, id="follow"),
        Binding("alt+left", "agent(-1)", show=False, priority=True, id="agent-previous"),
        Binding("alt+right", "agent(1)", show=False, priority=True, id="agent-next"),
        Binding("ctrl+o", "command('pick_agent')", show=False, priority=True, id="agent-pick"),
        Binding("ctrl+g", "send_other", show=False, priority=True, id="send-other"),
        Binding("ctrl+up", "focus_transcript", show=False, priority=True, id="focus-transcript"),
        Binding("f1", "command('help')", show=False, priority=True, id="help"),
        Binding("f2", "command('panel')", show=False, priority=True, id="panel"),
        Binding("f3", "command('side')", show=False, priority=True, id="side"),
        Binding("f4", "command('git')", show=False, priority=True, id="git"),
        Binding("alt+a", "decide('allow')", show=False, priority=True, id="allow"),
        Binding("alt+d", "decide('deny')", show=False, priority=True, id="deny"),
        Binding("alt+n", "command('note')", show=False, priority=True, id="note"),
        Binding("alt+w", "command('detail')", show=False, priority=True, id="detail"),
        Binding("alt+t", "command('thinking')", show=False, priority=True, id="thinking"),
        Binding("alt+c", "command('copy')", show=False, priority=True, id="copy"),
        Binding("ctrl+f", "command('search')", show=False, priority=True, id="search"),
        Binding("alt+h", "command('hold')", show=False, priority=True, id="hold"),
        Binding("alt+e", "command('expand')", show=False, priority=True, id="expand"),
        *_digit_bindings(),
    ]

    def __init__(
        self,
        connector: Connector,
        options: TuiOptions | None = None,
        clock: Callable[[], float] = time.monotonic,
        live: bool = True,
        admin: AdminAccess | None = None,
    ) -> None:
        """Create the client; `run` or `run_test` starts it.

        Args:
            connector: Opens the connection to the session (`protocol_connector`, or
                `fake_connector` in tests).
            options: How the client starts; the defaults if None.
            clock: The client clock in seconds; tests pass one they control.
            live: False draws every change at once and starts no timer, so that tests and
                screenshots are deterministic.
            admin: Stores what the client changes in the database with the `admin`
                credential (checker instructions, `honesty.mode`); the local credential
                store if None.
        """
        super().__init__()
        self.admin: AdminAccess = admin if admin is not None else StoreAdmin()
        self.switch_to: str | None = None
        """The id of the session `/new` or `/fork` started: the client ended to attach to it."""
        self._first_session_id: str | None = None
        """The session row id the client attached to first (`_run_link` compares it)."""
        self.environ: Mapping[str, str] = os.environ
        """The environment `f4` reads `CALU_GIT_TOOL` from."""
        self.which: gittool.Which = shutil.which
        """Finds a program on the search path; tests replace it."""
        self.run_program: Callable[[Sequence[str], str], int] = self._run_program
        """Hands the terminal to a program in a directory and returns its exit code; tests
        replace it."""
        self.describe_commit: Callable[[str, str], str] = describe_commit
        """Names a commit of a repository for the question of `/trust`; tests replace it."""
        self._honesty_page: TextScreen | None = None
        self.options = options or TuiOptions()
        self.clock = clock
        self.live = live
        self.model = SessionModel()
        self.link = Link(
            connector,
            self.model,
            self._changed,
            clock,
            self.options.after_seq,
            history=self.options.history,
            gone=self.options.gone,
        )
        self.actions = Actions(self.link, self.model)
        self.palette: Palette = palette_for({})
        self.mode = "chat"
        """What Enter does with the composer's text: chat, note, answer, side or search."""
        self.ask: Ask | None = None
        """A yes-or-no question that waits for `y` or `n`; None otherwise."""
        self.held: list[str] = []
        """Drafts kept in this client, sent one per idle moment of the session; they are not
        part of the session's queue and are lost when the client ends."""
        self.next_model: str | None = None
        """The model the next start asks for (`/model` while the session is stopped)."""
        self._was_working = False
        self.terminal_focused = True
        """False while the terminal reports that its window has lost the focus."""
        self.target = MAIN
        """The agent a chat message goes to: `MAIN` or a running background subagent."""
        self.delivery = "queued"
        """How a message to the main agent is delivered: queued (next turn) or inject."""
        self.selected: str | None = None
        """The escalation the card shows; None shows the oldest open one."""
        self.armed = ""
        """A value of `ARM_KEYS` (or "send") after the first press of a key that needs a
        second one; "" otherwise."""
        self.armed_for: str | None = None
        """The escalation the first press was made for; the second one acts on no other."""
        self._confirmed: tuple[str, str] | None = None
        """`(decision, escalation id)` between the second press of `a` or `d` and the moment
        it is carried out (`HOLD_S`)."""
        self._repeating: tuple[str, float] | None = None
        """`(letter, until)` while a held key is being ignored."""
        self.defer: Callable[[float, Callable[[], None]], Any] = self._defer
        """Calls a function after a delay; tests replace it to stand between a confirming
        press and its effect."""
        self._card_id: str | None = None
        self._card_at = 0.0
        """Which item the card shows and since when (`CARD_SETTLE_S`)."""
        self._card_key: str | None = None
        """The escalation whose question card got the last key (a pick or Enter)."""
        self.slash_index = 0
        """Which entry of the slash command list is selected."""
        self.slash_closed = ""
        """The input text for which Escape closed the slash command list."""
        self._confirm_main: tuple[str, str] | None = None
        """`(tab, text)` after Enter on the tab of an agent that takes no messages: the
        same Enter again sends the text to the main agent."""
        self._toasts: dict[str, tuple[float, int]] = {}
        """Notice text -> when it was last shown and how often it came since."""
        self._own_switch = False
        """True until the next drawing of the card if the user chose the item it shows."""
        self.note_for: str | None = None
        """The escalation the note in the composer belongs to (note mode)."""
        self.answer_for: str | None = None
        """The question set the own answer in the composer belongs to (answer mode)."""
        self.message = ""
        self.message_error = False
        self.panel_open = False
        self.side_open = False
        self.next_effort: str | None = None
        """The effort the next `/start` asks for (`/effort`)."""
        self._pending = Change()
        self._draw_pending_scheduled = False
        self._escape_at: float | None = None
        self._tick = 0
        self._usage_asked = False

    # ------------------------------------------------------------------ layout and start

    def compose(self) -> ComposeResult:
        """Build the screen.

        Yields:
            Status bar, agent tabs, the body (transcript, the messages that wait in the
            queue and the decision card, beside the side panel), the list of slash commands
            (shown while one is typed), Claude's status text (shown while `/statusbar` is
            on), the composer with its header, and the line of keys.
        """
        yield StatusLine("", id="status")
        yield AgentTabs(id="tabs")
        with Horizontal(id="body"):
            with Vertical(id="main"):
                yield Lines(id="agent-head")
                yield Transcript(self.model, self.palette, id="transcript")
                yield NewBelow("", id="new-below")
                yield Lines(id="pending")
                yield Lines(id="card")
                yield Buttons(id="card-actions")
            with VerticalScroll(id="side"):
                yield PanelList(id="panel-lines")
                yield Lines(id="side-lines")
        yield Lines(id="slash")
        yield Lines(id="claude-status")
        yield Lines(id="composer-head")
        with Horizontal(id="composer-row"):
            yield Static(">", id="prompt")
            yield Composer(id="composer")
        yield KeyLine("", id="footer")

    def on_mount(self) -> None:
        """Register the themes, set up the window, start the connection and the clock.

        Side effects:
            - Reads the history of sent texts from `options.history_path`, if one is set.
            - Applies the `[keys]` table of `tui.toml`; a key id that no binding has is added
              to the settings problems.
            - Draws the empty screen and flashes the settings problems, if there are any.
        """
        self.register_theme(CALU_DARK)
        self.register_theme(CALU_LIGHT)
        self.transcript.thinking_open = self.options.show_thinking
        self.composer.intercept = self._composer_key
        self._honesty_changed = anyio.Event()
        self.transcript.resize_delay = RESIZE_S if self.live else 0.0
        self.composer.cursor_blink = self.live
        if self.options.history_path is not None:
            self.composer.sent = settings.load_history(self.options.history_path)
        if self.options.keys:
            known = {binding.id for binding in self.BINDINGS if isinstance(binding, Binding)}
            unknown = sorted(set(self.options.keys) - known)
            if unknown:
                self.options.problems.append(
                    f"tui.toml: no binding is called {', '.join(unknown)} (f1 lists the ids)"
                )
            self.set_keymap({k: v for k, v in self.options.keys.items() if k in known})
        self._apply_theme(self.options.theme)
        self._breakpoints()
        self.run_worker(self._run_link(), name="link", group="link", exit_on_error=False)
        if self.live:
            self.set_interval(1.0, self._second)
        self.render_all()
        if self.options.problems:
            self.flash(" · ".join(self.options.problems), error=True)

    async def _run_link(self) -> None:
        """Keep the connection until the link ends; leave the app if it never opened.

        The link ends when the user detaches, when the session closes the connection for
        another reason, when the connection breaks for good, or when this client falls behind
        more often in a row than `MAX_RECONNECTS` allows, without an event in between.

        A connection the session closed because this client's minted token belonged to the
        session row that ended (`ENDED_WITH_SESSION`: the session was stopped and started
        again, and runs a new row) is followed: when the client learned the new row's id
        and can find sessions itself, it ends with that id in `switch_to`, and `calu attach`
        attaches to it with a token of its own, as after `/switch`. Otherwise the client
        stays detached and says why.
        """
        await self.link.run()
        if self.link.error is not None:
            self.exit()
            return
        now = self.model.calu_session_id
        if (
            ENDED_WITH_SESSION in self.link.closed_reason
            and now is not None
            and now != self._first_session_id
            and self.admin.sessions_problem() is None
        ):
            self.switch_to = now
            self.exit()

    async def _read_name(self) -> None:
        """Show the name the attached session has in the database, where that asks nothing.

        Called once, when the session has said which one it is (`_changed`). Without a
        calu login, with one that needs the user password, or when the database cannot be
        read, the status line shows no name; `/running` and `/rename` read it later.
        """
        if self.admin.sessions_problem() is not None or self.admin.needs_password():
            return
        try:
            self._take_name(await self.admin.sessions(None))
        except AdminFailed:
            return

    @property
    def transcript(self) -> Transcript:
        """The transcript widget.

        Returns:
            The widget with the id `transcript`.
        """
        return self.query_one("#transcript", Transcript)

    @property
    def composer(self) -> Composer:
        """The composer widget.

        Returns:
            The widget with the id `composer`.
        """
        return self.query_one("#composer", Composer)

    @property
    def capabilities(self) -> Capabilities:
        """What the attached session offers.

        Returns:
            The capabilities derived from the newest snapshot.
        """
        return self.link.capabilities

    def view(self, width: int | None = None) -> render.View:
        """Build the rendering parameters for a widget.

        Args:
            width: The width to render for; the screen width if None.

        Returns:
            The view with the palette, the clock and the selected tab.
        """
        return render.View(
            palette=self.palette,
            width=width if width is not None else self.size.width,
            now=self.clock(),
            tab=self.model.selected_tab,
            dark=self.current_theme.dark,
        )

    def _apply_theme(self, name: str) -> None:
        """Switch the theme and take the colours of the texts from it.

        Args:
            name: A registered theme name; an unknown one keeps the current theme.
        """
        if name in self.available_themes:
            self.theme = name
        self.palette = palette_for(self.get_css_variables())
        self.transcript.palette = self.palette
        self.transcript.dark = self.current_theme.dark
        self.query_one("#panel-lines", PanelList).highlight = f"on {self.palette.user_bg}"
        self.transcript.rebuild(fresh=True)
        self.render_all()

    def _breakpoints(self, size: Size | None = None) -> None:
        """Set the classes the layout depends on: narrow, short, panel and side open.

        Args:
            size: The size of the terminal; `self.size` if None. A resize passes the size of
                its event, because `self.size` still holds the previous one while the
                handler runs.
        """
        size = size or self.size
        self.set_class(size.width < WIDE, "-narrow")
        self.set_class(size.height < TALL, "-short")
        self.set_class(self.panel_open, "-panel")
        self.set_class(self.side_open, "-side")
        side = self.query_one("#side")
        if size.width >= WIDE:
            side.styles.width = self.options.panel_width + (10 if self.side_open else 0)
        else:
            side.styles.width = None
        self.composer.max_lines = 3 if size.height < TALL else 8
        self.composer.fit()

    def on_resize(self, event: events.Resize) -> None:
        """Adapt the layout to the new size.

        The classes follow at once, from the size the event carries. Everything whose text
        depends on the width (card, tabs, header, footer) is drawn again once Textual has
        laid the screen out for the new size: after the next refresh, and again when the
        transcript reports its new size (`on_transcript_resized`).

        Args:
            event: The resize, with the new size of the terminal.
        """
        self._breakpoints(event.size)
        self.call_after_refresh(self.render_all)

    # ------------------------------------------------------------------ model changes

    def _changed(self, change: Change) -> None:
        """Take a change of the model from the connection and schedule drawing it.

        Called for every event, so it only merges; the drawing happens at most every
        `FLUSH_S` seconds, and a burst of events (a replay) is drawn once.

        Side effect: the first change after the session said which one it is starts
        `_read_name`, if `TuiOptions.read_name` asks for it.

        Side effect of the drawing it schedules: after a turn ends, it asks the session for
        the usage once and rings the bell if the window lacks the focus; when the session has
        just turned idle, it sends the oldest held draft.

        Args:
            change: What the event altered.
        """
        self._pending.merge(change)
        if self._first_session_id is None:
            self._first_session_id = self.model.calu_session_id
        if self.options.read_name and self.model.calu_session_id:
            self.options.read_name = False  # once per client
            self._spawn(self._read_name())
        if self._draw_pending_scheduled:
            return
        self._draw_pending_scheduled = True
        if self.live:
            self.set_timer(FLUSH_S, self._draw_pending)
        else:
            self.call_next(self._draw_pending)

    def _draw_pending(self) -> None:
        """Draw everything that changed since the last flush.

        Also drops what was begun for an escalation that has closed meanwhile: the first
        press of a decision key and a yes-or-no question about it.

        Side effects: after a turn ends, asks the session for the usage once (a request) and
        rings the bell if the window lacks the focus; sends the oldest held draft when the
        session has just turned idle (`_send_held`); redraws the honesty page if one is open.
        """
        self._draw_pending_scheduled = False
        change, self._pending = self._pending, Change()
        if not self.is_running or not change:
            return
        if self.armed and self.armed_for not in self.model.decisions:
            self.disarm()
        if self.ask is not None and self.ask.escalation_id is not None:
            if self.ask.escalation_id not in self.model.decisions:
                self.ask = None
                self.flash("that step is no longer open: nothing was decided")
        if change.honesty:
            announced, self._honesty_changed = self._honesty_changed, anyio.Event()
            announced.set()
        if change.honesty and self._honesty_page is not None and self._honesty_page.is_attached:
            self._honesty_page.set_body(render.honesty_page(self.model, self.view()))
        transcript = self.transcript
        transcript.now = self.clock()
        if change.rebuilt or change.trimmed:
            transcript.rebuild(fresh=change.rebuilt)
        else:
            transcript.apply(change.blocks_added, change.blocks_updated)
        if any(isinstance(self.model.block(index), TurnEndBlock) for index in change.blocks_added):
            self._usage_asked = False
            if not self.terminal_focused and not change.rebuilt and self.options.bell:
                self.bell()  # a turn ended while the user looks at another window
        if (
            not self._usage_asked
            and self.link.connection is not None
            and self.capabilities.has("usage")
        ):
            self._usage_asked = True
            self._spawn(self._refresh_usage())
        self._check_target()
        self._send_held()
        self.render_all()
        if self.options.toasts:
            self._toast(change.notices)
        if change.bell and self.options.bell:
            self.bell()
        screen = self.screen
        if isinstance(screen, DetailScreen) and change.decisions:
            screen.redraw()

    def _toast(self, notices: Sequence[Notice]) -> None:
        """Show notices as toasts, each text once: repeats are counted, not stacked.

        Equal notices of one flush become one toast with their number. A warning or an error
        whose text was shown less than `TOAST_S` seconds ago is only counted; the next time
        it is shown, the toast carries the count (`(45 times)`). The log page keeps every line.

        Args:
            notices: The notices of one flush, in order.
        """
        now = self.clock()
        counted: dict[str, tuple[int, str]] = {}
        for notice in notices:
            counted[notice.text] = (counted.get(notice.text, (0, ""))[0] + 1, notice.severity)
        for text, (count, severity) in counted.items():
            shown_at, waiting = self._toasts.get(text, (float("-inf"), 0))
            if severity != "information" and now - shown_at < TOAST_S:
                self._toasts[text] = (shown_at, waiting + count)
                continue
            total = waiting + count
            self._toasts[text] = (now, 0)
            shown = text + (f"  ({total} times)" if total > 1 else "")
            self.notify(shown, severity=severity)  # type: ignore[arg-type]
        for text in [key for key, (at, _) in self._toasts.items() if now - at > 6 * TOAST_S]:
            del self._toasts[text]

    async def _refresh_usage(self) -> None:
        """Ask the session for cost, context fill and usage limits and draw them."""
        await self.actions.refresh_usage()
        self.render_all()

    def _second(self) -> None:
        """Advance what shows a time: the waiting steps, the status bar, the card."""
        self._tick += 1
        if not self.model.decisions and not self.model.working():
            return
        transcript = self.transcript
        transcript.now = self.clock()
        waiting = {
            block.id
            for decision in self.model.decisions.values()
            if (block := self.model.step(decision.tool_use_id)) is not None
        }
        if waiting:
            transcript.refresh_blocks(waiting)
        self._render_status()
        self._render_card()
        self._render_panel()
        if isinstance(self.screen, DetailScreen):
            self.screen.redraw()

    def _spawn(self, work: Coroutine[Any, Any, Any]) -> None:
        """Run a request beside the UI, so that no key waits for the session.

        Args:
            work: The coroutine to run.
        """
        self.run_worker(work, group="requests", exit_on_error=False)

    # ------------------------------------------------------------------ drawing

    def render_all(self) -> None:
        """Draw every part of the screen except the transcript from the model."""
        if not self.is_running:
            return
        self._render_status()
        self._render_tabs()
        self._render_agent_head()
        self._render_card()
        self._render_pending()
        self._render_panel()
        self._render_side()
        self._render_slash()
        self._render_claude_status()
        self._render_head()
        self._render_footer()
        self._render_below()
        self.call_after_refresh(self._fit_overlay)

    def _render_claude_status(self) -> None:
        """Draw the newest text of the status bar with its time, while it is on and has one.

        The bar is at most `StatusbarInfo.lines` lines high (the setting `statusbar.lines`);
        a longer text is cut there. Control characters of the text are made visible
        (`calu.controls.visible`).
        """
        widget = self.query_one("#claude-status", Lines)
        info = self.model.statusbar
        shown = info.enabled and bool(info.text)
        widget.set_class(shown, "-shown")
        widget.styles.max_height = info.lines
        if not shown:
            widget.show([])
            return
        when = f"{info.at.astimezone():%H:%M:%S} " if info.at is not None else ""
        lines = visible(info.text).splitlines() or [""]
        first = Text(f"status {when}", style="dim") + Text(lines[0])
        widget.show([first, *(Text(line) for line in lines[1:])])

    def _render_status(self) -> None:
        """Draw the status bar."""
        spinner = SPINNER[self._tick % len(SPINNER)] if self.live else "●"
        self.query_one("#status", Line).show(render.status_line(self.model, self.view(), spinner))

    def _render_tabs(self) -> None:
        """Draw the agent tabs; on a narrow screen with what the hidden side panel counts.

        The key that switches agents stays on the row whenever there is more than one tab,
        ahead of the counts.
        """
        hints: list[tuple[int, str]] = []
        several = len(self.model.tabs()) > 1
        if self.size.width >= WIDE:
            if several:
                hints.append((9, "alt+←/→ switches"))
        else:
            if several:
                hints.append((9, "alt+←/→"))
            if self.model.queue:
                hints.append((5, f"{len(self.model.queue)} queued"))
            if self.model.marks:
                marks = len(self.model.marks)
                hints.append((4, f"{marks} mark{'s' if marks != 1 else ''}"))
            hints.append((7, "f2 panel"))
        line, spans = render.tabs_line(self.model, self.view(), hints)
        self.query_one("#tabs", AgentTabs).show(line, spans)

    def _render_agent_head(self) -> None:
        """Draw who a subagent is and what it was asked, above its transcript."""
        head = self.query_one("#agent-head", Lines)
        agent = self.model.agents.get(self.model.selected_tab)
        shown = agent is not None and agent.key != MAIN
        head.set_class(shown, "-shown")
        if shown and agent is not None:
            width = max(30, self.query_one("#main").size.width - 2)
            head.show(render.agent_head(agent, self.model, self.view(width)))

    def current_decision(self) -> Decision | None:
        """Return the open item the card shows.

        Side effect: clears `selected` when the selected item is no longer open.

        Returns:
            The selected one if it is still open, else the oldest open one, else None.
        """
        if self.selected in self.model.decisions:
            return self.model.decisions[self.selected]
        self.selected = None
        return next(iter(self.model.decisions.values()), None)

    def _card_view(self) -> render.View:
        """Build the rendering parameters of the decision card.

        Returns:
            The view with the width of the card's inside.
        """
        return self.view(max(30, self.query_one("#main").size.width - 6))

    def _card_room(self, decision: Decision) -> int:
        """Say how many lines the card may take for an item.

        Args:
            decision: The open item.

        Returns:
            For a question up to half the screen (10 lines on a short one); for a step a
            third of the screen, at least 9 lines (8 on a short screen).
        """
        short = self.size.height < TALL
        if decision.is_question:
            return 10 if short else self.size.height // 2 - 2
        return 8 if short else max(9, self.size.height // 3)

    def card_hidden(self, decision: Decision) -> int:
        """Tell how many lines of a step's command or change the card does not show.

        Args:
            decision: The open item.

        Returns:
            The number of hidden lines; 0 if the card shows the step whole.
        """
        return render.card_hidden(
            decision, self.model, self._card_view(), self._card_room(decision)
        )

    def _settling(self, decision: Decision) -> bool:
        """Tell whether the card began to show an item too recently to decide it.

        Args:
            decision: The item a key is about to decide.

        Returns:
            True if the card as last drawn shows another item, or has shown this one for
            less than `CARD_SETTLE_S`. A message then says so.
        """
        fresh = self.clock() - self._card_at < CARD_SETTLE_S
        if decision.escalation_id != self._card_id or fresh:
            self.flash("the card shows this step since a moment ago: read it, then press again")
            return True
        return False

    def _render_card(self) -> None:
        """Draw the decision card, or hide it when nothing waits.

        Side effects: notes when the card begins to show another item (`_card_at`). A
        change the user made (`]`, a tab, the panel) does not start the settling time.
        Clears `selected` when the item it names is no longer open (`current_decision`).
        """
        card = self.query_one("#card", Lines)
        decision = self.current_decision()
        card.set_class(decision is not None, "-shown")
        card.set_class(decision is not None and decision.is_question, "-question")
        # A stopped session is started again through its connection: without one the card
        # would offer what cannot happen (under `calu serve` a stopped session has ended).
        stopped = (
            decision is None
            and self.model.state in {"stopped", "failed"}
            and self.model.connection.status != "detached"
        )
        card.set_class(decision is not None or stopped, "-shown")
        shown = decision.escalation_id if decision is not None else None
        if shown != self._card_id:
            own = self._own_switch
            self._card_id, self._card_key = shown, None
            self._card_at = self.clock() - (CARD_SETTLE_S if own else 0.0)
        self._own_switch = False
        if decision is None:
            self._render_card_buttons(None, "")
            if self.armed:
                self.disarm()
            width = max(30, self.query_one("#main").size.width - 6)
            card.show(
                render.start_card_lines(
                    self.model, self.view(width), self.next_model, self.next_effort
                )
                if stopped
                else []
            )
            return
        waiting = list(self.model.decisions)
        position = (waiting.index(decision.escalation_id) + 1, len(waiting))
        armed = self.armed if self.armed_for == decision.escalation_id else ""
        self._render_card_buttons(decision, armed)
        card.show(
            render.card_lines(
                decision,
                self.model,
                self._card_view(),
                position,
                self._card_room(decision),
                armed,
            )
        )

    def _fit_overlay(self) -> None:
        """Keep the side panel above the decision card where it lies over the transcript.

        On a narrow terminal the side panel and the side questions open over the body. The
        card at the bottom of the body must stay readable, so the overlay ends above it.
        """
        side = self.query_one("#side")
        over = self.size.width < WIDE and (self.panel_open or self.side_open)
        if not over:
            side.styles.height = None
            return
        body = self.query_one("#body").size.height
        card = self.query_one("#card", Lines)
        taken = card.outer_size.height if card.has_class("-shown") else 0
        side.styles.height = max(4, body - taken - self.query_one("#pending").outer_size.height)

    def _render_pending(self) -> None:
        """Draw the messages of the shown agent that wait in the session's queue."""
        pending = self.query_one("#pending", Lines)
        width = max(30, self.query_one("#main").size.width)
        lines = render.pending_lines(self.model, self.view(width))
        pending.set_class(bool(lines), "-shown")
        pending.show(lines)

    def _render_panel(self) -> None:
        """Draw the supervision panel.

        Side effect: clears `selected` when the item it names is no longer open
        (`current_decision`).
        """
        selected = self.current_decision()
        panel = self.query_one("#panel-lines", PanelList)
        lines, targets = render.panel_lines(
            self.model,
            self.view(self._side_width()),
            self.capabilities,
            selected.escalation_id if selected else None,
            self.held,
            panel.has_focus,
        )
        panel.show(lines, targets)

    def _side_width(self) -> int:
        """Return the width of the inside of the side column.

        Returns:
            The columns the texts of the panel may use.
        """
        if self.size.width < WIDE:
            return min(44, self.size.width * 9 // 10) - 4
        return self.options.panel_width + (10 if self.side_open else 0) - 4

    def _render_side(self) -> None:
        """Draw the side questions and scroll to the newest one."""
        if not self.side_open:
            return
        self.query_one("#side-lines", Lines).show(
            render.side_lines(self.model, self.view(self._side_width()))
        )
        self.query_one("#side", VerticalScroll).scroll_end(animate=False)

    def _send_modes(self) -> list[tuple[str, str]]:
        """List the send modes Tab cycles through.

        Returns:
            `(target, delivery)`: the main agent's next turn; into its running turn while the
            session works; then every running background subagent.
        """
        modes = [(MAIN, "queued")]
        if self.model.working():
            modes.append((MAIN, "inject"))
        modes += [
            (agent.key, "inject")
            for agent in self.model.agents.values()
            if agent.key != MAIN and agent.takes_messages
        ]
        return modes

    def _check_target(self) -> None:
        """Fall back to the main agent when the targeted subagent takes no messages any more."""
        agent = self.model.agents.get(self.target)
        if self.target != MAIN and (agent is None or not agent.takes_messages):
            name = self.model.label(self.target)
            self.target = MAIN
            self.flash(f"{name} takes no more messages: sending to main")

    def mode_hints(self) -> list[tuple[int, str]]:
        """Say where the composer's text goes, as hints.

        When they do not all fit, the important ones stay.

        Side effect: clears `selected` when the item it names is no longer open
        (`current_decision`).

        Returns:
            `(priority, text)` in display order (`render.fit_hints`); the first says what
            Enter does with the text.
        """
        decision = self.current_decision()
        if self.mode == "search":
            transcript = self.transcript
            if not transcript.needle:
                return [(9, "search the transcript"), (5, "type the text"), (7, "esc ends")]
            if not transcript.matches:
                return [(9, "search: no line contains this"), (7, "esc ends")]
            return [
                (9, f"search: match {transcript.match + 1} of {len(transcript.matches)}"),
                (6, "enter or ↑ older"),
                (5, "↓ newer"),
                (7, "esc ends"),
            ]
        if self.model.connection.status == "reconnecting":
            hints = [(9, "not attached: sending is off, the text is kept")]
            if not self.model.connection.limit:
                hints.append((8, "connecting again by itself for a few minutes; ^d leaves"))
            return hints
        if self.model.connection.status == "detached":
            if self.admin.sessions_problem() is not None:
                # No database here (a client given a session's address): /new and /running
                # could only say so.
                return [
                    (9, "not attached: nothing can be sent, the text is kept"),
                    (8, "^d leaves; attach again once the session can be reached"),
                ]
            return [
                (9, "not attached: nothing can be sent, the text is kept"),
                (8, "/new starts a session here"),
                (7, "/running lists the sessions that run"),
            ]
        if self.mode == "note":
            return [
                (9, "note for Claude with the decision"),
                (8, "alt+a allow"),
                (8, "alt+d deny"),
                (6, "enter keeps it"),
                (7, "esc cancels"),
            ]
        if self.mode == "answer" and decision is not None and decision.is_question:
            header = decision.questions[decision.current].header
            return [(9, f"your own answer to: {header}"), (7, "enter keeps it"), (6, "esc cancels")]
        if self.mode == "side":
            return [(9, "side question"), (5, "not part of the conversation"), (7, "esc closes")]
        if self.target != MAIN:
            return [(9, f"to {self.model.label(self.target)}"), (5, "relayed by the main agent")]
        hints: list[tuple[int, str]] = []
        shown = self.model.agents.get(self.model.selected_tab)
        if shown is not None and shown.key != MAIN and not shown.takes_messages:
            hints.append((8, f"{shown.label} takes no messages"))
        if self.model.state in {"stopped", "failed"} and self.composer.text.strip():
            hints.append((9, "to main · enter starts the session and sends this"))
        elif not self.model.working():
            hints.append((9, "to main"))
        elif self.delivery == "inject":
            hints += [
                (9, "to main · into the running turn"),
                (4, "read after the running tool calls"),
            ]
        else:
            hints.append((9, "to main · next turn"))
        return hints

    def mode_text(self) -> str:
        """Say in words where the composer's text goes.

        Returns:
            The whole text of the composer's header for the current mode, or the open
            yes-or-no question with its keys.
        """
        if self.ask is not None:
            return f"{self.ask.prompt} · {self.ask.keys}"
        return " · ".join(text for _, text in self.mode_hints())

    def _slash_entries(self) -> list[Command]:
        """List the commands the slash command list offers for what is typed.

        Returns:
            The commands whose slash word starts with the composer's text, the one that
            equals it first; empty unless the text is one word that starts with `/`, in chat
            mode, and Escape has not closed the list for this text.
        """
        text = self.composer.text
        if not text.startswith("/") or " " in text or "\n" in text or text == self.slash_closed:
            return []
        if self.ask is not None or self.mode != "chat":
            return []
        found = [
            entry
            for entry in (*COMMANDS, *CLAUDE_COMMANDS)
            if entry.name and entry.name.startswith(text)
        ]
        return sorted(found, key=lambda entry: entry.name != text)

    def _render_slash(self) -> None:
        """Draw the list of slash commands above the composer while one is being typed."""
        box = self.query_one("#slash", Lines)
        entries = self._slash_entries()
        text = self.composer.text
        unknown = (
            not entries
            and text.startswith("/")
            and " " not in text
            and "\n" not in text
            and self.mode == "chat"
            and by_slash(text) is None
            and text != self.slash_closed
            and self.ask is None
        )
        box.set_class(bool(entries) or unknown, "-shown")
        if unknown:
            words = (
                " not calu's · enter sends it to Claude Code · /help lists calu's commands"
                if is_claude_command(text)
                else " no such command · /help lists them"
            )
            box.show([Text(words, self.palette.muted)])
            return
        if not entries:
            box.show([])
            return
        self.slash_index = max(0, min(self.slash_index, len(entries) - 1))
        rows = 6 if self.size.height < TALL else 8
        # The window of `render.slash_lines`: line i shows entry first + i. A click on a
        # line completes that command, as Tab does for the selected one.
        chosen = self.slash_index
        first = max(0, min(chosen - rows + 1, len(entries) - rows)) if chosen >= rows else 0
        box.show(
            render.slash_lines(
                [(entry.slash, entry.title) for entry in entries],
                self.slash_index,
                self.view(self.size.width - 2),
                rows,
            ),
            {line: ("slash", str(first + line)) for line in range(min(rows, len(entries) - first))},
        )

    def _render_head(self) -> None:
        """Draw the composer's header: a question, a message, or the send mode.

        The send mode is one line of hints, of which as many as fit are shown. A question
        or a message is never cut: it wraps, to three lines at most.
        """
        palette = self.palette
        width = max(10, self.size.width - 2)
        head = self.query_one("#composer-head", Lines)
        line = Text()
        if self.ask is not None:
            line.append(self.ask.prompt, f"bold {palette.orange}")
            line.append(f" · {self.ask.keys}", palette.orange)
        elif self.message:
            line.append(
                self.message, f"bold {palette.red}" if self.message_error else palette.orange
            )
        elif (paths := self._path_completions()) is not None:
            if paths[1]:
                line.append("  ".join(paths[1][:6]), palette.accent)
                more = len(paths[1]) - 6
                line.append(f"  +{more} more" if more > 0 else "", palette.faint)
                line.append("  · tab completes", palette.faint)
            elif not completion.complete_path(self.model.workspace, ""):
                line.append(
                    "@ completes project paths only where the project directory is on this machine",
                    palette.faint,
                )
            else:
                line.append("no project path starts like this", palette.faint)
        else:
            hints = self.mode_hints()
            if self.mode == "chat" and len(self._send_modes()) > 1:
                hints.append((6, "tab changes"))
            special = self.mode != "chat" or self.target != MAIN
            shown = render.fit_hints(hints, width)
            line.append(shown, f"bold {palette.accent}" if special else palette.muted)
        lines = render.wrap(line, width)[:3]
        head.show(lines)
        head.text = line.plain

    def _render_footer(self) -> None:
        """Draw the line of keys: what works now, most useful first, cut to the width.

        Side effect: clears `selected` when the item it names is no longer open
        (`current_decision`).
        """
        palette = self.palette
        decision = self.current_decision()
        typed = bool(self.composer.text)
        parts: list[tuple[int, str, str]] = []
        if self._escape_at is not None:
            parts.append((9, "esc", "again to interrupt"))
        if self.ask is not None:
            parts += [(9, "y", "yes"), (9, "n", "no"), (9, "esc", "cancel")]
        elif self._slash_entries():
            parts += [
                (9, "↑↓", "select"),
                (9, "tab", "complete"),
                (9, "enter", "complete, then run"),
                (9, "esc", "close the list"),
            ]
        elif self.mode == "search":
            parts += [(9, "enter ↑", "older"), (9, "↓", "newer"), (9, "esc", "end search")]
        elif self.focused is self.transcript:
            parts += [
                (9, "j k", "move"),
                (9, "enter", "expand"),
                (8, "e", "next waiting"),
                (8, "D", "diff"),
                (7, "/", "search"),
                (6, "i", "agent task"),
                (7, "t", "thinking"),
                (7, "c", "copy"),
                (9, "esc", "back to input"),
            ]
        elif isinstance(self.focused, PanelList):
            kind = self.focused.cursor[0] if self.focused.cursor else ""
            parts.append((9, "j k", "move"))
            parts += {
                "decision": [(9, "enter", "show on the card")],
                "agent": [(9, "enter", "show its tab"), (8, "i", "its task")],
                "queue": [
                    (9, "enter", "whole text"),
                    (8, "c", "copy"),
                    (8, "r", "reuse in the input"),
                ],
                "held": [(9, "enter", "edit"), (9, "s", "send now"), (9, "d", "delete")],
                "mark": [(9, "enter", "detail"), (9, "x", "clear mark")],
            }.get(kind, [])
            parts.append((9, "esc", "back to input"))
        elif decision is None and self.model.state in {"stopped", "failed"}:
            what = "start the session and send this" if typed else "start the session"
            parts += [(9, "enter", what)]
        elif self.armed:
            what = {
                "allow": "allow",
                "deny": "deny",
                "note": "write a note",
                "detail": "show the detail",
                "own": "write an own answer",
                "send": "send the answer",
            }.get(self.armed, self.armed)
            letter = ARM_LETTER.get(self.armed, "enter")
            soft = self.armed in {"note", "detail", "own"}
            parts.append((9, f"{letter} or enter" if soft else letter, f"again: {what}"))
            parts.append((9, "any other key", "types"))
        elif decision is not None and decision.is_question and not typed:
            # As on the card: Enter sends only once every question of the set has an answer.
            several = len(decision.questions) > 1 and not decision.complete()
            enter = "next open question" if several else "send"
            parts += [(9, "1-9", "choose"), (9, "o,o", "own answer"), (9, "enter", enter)]
        elif decision is not None and typed:
            parts += [(9, "alt+a", "allow"), (9, "alt+d", "deny"), (9, "alt+w", "detail")]
        elif decision is not None and self.card_hidden(decision):
            parts += [(9, "a", "whole step"), (9, "d,d", "deny"), (8, "n,n", "note")]
        elif decision is not None:
            parts += [
                (9, "a,a", "allow"),
                (9, "d,d", "deny"),
                (9, "w,w", "detail"),
                (8, "n,n", "note"),
            ]
        stopped = self.model.state in {"stopped", "failed"}
        detached = self.model.connection.status == "detached"
        away = self.model.connection.status == "reconnecting"
        if detached or away:
            # Nothing can be sent: the keys that would send (allow, deny, interrupt) are not
            # offered; when detached, the two commands that lead to a session are (they read
            # the database, not the session).
            parts = [part for part in parts if part[1] in {"↑↓", "tab", "esc", "j k", "y", "n"}]
            if detached and self.admin.sessions_problem() is None:
                parts += [(9, "/new", "session here"), (9, "/running", "other sessions")]
        elif self.model.working():
            parts += [(7, "esc esc", "interrupt"), (3, "tab", "send mode")]
        elif (
            not stopped
            and not away
            and self.mode != "search"
            and self.ask is None
            and self.focused is not self.transcript
            and not isinstance(self.focused, PanelList)
        ):
            # In the transcript and in the side panel Enter acts on the entry under the
            # cursor (named above); it sends only from the input.
            parts += [(7, "enter", "send"), (1, "^j", "newline")]
        if len(self.model.tabs()) > 1:
            parts.append((7, "alt+←/→", "agent"))
        parts.append((4, "pgup/pgdn", "scroll"))
        if not (detached or away):
            parts.append((4, "f3", "side question"))
        parts.append((3, "f4", "git"))
        parts.append((6 if self.size.width < WIDE else 1, "f2", "panel"))
        parts += [(8, "^p", "palette"), (8, "f1", "help")]
        parts.append((9, "^d", "leave") if detached or away else (2, "^d", "detach"))

        def length() -> int:
            """Measure the footer with the current parts.

            Returns:
                Its width in columns.
            """
            return sum(len(key) + len(what) + 4 for _, key, what in parts)

        while len(parts) > 3 and length() > self.size.width:
            lowest = min(priority for priority, _, _ in parts)
            parts.remove(next(part for part in reversed(parts) if part[0] == lowest))
        line = Text(" ")
        for index, (_, key, what) in enumerate(parts):
            if index:
                line.append("   ")
            line.append(key, f"bold {palette.fg}")
            line.append(f" {what}", palette.muted)
        line.truncate(self.size.width, overflow="ellipsis")
        self.query_one("#footer", KeyLine).show(line)

    def _render_below(self) -> None:
        """Show or hide the marker for new content below the visible part of the transcript."""
        transcript = self.transcript
        marker = self.query_one("#new-below", NewBelow)
        shown = not transcript.following
        marker.set_class(shown, "-shown")
        if shown:
            count = transcript.new_below
            what = f"{count} new below" if count else "scrolled up"
            marker.update(f"▼ {what} · End follows")

    def flash(self, message: str, error: bool = False) -> None:
        """Show a message in the composer's header until the user types or sends.

        Args:
            message: The message; "" clears it. A page of text that is open on top shows it
                in its line of keys as well, because it covers the header.
            error: Whether it reports a failure.
        """
        self.message, self.message_error = message, error
        if self.is_running:
            self._render_head()
            if isinstance(self.screen, TextScreen) and message:
                # `KeyLine.say`, not `update`: a message is no line of hints, and a click on
                # a message that starts with a one-letter word must not press that key.
                for keys in self.screen.query("#text-keys").results(KeyLine):
                    keys.say(Text(" " + message, "bold red" if error else "bold"))

    def report(self, outcome: Outcome, done: str = "") -> None:
        """Show the result of a request.

        Args:
            outcome: The outcome.
            done: What to say on success if the outcome carries no message.
        """
        if outcome.ok:
            self.flash(outcome.message or done)
        else:
            self.flash(outcome.message or "the session refused the request", error=True)

    # ------------------------------------------------------------------ widget messages

    def on_transcript_resized(self) -> None:
        """Draw what depends on the width again, now that the layout has the new sizes."""
        self.render_all()

    def on_transcript_moved(self) -> None:
        """Update the marker for new content when the transcript scrolled."""
        self._render_below()

    def on_transcript_opened(self, message: Transcript.Opened) -> None:
        """Show the tab of the subagent whose Agent call the user opened.

        Args:
            message: The message with the block id.
        """
        block = self.model.block(message.block_id)
        if isinstance(block, StepBlock) and block.tool_use_id in self.model.agents:
            self.select_tab(block.tool_use_id)

    def on_picked(self, message: Picked) -> None:
        """React to a click in the transcript, a card, the composer header or the panels.

        The kinds are: a tab (`agent`), the marker for new content (`follow`), a button of a
        card (`card`, `option`, `answers`, `decline`), the usage cell (opens the usage page)
        and an entry of the slash-command list (`slash`).

        Args:
            message: What was clicked.
        """
        if message.kind == "agent":
            self.select_tab(message.key)
        elif message.kind == "follow":
            self.transcript.follow()
        elif message.kind in {"card", "option", "answers", "decline"}:
            self._card_clicked(message.kind, message.key)
            return
        elif message.kind == "cell" and message.key == render.USAGE_CELL:
            self.run_command("usage")
            return
        elif message.kind == "slash":
            entries = self._slash_entries()
            if message.key.isdigit() and int(message.key) < len(entries):
                self.slash_index = int(message.key)
                self._complete_slash(entries)
        self.composer.focus()

    def _card_clicked(self, kind: str, key: str) -> None:
        """Carry out a click on a button of the decision card: what its key does.

            "card"     a letter of the card (a, d, n, w, o): as the key, so the first click
                       on Allow or Deny is remembered and the second carries it out
            "option"   an option of the question shown, by its index (as its digit key)
            "answers"  Enter on a question: send the answers, or go to the next question;
                       a click after a first one that only armed "send" sends
            "decline"  alt+d on a question

        The button's key names the item and the question it was drawn for
        (`card_button_key`). A click that arrives after the card moved on to another item
        or another question does nothing and says so, so that it never decides an item the
        user did not see under the pointer.

        Args:
            kind: What the button stands for.
            key: `<escalation id>:q<question index>:<letter or option index>`.
        """
        decision = self.current_decision()
        if decision is None:
            return
        escalation_id, question, value = parse_card_button_key(key)
        if escalation_id != decision.escalation_id or question != _question_index(decision):
            self.flash("the card changed; nothing was done", error=True)
            self.render_all()
            return
        if kind == "card":
            self.decision_key(value)
        elif kind == "option" and decision.is_question and value.isdigit():
            # As a digit key does: not while the card settles, and it counts as "the key
            # before was a choice", so that one click on "send" sends.
            if not self._settling(decision):
                self.pick_option(decision, int(value))
                self._card_key = decision.escalation_id
        elif kind == "answers" and decision.is_question:
            if self.armed == "send" and self.armed_for == decision.escalation_id:
                # The second click on "send", as the second Enter (`_armed_key`).
                self.disarm()
                self._second_press("send", decision.escalation_id)
            else:
                self._enter_on_question(decision)
        elif kind == "decline":
            self.action_decide("deny")
        self.render_all()

    def _render_card_buttons(self, decision: Decision | None, armed: str) -> None:
        """Draw the buttons under the decision card, or hide them.

        A question gets one button per option, numbered from 1 (keys 1-9 choose the first
        nine; options from 10 on are chosen with the mouse only). Every button's
        key names the item and the question it belongs to (`card_button_key`).

        Args:
            decision: The item the card shows, or None.
            armed: What the first press or click chose for that item ("allow", "deny", ...),
                or "".
        """
        row = self.query_one("#card-actions", Buttons)
        # While the connection is broken nothing can be decided: no buttons are offered.
        if self.model.connection.status in {"reconnecting", "detached"}:
            decision = None
        row.set_class(decision is not None, "-shown")
        if decision is None:
            row.show([], "")
            return
        again = ARM_LETTER.get(armed, "")
        question = _question_index(decision)

        def key(value: str) -> str:
            """Build the key of a button of this card.

            Args:
                value: The letter or the option's index.

            Returns:
                The key with the item and the question.
            """
            return card_button_key(decision.escalation_id, question, value)

        if decision.is_question:
            options = decision.questions[decision.current].options
            buttons = [
                (f"{number} {render.cut(option.label, 18)}", "option", key(str(number - 1)))
                for number, option in enumerate(options, start=1)
            ]
            buttons += [
                ("own answer" + (": click again" if again == "o" else ""), "card", key("o")),
                ("send", "answers", key("")),
                ("decline", "decline", key("")),
            ]
        else:
            buttons = [
                (f"click again to {name}" if again == letter else label, "card", key(letter))
                for letter, name, label in (
                    ("a", "allow", "Allow"),
                    ("d", "deny", "Deny"),
                    ("n", "write a note", "Deny with a note"),
                    ("w", "see all of it", "Show everything"),
                )
            ]
        row.show(
            buttons,
            f"{self.palette.fg} on {self.palette.surface}",
            key(again) if again else "",
        )

    def on_panel_list_moved(self) -> None:
        """Show the keys of the entry the panel's cursor went to."""
        self._render_footer()

    def on_panel_list_act(self, message: PanelList.Act) -> None:
        """Carry out a key pressed on an entry of the side panel.

            decision   enter shows it on the card
            agent      enter or m shows its tab (and aims the composer at it if it takes
                       messages); i shows the task it was given and its result
            queue      enter shows the whole text, c copies it, r copies it into the composer
            held       enter or e moves the draft back into the composer, s sends it now,
                       d deletes it
            mark       enter shows the mark in full, x clears it after a yes

        Args:
            message: The entry and the key.
        """
        kind, key, pressed = message.kind, message.key, message.pressed
        if kind == "decision" and pressed == "enter":
            self.selected = key
            self._own_switch = True
            self.disarm()
            self.composer.focus()
        elif kind == "agent" and pressed in {"enter", "m"}:
            self.select_tab(key)
            self.composer.focus()
        elif kind == "agent" and pressed == "i":
            self.run_command("agent_info", key)
        elif kind == "queue":
            entry = next((queued for queued in self.model.queue if queued.id == key), None)
            if entry is None:
                return
            if pressed == "enter":
                to = self.model.label(None if entry.to == MAIN else entry.to)
                how = "after the running tool calls" if entry.delivery == "inject" else "next turn"
                self._page(
                    f"Queued message to {to} ({how}) · Claude has not read it yet",
                    [Text(row, self.palette.fg) for row in entry.text.splitlines()],
                )
            elif pressed == "c":
                self.copy_to_clipboard(entry.text)
                self.flash("queued message copied")
            elif pressed == "r":
                self.composer.set_text(entry.text)
                self.composer.focus()
                why = self.capabilities.reason("queue_withdraw")
                self.flash(
                    "copied into the input; the queued message stays queued"
                    + (f": {why}" if why else "")
                )
        elif kind == "held" and key.isdigit() and int(key) < len(self.held):
            index = int(key)
            if pressed in {"enter", "e", "r"}:
                self.composer.set_text(self.held.pop(index))
                self.composer.focus()
                self.flash("the draft is back in the input and no longer held")
            elif pressed == "d":
                del self.held[index]
                self.flash("draft deleted")
            elif pressed == "s":
                text = self.held.pop(index)
                self._spawn(self._send(text, MAIN, "queued", held=True))
        elif kind == "mark":
            mark = next((entry for entry in self.model.marks if str(entry.id) == key), None)
            if mark is None:
                return
            spot = f"{mark.path}:{mark.symbol}" if mark.symbol else mark.path
            if pressed == "enter":
                rows = [
                    ("mark", str(mark.id)),
                    ("where", spot),
                    ("branch", mark.git_branch or "not recorded"),
                    ("mode", self.model.honesty_mode),
                ]
                body = [
                    Text.assemble((f"{name:<8}", self.palette.muted), (value, self.palette.fg))
                    for name, value in rows
                ]
                body += [Text(""), *render.wrap(Text(mark.reason, self.palette.fg), 90)]
                body += [
                    Text(""),
                    Text(
                        "The checker closes the mark when name and documentation fit the code "
                        f"again. /clear-mark {mark.id} closes it by hand.",
                        self.palette.muted,
                    ),
                ]
                self._page("Honesty mark", body)
            elif pressed == "x":
                self._ask(
                    f"clear the honesty mark on {render.cut(spot, 40)}?",
                    partial(self.run_command, "clear_mark", key),
                )
        self.render_all()

    def on_app_blur(self) -> None:
        """Record that the terminal window lost the focus. The bell then also marks a turn's end."""
        self.terminal_focused = False

    def on_app_focus(self) -> None:
        """Record that the terminal window has the focus again."""
        self.terminal_focused = True

    def on_descendant_focus(self) -> None:
        """Show the keys of the widget that got the focus, and the panel's hints with it."""
        self._render_footer()
        self._render_panel()

    def on_descendant_blur(self) -> None:
        """Draw the panel without its hints once it has lost the focus."""
        self.call_after_refresh(self._render_panel)

    def on_text_area_changed(self) -> None:
        """Redraw header and footer when the composer's text changes; search as it is typed."""
        if self.mode == "search":
            self.transcript.search(self.composer.text.strip())
        text = self.composer.text
        if text:
            self._card_key = None  # typing ends "the key before was a choice on the card"
        if text != self.slash_closed:
            self.slash_closed = ""
        if self._confirm_main is not None and self._confirm_main[1] != self.composer.value:
            self._confirm_main = None
        self._render_slash()
        self._render_head()
        self._render_footer()

    def on_key(self, event: events.Key) -> None:
        """Send a printable key pressed outside the composer into the composer.

        Typing therefore never goes nowhere. A letter pressed while the transcript has the
        focus moves the focus back and is typed, unless the transcript uses that letter. In the
        transcript `t` toggles thinking, `c` copies the block under the cursor, `w` opens the
        detail of the open decision, `D` shows the diff, `i` shows the agent's task and `/`
        starts a search.

        Args:
            event: The key.
        """
        if len(self.screen_stack) > 1 or self.focused is self.composer:
            return
        in_transcript = {
            "t": "thinking",
            "c": "copy",
            "w": "detail",
            "D": "diff",
            "i": "agent_info",
            "slash": "search",
        }
        if self.focused is self.transcript and event.key in in_transcript and self.ask is None:
            event.stop()
            self.run_command(in_transcript[event.key])
            return
        if event.is_printable and event.character:
            event.stop()
            self.composer.focus()
            if not self._composer_key(event):
                self.composer.insert(event.character)

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        """Let the keys of the main screen through only while the main screen is shown.

        A full-screen view or the command palette then gets Escape, the scroll keys and Tab
        for itself.

        Args:
            action: The action name.
            parameters: Its parameters.

        Returns:
            False for an action of this app while another screen is on top, except `detail`
            on the detail screen itself; True otherwise.
        """
        own = {
            "escape",
            "cycle_mode",
            "scroll",
            "scroll_line",
            "top",
            "follow",
            "agent",
            "send_other",
            "focus_transcript",
            "decide",
            "tab_number",
            "command",
            "detach",
        }
        if action in own and len(self.screen_stack) > 1:
            return (
                action == "command"
                and bool(parameters)
                and parameters[0] == "detail"
                and isinstance(self.screen, DetailScreen)
            )
        return True

    # ------------------------------------------------------------------ composer

    def _composer_key(self, event: events.Key) -> bool:
        """Decide whether a key pressed in the composer is a command rather than text.

        In this order:

            a yes-or-no question is open   y, n and Enter answer it (Enter means no, or
                                           nothing where the question says so); every other
                                           key is ignored
            a or d repeats (held down)     ignored, and a decision it confirmed a moment
                                           ago is taken back
            a first press is pending       the same key (for n, w, o and a finished answer
                                           also Enter) carries it out, for the escalation it
                                           was made for and for no other; any other key
                                           forgets it and types both characters
            the slash command list shows   up and down select, Enter completes
            the composer is empty          end and home scroll, ? opens the help, and while
                                           a decision is open its keys act on the card

        Args:
            event: The key.

        Returns:
            True if the key was handled here and must not be typed.
        """
        key = event.key
        composer = self.composer
        if self.message:
            self.message = ""  # a message stays until the next key
            self._render_head()
        if self.ask is not None:
            ask = self.ask
            if key in {"y", "n"} or (key == "enter" and not ask.enter_cancels):
                self.ask = None
                chosen = ask.yes if key == "y" else ask.no
                if chosen is not None:
                    chosen()
                self.render_all()
            elif key == "enter":
                self.ask = None
                self.flash("nothing was decided")
                self.render_all()
            return True
        if self.mode == "search":
            if key in {"up", "down"}:
                self.transcript.search_step(-1 if key == "up" else 1)
                self._render_head()
                return True
            return False
        if not composer.text and key in {"a", "d"} and self._held_key(key):
            return True
        if self.armed:
            return self._armed_key(event)
        entries = self._slash_entries()
        if entries and key in {"up", "down"}:
            self.slash_index = (self.slash_index + (1 if key == "down" else -1)) % len(entries)
            self._render_slash()
            return True
        if entries and key == "enter" and entries[self.slash_index].name != composer.text:
            self._complete_slash(entries)
            return True
        if composer.text:
            return False
        if key == "end":
            self.transcript.follow()
            return True
        if key == "home":
            self.transcript.scroll_top()
            return True
        if key == "question_mark":
            self.run_command("help")
            return True
        if key == "up" and self.held and not composer.sent:
            self.query_one("#panel-lines", PanelList).focus()
            return True
        decision = self.current_decision()
        if decision is None or self.mode != "chat":
            return False
        if key in {"right_square_bracket", "left_square_bracket"}:
            self.run_command(
                "next_decision" if key == "right_square_bracket" else "previous_decision"
            )
            return True
        if decision.is_question:
            question = decision.questions[decision.current]
            if key.isdigit() and key != "0" and int(key) <= len(question.options):
                if not self._settling(decision):
                    self.pick_option(decision, int(key) - 1)
                    self._card_key = decision.escalation_id
                return True
            if key in {"o", "w"}:
                self.decision_key(key, decision.escalation_id)
                return True
            if key in {"left", "right"} and len(decision.questions) > 1:
                step = 1 if key == "right" else -1
                decision.current = (decision.current + step) % len(decision.questions)
                self.render_all()
                return True
            return False
        if key in {"a", "d", "n", "w"}:
            self.decision_key(key, decision.escalation_id)
            return True
        return False

    def _armed_key(self, event: events.Key) -> bool:
        """Handle the key that follows the first press of a key which needs a second one.

        The second press acts only if the card still shows the escalation the first one was
        made for. A confirmed `a` or `d` is carried out `HOLD_S` later (`_confirm`), so that
        a key held down decides nothing.

        Args:
            event: The key.

        Returns:
            True if the key was the second press (carried out, ignored or refused); False if
            it was another key: the first press is then forgotten, its letter is put into
            the composer, and the key itself is left to the composer to type.
        """
        armed, armed_for = self.armed, self.armed_for
        letter = ARM_LETTER.get(armed, "")
        soft = armed in {"note", "detail", "own", "send"}
        confirm = (bool(letter) and event.key == letter) or (soft and event.key == "enter")
        if confirm:
            current = self.current_decision()
            self.disarm()
            if current is None or current.escalation_id != armed_for or armed_for is None:
                self.flash("that step is no longer open: nothing was decided")
            elif soft:
                self._second_press(armed, armed_for)
            else:
                self._confirm(armed, armed_for)
            self.render_all()
            return True
        self.disarm()
        if event.is_printable and event.character and self.mode == "chat" and letter:
            self.composer.insert(letter)
        self.render_all()
        return False

    def _second_press(self, armed: str, escalation_id: str) -> None:
        """Carry out what a confirmed first press stood for.

        Args:
            armed: A value of `ARM_KEYS`, or "send".
            escalation_id: The escalation the first press was made for.
        """
        if armed in {"allow", "deny"}:
            self.decide_now(armed, escalation_id)
        elif armed == "note":
            self.begin_note(escalation_id)
        elif armed == "detail":
            self.run_command("detail", escalation_id)
        elif armed == "own":
            self.begin_answer(escalation_id)
        elif armed == "send":
            self._spawn(self._answer(escalation_id))

    def _arm(self, armed: str, decision: Decision) -> None:
        """Remember the first press of a key that needs a second one.

        Args:
            armed: A value of `ARM_KEYS`, or "send".
            decision: The open item the press was made for.
        """
        self.armed, self.armed_for = armed, decision.escalation_id
        self.render_all()

    def _defer(self, delay: float, work: Callable[[], None]) -> None:
        """Call a function after a delay; at once in a client without timers (`live` False).

        Args:
            delay: Seconds to wait.
            work: The function.
        """
        if self.live:
            self.set_timer(delay, work)
        else:
            work()

    def _confirm(self, wanted: str, escalation_id: str) -> None:
        """Take the second press of `a` or `d`: decide `HOLD_S` later unless the key repeats.

        A key that is held down sends the same letter again and again. The first two of them
        look like the two presses of a decision. The decision is therefore sent only if no
        third press of the letter follows within `HOLD_S` (`_held_key` sees that press).

        Args:
            wanted: "allow" or "deny".
            escalation_id: The escalation both presses were made for.
        """
        self._confirmed = (wanted, escalation_id)

        def carry_out() -> None:
            """Send the decision if no further press of the letter took it back."""
            if self._confirmed == (wanted, escalation_id):
                self._confirmed = None
                self.decide_now(wanted, escalation_id)

        self.defer(HOLD_S, carry_out)

    def _held_key(self, key: str) -> bool:
        """Recognise a decision letter that repeats because the key is held down.

        Side effects: a repeat right after a confirmation takes the confirmation back, forgets
        the pending first press, shows a message and redraws the screen.

        Args:
            key: The key that was pressed.

        Returns:
            True if the key is such a repeat and must be ignored: a third press right after
            a confirming one (which takes that confirmation back), or a further press of the
            same letter before it has been quiet for `REPEAT_QUIET_S`.
        """
        now = self.clock()
        if self._confirmed is not None and key == ARM_LETTER[self._confirmed[0]]:
            self._confirmed = None
            self._repeating = (key, now + REPEAT_QUIET_S)
            self.disarm()
            self.flash("the key repeats (is it held down?): nothing was decided")
            self.render_all()
            return True
        if self._repeating is not None:
            letter, until = self._repeating
            if key == letter and now < until:
                self._repeating = (letter, now + REPEAT_QUIET_S)
                return True
            self._repeating = None
        return False

    def _complete_slash(self, entries: list[Command]) -> None:
        """Put the selected slash command into the composer.

        Args:
            entries: What the list shows (`_slash_entries`); must not be empty.
        """
        chosen = entries[self.slash_index % len(entries)]
        takes_more = " " in chosen.slash
        self.composer.set_text(chosen.name + (" " if takes_more else ""))
        self.slash_index = 0
        self.render_all()

    def begin_note(self, escalation_id: str) -> None:
        """Put the composer into note mode for one open step.

        Nothing changes if the step is no longer open or is a question; a message says so.

        Args:
            escalation_id: The escalation of the step.
        """
        decision = self.model.decisions.get(escalation_id)
        self.disarm()
        if decision is None:
            self.flash("that step is no longer open")
            return
        if decision.is_question:
            self.flash("a question is answered with 1-9 or o o; alt+d declines it")
            return
        self.mode, self.note_for = "note", escalation_id
        self.composer.set_text(decision.note)
        self.composer.focus()
        self.render_all()

    def begin_answer(self, escalation_id: str) -> None:
        """Put the composer into answer mode for the question the card shows.

        Args:
            escalation_id: The escalation of the question set; nothing happens if it is no
                longer open.
        """
        decision = self.model.decisions.get(escalation_id)
        self.disarm()
        if decision is None or not decision.is_question:
            self.flash("that question is no longer open")
            return
        self.mode, self.answer_for = "answer", escalation_id
        self.composer.set_text(decision.free[decision.current])
        self.composer.focus()
        self.render_all()

    def pick_option(self, decision: Decision, option: int) -> None:
        """Choose an option of the question the card shows.

        A question with one choice takes the option, drops an own answer and moves on to the
        next unanswered question; one with several choices switches the option on or off.

        Args:
            decision: The open question set.
            option: The index of the option, from 0.
        """
        current = decision.current
        if decision.questions[current].multi:
            decision.picks[current] ^= {option}
        else:
            decision.picks[current] = {option}
            decision.free[current] = ""
            self._next_unanswered(decision)
        self.render_all()

    def _next_unanswered(self, decision: Decision) -> None:
        """Show the next question of a set that has no answer yet, if there is one.

        Args:
            decision: The open question set.
        """
        answers = decision.answers()
        count = len(decision.questions)
        for offset in range(1, count):
            index = (decision.current + offset) % count
            if not answers[index]:
                decision.current = index
                return

    def decision_key(
        self, letter: str, escalation_id: str | None = None, detail: bool = False
    ) -> None:
        """Handle a plain letter of the decision card for one open item.

        The first press is remembered and shown on the card; the second press of the same
        letter for the same item carries it out (`_second_press`).

        A repeat of the letter from a key held down is ignored before anything else
        (`_held_key`). When it follows a confirmation, it takes that confirmation back,
        forgets the pending first press, shows a message and redraws the screen.

        An `a` for a step whose command or change the card does not show whole opens the
        detail screen instead: such a step is allowed from there, where all of it is shown.

        Args:
            letter: A key of `ARM_KEYS`.
            escalation_id: The escalation the key is meant for; the item the card shows if
                None. If it is no longer open, nothing happens but a message.
            detail: True from the detail screen, which shows the whole step and one fixed
                escalation: the card's settling time and the rule for a cut step do not
                apply there.
        """
        if self._held_key(letter):
            return
        decision = (
            self.current_decision()
            if escalation_id is None
            else self.model.decisions.get(escalation_id)
        )
        if decision is None:
            self.disarm()
            self.flash("that step is no longer open: nothing was decided")
            return
        wanted = ARM_KEYS[letter]
        if decision.is_question and wanted in {"allow", "note"}:
            self.disarm()
            self.flash("a question is answered with 1-9 or o o, then enter; alt+d declines it")
            return
        again = self.armed == wanted and self.armed_for == decision.escalation_id
        if wanted in {"allow", "deny"} and not detail and not again and self._settling(decision):
            return
        if wanted == "allow" and not detail and self.card_hidden(decision):
            self._open_whole(decision)
            return
        if again:
            self.disarm()
            if wanted in {"allow", "deny"}:
                self._confirm(wanted, decision.escalation_id)
            else:
                self._second_press(wanted, decision.escalation_id)
            return
        self._arm(wanted, decision)

    def _open_whole(self, decision: Decision) -> None:
        """Open the detail screen for a step the card cannot show whole, and say why.

        Side effects: the item becomes the card's selection, and a pending first key press
        is forgotten.

        Args:
            decision: The open item.
        """
        self._show_detail(
            decision, "the card shows only a part of this step: here is all of it · a,a allows"
        )

    def disarm(self) -> None:
        """Forget the first press of a key that needs a second one."""
        self.armed, self.armed_for = "", None

    def decide_now(self, wanted: str, escalation_id: str) -> None:
        """Send the decision for one open item, named by its id.

        The note of the item goes along; in note mode for this item the composer's text is
        the note. If the escalation is no longer open, nothing is sent and a message says so.

        Args:
            wanted: "allow" or "deny".
            escalation_id: The escalation to decide.
        """
        decision = self.model.decisions.get(escalation_id)
        self.disarm()
        if decision is None:
            self.flash("that step is no longer open: nothing was decided")
            return
        if self.mode == "note" and self.note_for == escalation_id:
            decision.note = self.composer.value.strip()
            self.mode, self.note_for = "chat", None
            self.composer.set_text("")
        self._spawn(self._decide(decision.escalation_id, wanted, decision.note))
        self.render_all()

    async def _decide(self, escalation_id: str, wanted: str, note: str) -> None:
        """Send one decision and show a refusal on the card.

        Args:
            escalation_id: The escalation.
            wanted: "allow" or "deny".
            note: The note for Claude; "" for none.
        """
        request = self.actions.decide(escalation_id, wanted, note or None)
        self.call_later(self.render_all)  # shows "sent" while the session has not confirmed
        outcome = await request
        if not outcome.ok:
            self.flash(outcome.message, error=True)
        self.render_all()

    def action_decide(self, wanted: str) -> None:
        """Allow or deny with the chord key (`alt+a`, `alt+d`).

        What happens depends on the card and on the composer's text, as the table shows:

            the card began to show the item just now   nothing, with a message
            allow, and the card does not show all      the detail screen opens
            allow of a step a deny rule stopped        needs a second alt+a
            a step, text in the composer (chat mode)  send it as the note? y with it, n
                                                       without it, Enter and Escape decide
                                                       nothing
            otherwise (also a question, which          the decision is sent
            takes no note)

        The decision is bound to the escalation the card shows when the key is pressed.

        Args:
            wanted: "allow" or "deny".
        """
        decision = self.current_decision()
        if decision is None:
            self.flash("nothing waits for a decision")
            return
        if decision.is_question and wanted == "allow":
            self.flash("a question is answered with 1-9 or o o, then enter")
            return
        escalation_id = decision.escalation_id
        again = self.armed == wanted and self.armed_for == escalation_id
        if not again and self._settling(decision):
            return
        if wanted == "allow" and self.card_hidden(decision):
            self._open_whole(decision)
            return
        if wanted == "allow" and decision.by_rule and not again:
            self._arm(wanted, decision)
            return
        typed = self.composer.value.strip()
        if self.mode == "chat" and typed and not typed.startswith("/") and not decision.is_question:

            def with_note() -> None:
                """Decide with the composer's text as the note for Claude."""
                current = self.model.decisions.get(escalation_id)
                if current is not None:
                    current.note = typed
                    self.composer.set_text("")
                self.decide_now(wanted, escalation_id)

            self.disarm()
            self._ask(
                f"send the text in the input as a note with the {wanted}?",
                with_note,
                partial(self.decide_now, wanted, escalation_id),
                escalation_id=escalation_id,
                enter_cancels=True,
                keys="y with the note · n without it · enter or esc: decide nothing",
            )
            return
        self.decide_now(wanted, escalation_id)

    def _ask(
        self,
        prompt: str,
        yes: Callable[[], None],
        no: Callable[[], None] | None = None,
        escalation_id: str | None = None,
        enter_cancels: bool = False,
        keys: str = "y yes · n no · esc cancels",
    ) -> None:
        """Ask a yes-or-no question in the composer's header.

        The next `y` or `n` answers it and is not typed; Escape cancels it. Enter means no,
        or cancels with `enter_cancels`. Every other key is ignored while the question is
        open, so that an answer is never given by accident.

        Args:
            prompt: The question.
            yes: Called for `y`.
            no: Called for `n` (and for Enter unless `enter_cancels`); None does nothing.
            escalation_id: The escalation the question is about; when it closes, the
                question is dropped unanswered.
            enter_cancels: True if Enter answers nothing.
            keys: What the keys do, shown after the question.
        """
        self.ask = Ask(prompt, yes, no, escalation_id, enter_cancels, keys)
        self.composer.focus()
        self.render_all()

    def on_composer_submitted(self, message: Composer.Submitted) -> None:
        """Handle Enter in the composer according to the mode.

        Args:
            message: The message with the composer's text.
        """
        text = message.text.strip()
        composer = self.composer
        decision = self.current_decision()
        if self.ask is not None:
            return
        if self.mode == "search":
            self.transcript.search_step(-1)
            self._render_head()
            return
        if self.mode == "note":
            noted = self.model.decisions.get(self.note_for or "")
            if noted is not None:
                noted.note = text
            self.mode, self.note_for = "chat", None
            composer.set_text("")
            self.render_all()
            return
        if self.mode == "answer":
            asked = self.model.decisions.get(self.answer_for or "")
            if asked is not None and asked.is_question:
                asked.free[asked.current] = text
                if text and not asked.questions[asked.current].multi:
                    asked.picks[asked.current] = set()
                self._next_unanswered(asked)
                self._card_key = asked.escalation_id
            self.mode, self.answer_for = "chat", None
            composer.set_text("")
            self.render_all()
            return
        if not text:
            if decision is not None and decision.is_question:
                self._enter_on_question(decision)
            elif decision is not None:
                self.jump_to(decision)
            elif self.model.state in {"stopped", "failed"}:
                self.run_command("start")
            return
        self._remember(message.text)
        if self.mode == "side":
            composer.set_text("")
            self._spawn(self._ask_side(text))
            return
        if text.startswith("/"):
            word, _, rest = text.partition(" ")
            command = by_slash(word)
            if command is None and not is_claude_command(word):
                self.flash(f"no command {word} (/help lists them)", error=True)
                return
            if command is not None:
                composer.set_text("")
                self.run_command(command.id, rest.strip())
                return
            # Not calu's: Claude Code's own command, sent as chat text (it runs it itself).
        shown = self.model.agents.get(self.model.selected_tab)
        if (
            shown is not None
            and shown.key != MAIN
            and not shown.takes_messages
            and self.target == MAIN
            and self._confirm_main != (shown.key, message.text)
        ):
            self._confirm_main = (shown.key, message.text)
            self.flash(
                f"{shown.label} takes no messages (only a running background subagent does) "
                "· enter again sends this to main"
            )
            return
        self._confirm_main = None
        composer.set_text("")
        if self.model.state in {"stopped", "failed"}:
            self._spawn(self._start_and_send(message.text))
            return
        self._spawn(self._send(message.text, self.target, self.delivery))

    def _enter_on_question(self, decision: Decision) -> None:
        """Handle Enter on the question card while the composer is empty.

            a question of the set has no answer   show the first such question
            all answered, and the key before      send the answers
            was a choice or Enter on this card
            all answered otherwise                ask for Enter again (the card names the
                                                  answer that would be sent)

        Args:
            decision: The open question set the card shows.
        """
        if self._settling(decision):
            return
        if not decision.complete():
            answers = decision.answers()
            first = next(index for index, chosen in enumerate(answers) if not chosen)
            if first != decision.current:
                decision.current = first
                self.flash(
                    f"{decision.answered()} of {len(decision.questions)} answered: this "
                    "question is still open"
                )
            else:
                self.flash("this question has no answer yet: 1-9 choose, o o writes your own")
            self._card_key = decision.escalation_id
            self.render_all()
        elif self._card_key == decision.escalation_id:
            self._spawn(self._answer(decision.escalation_id))
        else:
            self._arm("send", decision)

    async def _start_and_send(self, text: str) -> None:
        """Start the stopped session, then send a message; on a failure put the text back.

        Args:
            text: The message.
        """
        resume = self.model.claude_session_id
        outcome = await self.actions.restart(resume, self.next_model, self.next_effort)
        if not outcome.ok:
            if not self.composer.text:
                self.composer.set_text(text)
            self.flash(f"the session did not start: {outcome.message}", error=True)
            return
        self.next_model = self.next_effort = None
        await self._send(text, MAIN, "queued")
        self.render_all()

    async def _send(self, text: str, target: str, delivery: str, held: bool = False) -> None:
        """Send a chat message; on a refusal keep the text and say why.

        Args:
            text: The message.
            target: `MAIN` or the id of a running background subagent.
            delivery: "queued" or "inject".
            held: True for a held draft: a refused one goes back to the front of the held
                drafts. Otherwise the text goes back into the composer if that is empty.
        """
        outcome = await self.actions.send(text, target, delivery)
        if outcome.ok:
            self.flash("")
            self.transcript.follow()
            return
        if held:
            self.held.insert(0, text)
            self.flash(f"{outcome.message} · the draft is held again (f2 lists it)", error=True)
            self.render_all()
            return
        if not self.composer.text:
            self.composer.set_text(text)
        self.flash(outcome.message, error=True)

    async def _answer(self, escalation_id: str, text: str | None = None) -> None:
        """Send the answer to a question of the agent.

        Args:
            escalation_id: The escalation of the question.
            text: The answer; None composes it from what was chosen on the card.
        """
        request = self.actions.answer(escalation_id, text)
        self.call_later(self.render_all)  # shows "sent" while the session has not confirmed
        outcome = await request
        if not outcome.ok:
            self.flash(outcome.message, error=True)
        self.render_all()

    async def _ask_side(self, question: str) -> None:
        """Ask a side question and show the exchange in the side panel.

        Args:
            question: The question.
        """
        if not self.side_open:
            self.side_open = True
            self.mode = "side"
            self._breakpoints()
        self.call_next(self.render_all)
        await self.actions.ask_side(question)
        self.render_all()

    def jump_to(self, decision: Decision) -> None:
        """Show the step of an open item in the transcript, in the tab of its agent.

        Args:
            decision: The open item.
        """
        step = self.model.step(decision.tool_use_id)
        if step is None:
            return
        key = decision.agent_id or MAIN
        if self.model.selected_tab not in {ALL, key}:
            self.select_tab(key)
        self.transcript.focus()
        self.transcript.set_cursor(step.id)

    # ------------------------------------------------------------------ agents and modes

    def select_tab(self, key: str) -> None:
        """Show an agent's transcript and aim the composer at that agent if it takes messages.

        Args:
            key: `MAIN`, `ALL` or an `agent_id`; an unknown key does nothing.
        """
        if key not in self.model.tabs():
            return
        self.model.select(key)
        agent = self.model.agents.get(key)
        self.target = key if agent is not None and agent.takes_messages else MAIN
        own = self.model.open_decisions(key) if key != ALL else []
        if own:
            self.selected = own[0].escalation_id
            self._own_switch = True
            self.disarm()
        self.transcript.now = self.clock()
        self.transcript.show_tab(key)
        self.render_all()

    def action_agent(self, step: int) -> None:
        """Show the next or the previous agent tab.

        Args:
            step: +1 for the next tab, -1 for the previous one; the row wraps around.
        """
        tabs = self.model.tabs()
        index = tabs.index(self.model.selected_tab) if self.model.selected_tab in tabs else 0
        self.select_tab(tabs[(index + step) % len(tabs)])

    def action_tab_number(self, number: int) -> None:
        """Show the tab with a number.

        Args:
            number: 1 is the main agent, 2 the first subagent and so on; 0 is the view of all
                agents.
        """
        tabs = self.model.tabs()
        if number == 0:
            self.select_tab(ALL)
        elif number <= len(tabs):
            self.select_tab(tabs[number - 1])

    def action_cycle_mode(self, step: int) -> None:
        """Complete what is being typed, or else change the send mode.

        What is completed is a slash command, its argument or a file path, in that order of
        precedence. Only when nothing is completed does the send mode change.

        Args:
            step: +1 for the next mode, -1 for the previous one.
        """
        text = self.composer.text
        entries = self._slash_entries()
        if entries:
            self._complete_slash(entries)
            return
        if text.startswith("/") and " " not in text:
            found = completions(text)
            if found:
                self.composer.set_text(found[0] + " ")
            return
        arguments = argument_completions(text, {"/trust": self.model.honesty.worktrees})
        if text.startswith("/") and arguments:
            word = text.partition(" ")[0]
            grown = arguments[0] if len(arguments) == 1 else completion.common_prefix(arguments)
            self.composer.set_text(f"{word} {grown}")
            return
        paths = self._path_completions()
        if paths is not None:
            (row, start, column), found = paths
            if found:
                grown = found[0] if len(found) == 1 else completion.common_prefix(found)
                self.composer.replace(
                    grown + ("" if grown.endswith("/") or len(found) > 1 else " "),
                    (row, start + 1),
                    (row, column),
                )
                self._render_head()
            return
        if self.mode != "chat":
            return
        modes = self._send_modes()
        current = (self.target, self.delivery if self.target == MAIN else "inject")
        index = modes.index(current) if current in modes else 0
        self.target, delivery = modes[(index + step) % len(modes)]
        if self.target == MAIN:
            self.delivery = delivery
        self.message = ""
        self.render_all()

    def action_send_other(self) -> None:
        """Send the composer's text once with the other delivery to the main agent."""
        text = self.composer.text
        if not text.strip() or self.mode != "chat":
            return
        other = "queued" if self.delivery == "inject" else "inject"
        text = self.composer.value
        self._remember(text)
        self.composer.set_text("")
        self._spawn(self._send(text, MAIN, other))

    # ------------------------------------------------------------------ scrolling and focus

    def action_scroll(self, pages: float) -> None:
        """Scroll the transcript by pages while the composer keeps the focus.

        Args:
            pages: 1.0 is one page towards the end, -1.0 one towards the start.
        """
        self.transcript.scroll_pages(pages)

    def action_scroll_line(self, lines: int) -> None:
        """Scroll the transcript by lines while the composer keeps the focus.

        Args:
            lines: Positive scrolls towards the end.
        """
        self.transcript.scroll_lines(lines)

    def action_top(self) -> None:
        """Jump to the start of the transcript."""
        self.transcript.scroll_top()

    def action_follow(self) -> None:
        """Jump to the end of the transcript and follow new output."""
        self.transcript.follow()

    def action_focus_transcript(self) -> None:
        """Move the focus into the transcript; Escape brings it back."""
        self.transcript.focus()

    def action_escape(self) -> None:
        """Step back once: cancel, close, return to the composer, or count towards an interrupt.

        Only the first of these steps that applies is taken:

        1. Cancel a yes-or-no question.
        2. Forget a first decision key.
        3. Close the list of slash commands.
        4. End a search.
        5. Leave note or answer mode.
        6. Close the side questions.
        7. Close the side panel on a narrow screen.
        8. Return the focus to the composer.
        9. While the session works, a second Escape within `DOUBLE_ESCAPE_S` interrupts the
           turn.
        """
        if self.ask is not None:
            self.ask = None
        elif self.armed:
            self.disarm()
        elif self._slash_entries():
            self.slash_closed = self.composer.text
        elif self.mode == "search":
            self.mode = "chat"
            self.transcript.search("")
            self.composer.set_text("")
        elif self.mode in {"note", "answer"}:
            self.mode, self.note_for, self.answer_for = "chat", None, None
            self.composer.set_text("")
        elif self.side_open:
            self.side_open = False
            self.mode = "chat"
            self._breakpoints()
        elif self.panel_open:
            self.panel_open = False
            self._breakpoints()
            self.composer.focus()
        elif self.focused is not self.composer:
            self.composer.focus()
        elif self.model.working():
            now = self.clock()
            if self._escape_at is not None and now - self._escape_at <= DOUBLE_ESCAPE_S:
                self._escape_at = None
                self.run_command("interrupt")
            else:
                self._escape_at = now
                if self.live:
                    self.set_timer(DOUBLE_ESCAPE_S, self._forget_escape)
        self.message = ""
        self.render_all()

    def _forget_escape(self) -> None:
        """Forget a single Escape after `DOUBLE_ESCAPE_S`."""
        self._escape_at = None
        self._render_footer()

    def action_detach(self) -> None:
        """Leave the client; the session keeps running.

        Drafts that are still held would be lost, so with held drafts the client asks first.
        """
        if self.held and self.ask is None and len(self.screen_stack) == 1:
            count = len(self.held)
            what = "1 held draft is" if count == 1 else f"{count} held drafts are"
            self._ask(f"{what} not sent and will be lost: detach?", self._leave)
            return
        self._leave()

    def _leave(self) -> None:
        """Close the connection and end the app."""
        self.link.detach()
        self.exit()

    async def action_quit(self) -> None:
        """Leave the client as `detach` does (Textual's own quit key)."""
        self.action_detach()

    def action_help_quit(self) -> None:
        """Say how to leave instead of quitting on ctrl+c, which copies in the composer."""
        self.flash("ctrl+d detaches (the session keeps running) · esc esc interrupts the turn")

    # ------------------------------------------------------------------ commands

    def action_command(self, command_id: str) -> None:
        """Run a command of `COMMANDS` from a key binding.

        Args:
            command_id: The id of the command.
        """
        self.run_command(command_id)

    def run_command(self, command_id: str, rest: str = "") -> None:
        """Carry out a command: from a key, the palette or a slash command.

        A command the session cannot carry out shows its reason and does nothing else.

        Args:
            command_id: The id of a `Command`.
            rest: What followed the slash command on the line; "" from a key or the palette.
        """
        command = next((entry for entry in COMMANDS if entry.id == command_id), None)
        if command is None:
            return
        reason = command.unavailable(self.capabilities)
        if reason:
            self.flash(f"{command.name or command.title}: {reason}", error=True)
            return
        handler = getattr(self, f"_cmd_{command_id}", None)
        if handler is None:
            self.flash(f"{command.title}: {command.key or command.slash}")
            return
        handler(rest)
        if self.is_running:
            self.render_all()

    def _find_decision(self, rest: str) -> tuple[Decision | None, str]:
        """Read an optional escalation id from the start of a command's arguments.

        Side effect: clears `selected` when the card's item is no longer open
        (`current_decision`), if no id leads the arguments.

        Args:
            rest: The arguments.

        Returns:
            The open item the id names (or the one the card shows if no id leads the
            arguments) and the remaining text.
        """
        word, _, tail = rest.partition(" ")
        if word.removeprefix("#") in self.model.decisions:
            return self.model.decisions[word.removeprefix("#")], tail.strip()
        return self.current_decision(), rest.strip()

    def _names_decision(self, rest: str) -> bool:
        """Tell whether a command's arguments begin with the id of an open item.

        Args:
            rest: The arguments.

        Returns:
            True if the first word, with or without a leading `#`, is such an id.
        """
        return rest.split(" ", 1)[0].removeprefix("#") in self.model.decisions

    def _wrong_id(self, rest: str, command: str) -> bool:
        """Refuse a decision command whose first word looks like an id but names no open item.

        The card and the side panel show each open item with its id (`#12`). A number that is
        no such id is most likely a slip or a position in the list; taking it as the note
        would decide the step the card shows, which may be another one.

        Side effect: shows the open ids if the command is refused.

        Args:
            rest: The command's arguments.
            command: The slash word, for the message.

        Returns:
            True if the command was refused.
        """
        word = rest.split(" ", 1)[0]
        looks_like_id = word.startswith("#") or word.isdigit()
        if not looks_like_id or self._names_decision(rest) or not self.model.decisions:
            return False
        open_ids = ", ".join(f"#{key}" for key in self.model.decisions)
        self.flash(
            f"no open decision {word}; open: {open_ids} · a note that begins with a number "
            f"goes after the id: {command} #<id> <note>",
            error=True,
        )
        return True

    def _cmd_allow(self, rest: str) -> None:
        """Allow an open step at once (`/allow [id] [note]`).

        Without an id the step the card shows is meant. If the card began to show it only a
        moment ago (`CARD_SETTLE_S`), nothing is sent and the command stays in the input.

        Args:
            rest: An optional escalation id and note.
        """
        if self._wrong_id(rest, "/allow"):
            return
        decision, note = self._find_decision(rest)
        named = self._names_decision(rest)
        if decision is None:
            self.flash("nothing waits for a decision")
        elif decision.is_question:
            self.flash("a question is answered with /answer <text>", error=True)
        elif not named and self._settling(decision):
            self.composer.set_text(f"/allow {rest}".rstrip())
        else:
            self._spawn(self._decide(decision.escalation_id, "allow", note or decision.note))

    def _cmd_deny(self, rest: str) -> None:
        """Deny an open step at once (`/deny [id] [note]`).

        Without an id the step the card shows is meant. If the card began to show it only a
        moment ago (`CARD_SETTLE_S`), nothing is sent and the command stays in the input.

        Args:
            rest: An optional escalation id and note.
        """
        if self._wrong_id(rest, "/deny"):
            return
        decision, note = self._find_decision(rest)
        named = self._names_decision(rest)
        if decision is None:
            self.flash("nothing waits for a decision")
        elif not named and self._settling(decision):
            self.composer.set_text(f"/deny {rest}".rstrip())
        else:
            self._spawn(self._decide(decision.escalation_id, "deny", note or decision.note))

    def _cmd_note(self, rest: str) -> None:
        """Put the composer into note mode for the open step.

        A question or a closed step shows a message and leaves the composer unchanged.

        Args:
            rest: Ignored.
        """
        decision = self.current_decision()
        if decision is None:
            self.flash("nothing waits for a decision")
        else:
            self.begin_note(decision.escalation_id)

    def _cmd_answer(self, rest: str) -> None:
        """Answer a question in the user's own words (`/answer [id] <text>`).

        Args:
            rest: An optional escalation id and the answer; without a text the answer chosen
                on the card is sent.
        """
        decision, text = self._find_decision(rest)
        if decision is None or not decision.is_question:
            self.flash("no question of the agent is open", error=True)
        else:
            self._spawn(self._answer(decision.escalation_id, text or None))

    def _cmd_detail(self, rest: str) -> None:
        """Open the full-screen view of an open item, or close it if it is shown.

        Side effects: when it opens, the item becomes the card's selection, and a pending
        first key press is forgotten.

        Args:
            rest: An optional escalation id.
        """
        if isinstance(self.screen, DetailScreen):
            self.screen.dismiss()
            return
        if self._wrong_id(rest, "/why"):
            return
        decision, _ = self._find_decision(rest)
        if decision is None:
            self.flash("nothing waits for a decision")
            return
        self._show_detail(decision)

    def _show_detail(self, decision: Decision, notice: str = "") -> None:
        """Open the detail screen of one open item and fetch what the checker saw.

        Side effects: the item becomes the one the card shows, and a pending first key press
        is forgotten.

        Args:
            decision: The open item.
            notice: A sentence shown above the keys of the screen.
        """
        self.disarm()
        self.selected = decision.escalation_id
        self._own_switch = True
        screen = DetailScreen(decision.escalation_id, notice)
        self.push_screen(screen)
        self._spawn(self._load_detail(screen))

    async def _load_detail(self, screen: DetailScreen) -> None:
        """Fetch what the checker saw and hand it to the detail view.

        Args:
            screen: The open detail view.
        """
        outcome = await self.actions.why(screen.escalation_id)
        if screen.is_attached:
            data = outcome.data if outcome.ok and isinstance(outcome.data, dict) else None
            screen.set_context(data, "" if data else outcome.message or "no answer")

    def _step_decision(self, step: int) -> None:
        """Show another open item on the card.

        Args:
            step: +1 for the next one, -1 for the previous one.
        """
        waiting = list(self.model.decisions)
        current = self.current_decision()
        if current is None or len(waiting) < 2:
            return
        index = waiting.index(current.escalation_id)
        self.selected = waiting[(index + step) % len(waiting)]
        self._own_switch = True
        self.disarm()

    def _cmd_next_decision(self, rest: str) -> None:
        """Show the next open item on the card.

        Args:
            rest: Ignored.
        """
        self._step_decision(1)

    def _cmd_previous_decision(self, rest: str) -> None:
        """Show the previous open item on the card.

        Args:
            rest: Ignored.
        """
        self._step_decision(-1)

    def _cmd_next_agent(self, rest: str) -> None:
        """Show the next agent tab.

        Args:
            rest: Ignored.
        """
        self.action_agent(1)

    def _cmd_previous_agent(self, rest: str) -> None:
        """Show the previous agent tab.

        Args:
            rest: Ignored.
        """
        self.action_agent(-1)

    def _cmd_pick_agent(self, rest: str) -> None:
        """Switch to an agent by name, or list the agents to choose from (`/agent [name]`).

        Args:
            rest: A part of the agent's name; empty opens the list.
        """
        if rest:
            wanted = rest.lower()
            for key in self.model.tabs():
                if wanted in (ALL if key == ALL else self.model.label(key)).lower():
                    self.select_tab(key)
                    return
            self.flash(f"no agent matches {rest}", error=True)
            return
        entries = []
        for key in self.model.tabs():
            if key == ALL:
                entries.append(
                    (
                        "all agents",
                        partial(self.select_tab, key),
                        "every agent's blocks in the order they arrived",
                    )
                )
                continue
            agent = self.model.agents[key]
            waiting = len(self.model.open_decisions(key))
            about = [self.model.activity_of(agent)]
            if agent.subagent_type:
                about.append(agent.subagent_type)
            if agent.background:
                about.append("background")
            if waiting:
                about.append(f"{waiting} decision{'s' if waiting != 1 else ''} wait")
            entries.append((agent.label, partial(self.select_tab, key), ", ".join(about)))
        self.search_commands(entries, placeholder="agent…")

    def _cmd_cycle_mode(self, rest: str) -> None:
        """Change the send mode, unless the composer's text completes first.

        A composer text that completes (a slash command, its argument or a file path) is
        completed instead, and the send mode stays as it is. See `action_cycle_mode`.

        Args:
            rest: Ignored.
        """
        self.action_cycle_mode(1)

    def _cmd_send_other(self, rest: str) -> None:
        """Send the composer's text once with the other delivery.

        Args:
            rest: Ignored.
        """
        self.action_send_other()

    def _cmd_inject(self, rest: str) -> None:
        """Send a message into the running turn (`/inject <text>`).

        Args:
            rest: The message.
        """
        if not rest:
            self.flash("usage: /inject <text>", error=True)
        else:
            self._spawn(self._send(rest, MAIN, "inject"))

    def _cmd_to(self, rest: str) -> None:
        """Send a message to a running background subagent (`/to <agent> <text>`).

        Args:
            rest: The agent's name or id, then the message.
        """
        name, _, text = rest.partition(" ")
        if not name or not text.strip():
            self.flash("usage: /to <agent> <text>", error=True)
            return
        found = next(
            (
                agent.key
                for agent in self.model.agents.values()
                if agent.key != MAIN and (name == agent.key or name.lower() in agent.label.lower())
            ),
            name,
        )
        self._spawn(self._send(text.strip(), found, "inject"))

    def _cmd_side(self, rest: str) -> None:
        """Ask a side question, or open and close the side questions (`/btw [question]`).

        Args:
            rest: The question; empty toggles the panel.
        """
        if rest:
            self._spawn(self._ask_side(rest))
            return
        self.side_open = not self.side_open
        self.mode = "side" if self.side_open else "chat"
        self._breakpoints()
        self.composer.focus()

    def _cmd_join(self, rest: str) -> None:
        """Join this session into an ARC chat channel (`/join #channel ...`, `arc.command`).

        Args:
            rest: The channel and its options; empty says what the command needs.
        """
        if not rest.strip():
            self.report(Outcome(False, "/join needs a channel: /join #channel [as nick]"))
            return
        self._request(self.actions.arc_command(f"join {rest}"))

    def _cmd_leave(self, rest: str) -> None:
        """Take this session out of an ARC chat channel (`/leave #channel`, `arc.command`).

        Args:
            rest: The channel; empty says what the command needs.
        """
        if not rest.strip():
            self.report(Outcome(False, "/leave needs a channel: /leave #channel"))
            return
        self._request(self.actions.arc_command(f"part {rest}"))

    def _cmd_arc(self, rest: str) -> None:
        """Carry out an ARC command for this session (`/arc ...`, `arc.command`).

        Args:
            rest: The text after `/arc`; empty says what the command takes.
        """
        if not rest.strip():
            self.report(Outcome(False, "/arc needs a command: /arc join #channel, /arc list, ..."))
            return
        self._request(self.actions.arc_command(rest))

    def _cmd_statusbar(self, rest: str) -> None:
        """Switch the status bar on or off, or change it (`/statusbar ...`, `statusbar.set`).

        Args:
            rest: The text after `/statusbar`; the session parses it. Empty shows the settings.
        """
        self._request(self.actions.set_statusbar(rest))

    def _cmd_comment(self, rest: str) -> None:
        """Comment on lines of a project file (`/comment <path> <from> <to> <text>`).

        Args:
            rest: Path, first line, last line and the comment.
        """
        parts = rest.split(" ", 3)
        if len(parts) < 4 or not (parts[1].isdigit() and parts[2].isdigit()):
            self.flash("usage: /comment <path> <from> <to> <text>", error=True)
            return

        async def send() -> None:
            """Send the comment and show the result."""
            self.report(
                await self.actions.comment(parts[0], int(parts[1]), int(parts[2]), parts[3])
            )

        self._spawn(send())

    def _request(self, work: Coroutine[Any, Any, Outcome], done: str = "") -> None:
        """Run a request and show its result in the composer's header.

        Args:
            work: The action's coroutine.
            done: What to say on success.
        """

        async def run() -> None:
            """Await the action and report."""
            self.report(await work, done)
            self.render_all()

        self._spawn(run())

    def _cmd_interrupt(self, rest: str) -> None:
        """Interrupt the running turn.

        Args:
            rest: Ignored.
        """
        self._request(self.actions.interrupt(), "interrupt sent")

    def _cmd_stop(self, rest: str) -> None:
        """Stop the Claude session.

        Args:
            rest: Ignored.
        """
        self._request(self.actions.stop(), "the session stopped (/start starts it again)")

    def _cmd_start(self, rest: str) -> None:
        """Start the session, or resume a stored one (`/start [resume id | new]`).

        The start uses the model and the effort chosen with `/model` and `/effort` since the
        session stopped. A stopped session is started at once. A running session is stopped
        and started again at once, without a confirmation, when no id is given or `new` is
        given: its running turn ends and its background tasks and subagents are lost. A
        running session with an id is resumed with that conversation after a confirmation
        (`_resume`).

        Args:
            rest: A Claude session id to resume, or `new` for a new conversation; empty
                resumes the conversation of this session if it has one.
        """
        running = self.model.state not in {"stopped", "failed"}
        if running and rest and rest != "new":
            self._resume(rest)
            return
        resume = None if rest == "new" else (rest or self.model.claude_session_id)
        other = resume != self.model.claude_session_id
        self._spawn(self._restart(resume, self.next_model, self.next_effort, reload=other))

    def _with_admin[T](
        self,
        why: str,
        work: Callable[[str | None], Coroutine[Any, Any, T]],
        then: Callable[[T], None],
        failed: str,
    ) -> None:
        """Run one piece of work with the user login.

        A login that needs the user password asks for it first, and again after a wrong one;
        Escape (or an empty answer) says that nothing was done.
        The caller has checked `self.admin.problem()`.

        Args:
            why: The sentence the password prompt shows, e.g. "It reads the list of sessions."
            work: `async (password) -> T`; it raises `PasswordNeeded` or `AdminFailed`.
            then: Called with what `work` returned; not called when it failed (the reason is
                shown) or when the user gave no password.
            failed: The beginning of the message for a failure, e.g. "the sessions could not
                be read".
        """

        def ask(problem: str = "") -> None:
            """Ask for the password if one is needed, then do the work.

            Args:
                problem: What was wrong with the password given before, or "".
            """

            async def run(password: str | None) -> None:
                """Do the work and hand its result on, or say why not.

                Args:
                    password: The credential's password, or None if none is needed.
                """
                try:
                    result = await work(password)
                except PasswordNeeded as error:
                    ask(str(error))
                    return
                except AdminFailed as error:
                    self.flash(f"{failed}: {error}", error=True)
                    return
                then(result)

            def answered(password: str | None) -> None:
                """Go on with the password; without one nothing is done, and that is said.

                Args:
                    password: What the user typed, or None.
                """
                if password is None:
                    self.flash(f"{failed}: no password given", error=True)
                else:
                    self._spawn(run(password))

            if self.admin.needs_password():
                self.push_screen(PasswordScreen(why, self.palette, problem), answered)
            else:
                self._spawn(run(None))

        ask()

    def _with_sessions(self, then: Callable[[list[herd.SessionRow]], None]) -> None:
        """Read the running sessions from the database, asking for a password if needed.

        Side effect: remembers the name of the attached session (`SessionModel.set_name`),
        which the status line shows.

        Args:
            then: Called with the sessions; not called when they cannot be read (the reason
                is shown).
        """
        problem = self.admin.sessions_problem()
        if problem is not None:
            self.flash(f"not read here; use: calu sessions · {problem}", error=True)
            return

        def read(rows: list[herd.SessionRow]) -> None:
            """Take the attached session's name from the rows and hand them on.

            Args:
                rows: The running sessions.
            """
            self._take_name(rows)
            then(rows)

        self._with_admin(
            "It reads the list of sessions.",
            self.admin.sessions,
            read,
            "the sessions could not be read",
        )

    def _take_name(self, rows: Sequence[herd.SessionRow]) -> None:
        """Show the name the attached session has in the database.

        Args:
            rows: The running sessions as the database lists them.
        """
        for row in rows:
            if row.id == self.model.calu_session_id:
                self._changed(self.model.set_name(row.name))

    def _cmd_running(self, rest: str) -> None:
        """Show the sessions that run (`/running [text]`).

        One line per session (`session_row_text`): those with open decisions first, then the
        newest. A session `/switch` can attach to starts with `▸`; any other is followed by
        the reason it cannot (`switch_refusal`), and the attached one by "(shown here)".
        Below the sessions, one line per running `calu serve` names the projects directory it
        serves (`AdminAccess.served`), so that `/new` and `/fork` can be aimed inside it.

        Args:
            rest: If not empty, only the sessions whose id, name, directory or host contains
                this text are listed (upper and lower case count as equal).
        """
        wanted = rest.strip().lower()
        problem = self.admin.sessions_problem()
        if problem is not None:
            self.flash(f"not read here; use: calu sessions · {problem}", error=True)
            return

        async def read(password: str | None) -> tuple[list[herd.SessionRow], list[Served]]:
            """Read the sessions and the servers with one password.

            Args:
                password: The credential's password, or None if none is needed.

            Returns:
                The running sessions, and the running servers (empty if those cannot be
                read; the sessions are still shown).

            Raises:
                PasswordNeeded: If the password is missing or wrong.
                AdminFailed: If the sessions cannot be read.
            """
            rows = await self.admin.sessions(password)
            try:
                served = await self.admin.served(password)
            except AdminFailed:
                served = []
            return rows, served

        def shown(found: tuple[list[herd.SessionRow], list[Served]]) -> None:
            """Take the attached session's name from the rows and open the page.

            Args:
                found: What `read` returned.
            """
            self._take_name(found[0])
            show(*found)

        def show(rows: list[herd.SessionRow], served: list[Served]) -> None:
            """Open the page.

            Args:
                rows: The running sessions.
                served: The running servers.
            """
            listed = [
                row
                for row in rows
                if wanted in f"{row.id} {row.name} {row.directory} {row.hostname}".lower()
            ]
            listed.sort(key=lambda row: row.open_escalations == 0)
            body: list[Text] = []
            width = max(40, self.size.width - 4)
            states = min(24, max((len(session_state_text(row)) for row in listed), default=10))
            for row in listed:
                refusal = switch_refusal(row, self.model.calu_session_id, self.admin.session_host())
                why = f"  (no /switch: {refusal})" if refusal else ""
                if row.id == self.model.calu_session_id:
                    why = "  (shown here)"
                line = Text(
                    ("  " if refusal else "▸ ")
                    + session_row_text(row, width - 2 - len(why), max(10, states))
                )
                if row.open_escalations:
                    line.stylize(f"bold {self.palette.orange}")
                line.append(why, self.palette.muted)
                body.append(line)
            if not body:
                none = f"no running session contains {rest.strip()}" if wanted else None
                body = [Text(none or "no session is running", self.palette.muted)]
            body.append(Text(""))
            for server in served:
                body.append(Text(server.line(), self.palette.muted))
            count = f"{len(listed)} of {len(rows)} running sessions" if wanted else ""
            # `/rename` needs this machine's calu login (not there through a relay).
            rename = (
                " · /rename <name> names the session this client shows"
                if self.admin.problem() is None
                else ""
            )
            for hint in (
                count,
                "/switch <beginning of an id or of a name> attaches to a session marked ▸",
                "/running <text> lists only the sessions with that text" + rename,
            ):
                if hint:
                    body.append(Text(hint, self.palette.muted))
            self._page("Sessions that run", body)

        self._with_admin(
            "It reads the list of sessions.", read, shown, "the sessions could not be read"
        )

    def _cmd_rename(self, rest: str) -> None:
        """Give the attached session a name, or take its name away (`/rename [name]`).

        The name is stored in the database with this machine's calu login
        (`sessions.name`); `/running`, `calu sessions` and the other front ends show it. The
        session itself does not read it.

        Args:
            rest: The name, at most `herd.MAX_NAME_CHARS` characters; empty removes the name.
        """
        name = " ".join(rest.split())
        session_id = self.model.calu_session_id
        if not session_id:
            self.flash("not renamed: this client does not know the session's id yet", error=True)
            return
        if len(name) > herd.MAX_NAME_CHARS:
            self.flash(
                f"a session's name has at most {herd.MAX_NAME_CHARS} characters, not {len(name)}",
                error=True,
            )
            return
        problem = self.admin.problem()
        if problem is not None:
            self.flash(f"not renamed here · {problem}", error=True)
            return

        def renamed(stored: str) -> None:
            """Show the stored name.

            Args:
                stored: The name as the database holds it now.
            """
            self._changed(self.model.set_name(stored))
            self.flash(
                f'this session is now called "{stored}"' if stored else "the name is removed"
            )

        self._with_admin(
            "It stores the session's name.",
            partial(self.admin.rename_session, session_id, name),
            renamed,
            "the name was not stored",
        )

    def _cmd_switch(self, rest: str) -> None:
        """Attach this client to another running session (`/switch <id>`).

        The client ends with the session's id in `switch_to`; `calu attach` attaches to it.
        It ends only for a session `calu attach` accepts (`switch_refusal`): otherwise it
        stays and says why.

            no running session starts with the id        ──► "0 running sessions start with"
            exactly one of them can be switched to       ──► switch to it
            several can                                  ──► ask for more of the id
            none can                                     ──► say why, per session

        Args:
            rest: The beginning of the session's id or of its name (`/rename`).
        """
        wanted = rest.strip()
        if not wanted:
            self.flash(
                "usage: /switch <beginning of a session id or of its name> · /running lists them"
            )
            return

        def switch(rows: list[herd.SessionRow]) -> None:
            """Pick the one session the id names and end the client, or say why not.

            Args:
                rows: The running sessions.
            """
            found = [
                row
                for row in rows
                if row.id.startswith(wanted) or row.name.lower().startswith(wanted.lower())
            ]
            if not found:
                self.flash(
                    f"0 running sessions start with {wanted}; /running lists them", error=True
                )
                return
            host = self.admin.session_host()
            refusals = {
                row.id: switch_refusal(row, self.model.calu_session_id, host) for row in found
            }
            usable = [row for row in found if not refusals[row.id]]
            if len(usable) > 1:
                self.flash(
                    f"{len(usable)} running sessions start with {wanted}; /running lists them",
                    error=True,
                )
                return
            if not usable:
                reasons = "; ".join(f"{row.id}: {refusals[row.id]}" for row in found)
                self.flash(f"cannot switch: {reasons}", error=True)
                return
            self.switch_to = usable[0].id
            self.exit()

        self._with_sessions(switch)

    def _cmd_new(self, rest: str) -> None:
        """Ask `calu serve` for a new session in this directory and switch to it (`/new`).

        Args:
            rest: The first message for Claude, or "".
        """
        self._request_session("new", rest)

    def _cmd_fork(self, rest: str) -> None:
        """Ask `calu serve` for a fork of this conversation and switch to it (`/fork`).

        Args:
            rest: The first message for Claude, or "".
        """
        if not self.model.claude_session_id:
            self.flash("nothing to fork yet: the session has no Claude session id", error=True)
            return
        self._request_session("fork", rest)

    def _cmd_rewind(self, rest: str) -> None:
        """Start a session that branches off before a turn of this conversation (`/rewind`).

        The undo of the terminal client: the new session knows the conversation up to the
        turn before `N` and nothing after it; this session and its conversation stay as they
        are. The turn numbers are those of the lines that end each turn (`── turn 3 ──`).
        Files that later turns changed are not changed back.

        Args:
            rest: The turn number `N` (2 or more, at most the turn that runs or the one after
                the last ended turn), then optionally the first message for Claude.
        """
        word, _, prompt = rest.strip().partition(" ")
        last = self.model.turn + 1
        if not self.model.claude_session_id:
            self.flash("nothing to rewind yet: the session has no Claude session id", error=True)
            return
        if not word.isdigit():
            self.flash(
                "usage: /rewind <turn> [first message] · the new session starts before that "
                f"turn (2 to {last}); this one stays as it is",
                error=True,
            )
            return
        turn = int(word)
        if turn < 2:
            self.flash("before turn 1 nothing was said: /new starts an empty session", error=True)
            return
        if turn > last:
            self.flash(
                f"this conversation has {self.model.turn} ended "
                f"turn{'s' if self.model.turn != 1 else ''}: /rewind takes 2 to {last}",
                error=True,
            )
            return
        self._request_session("rewind", prompt, before_turn=turn)

    def _request_session(
        self, kind: Literal["new", "fork", "rewind"], prompt: str, before_turn: int | None = None
    ) -> None:
        """File a session request with this machine's calu login, then switch (D208).

            no credential            ──► say which command does the same
            password needed          ──► ask for it (again after a wrong one)
            the server started it    ──► remember the session in `switch_to` and end the
                                         client; `calu attach` attaches to it next
            no server, or a refusal  ──► say why; nothing else changes

        The request names this machine and this user (`client_os_user`): a client attached
        from another machine gets no answer and is told so. It carries the project, model and
        effort of the attached session, so that the new session runs as this one does.

        Args:
            kind: "new" for a new conversation, "fork" for a copy of this one, "rewind" for a
                branch of this one that starts before the turn `before_turn`.
            prompt: The first message for Claude, or "".
            before_turn: With "rewind": the number of the turn the branch starts before.
        """
        claude_id = self.model.claude_session_id
        command = (
            "calu start"
            + {
                "new": "",
                "fork": f" --fork {claude_id}",
                "rewind": f" --resume {claude_id} --fork-before-turn {before_turn}",
            }[kind]
        )
        problem = self.admin.sessions_problem()
        if problem is not None:
            self.flash(f"not started here; use: {command} · {problem}", error=True)
            return
        wanted = SessionRequest(
            hostname=socket.gethostname(),
            os_user=client_os_user(),
            directory=self.model.workspace,
            kind="resume" if kind == "rewind" else kind,
            claude_session_id=None if kind == "new" else claude_id,
            fork_before_turn=before_turn if kind == "rewind" else None,
            prompt=prompt.strip() or None,
            model=self.model.model_name or None,
            effort=self.model.effort or None,
            project=self.model.project or None,
            label="calu attach",
        )

        def ask(problem: str = "") -> None:
            """Ask for the password if one is needed, then file the request.

            Args:
                problem: What was wrong with the password given before, or "".
            """

            async def file(password: str | None) -> None:
                """File the request and switch, or say why not.

                Args:
                    password: The credential's password, or None if it has none.
                """
                self.flash("asked calu serve for the session …")
                try:
                    session_id = await self.admin.request_session(wanted, password)
                except PasswordNeeded as error:
                    ask(str(error))
                    return
                except AdminFailed as error:
                    self.flash(f"no session started: {error}", error=True)
                    return
                self.switch_to = session_id
                self.exit()

            def answered(password: str | None) -> None:
                """Go on with the password; without one nothing is asked for.

                Args:
                    password: What the user typed, or None.
                """
                if password is None:
                    self.flash("no session started: no password given", error=True)
                else:
                    self._spawn(file(password))

            if self.admin.needs_password():
                self.push_screen(
                    PasswordScreen("It asks calu serve for a session.", self.palette, problem),
                    answered,
                )
            else:
                self._spawn(file(None))

        ask()

    def _cmd_shutdown(self, rest: str) -> None:
        """Shut down calu after a typed confirmation (`/shutdown`, or `/shutdown confirm`).

        Args:
            rest: `confirm` shuts down at once; empty asks to type the word `shutdown`.
        """
        if rest == "confirm":
            self._request(self.actions.shutdown(), "calu shuts down")
            return

        def answered(confirmed: bool | None) -> None:
            """Shut down if the word was typed.

            Args:
                confirmed: The answer of the confirmation screen.
            """
            if confirmed:
                self._request(self.actions.shutdown(), "calu shuts down")

        self.push_screen(
            ConfirmScreen(
                "Shut down calu?",
                [
                    "this calu session ends, and with it Claude's session; a `calu serve` "
                    "that runs it keeps running, with its other sessions",
                    "the running turn, its tool calls, background tasks and subagents end",
                    "steps that wait for a decision are cancelled",
                    "afterwards: `calu start` (with calu serve) or `calu run` in the project "
                    "directory; `--resume` with the Claude session id of /state continues "
                    "this conversation",
                ],
                self.palette,
                typed="shutdown",
            ),
            answered,
        )

    def _cmd_model(self, rest: str) -> None:
        """Change the model, or list the models to choose from (`/model [name]`).

            session runs, it can change the model   the model changes from Claude's next step
            session runs, it cannot                 stop and resume with it, after a yes
            session stopped                         the model is set for the start (Enter)

        Args:
            rest: An alias or a model id; empty opens the list.
        """
        running = self.model.state not in {"stopped", "failed"}
        live = self.capabilities.has("live_model_change")
        if not rest:
            how = (
                "applies from Claude's next step"
                if running and live
                else "stops and resumes the session with it, after a confirmation"
                if running
                else "used by the start (enter)"
            )
            now = self.next_model or self.model.model_name or "default"
            entries = [
                (
                    f"{name}{'  (now)' if name == now else ''}",
                    partial(self.run_command, "model", name),
                    how,
                )
                for name in MODELS
            ]
            self.search_commands(entries, placeholder="model… (/model <id> takes any model id)")
            return
        if running and live:
            self._request(self.actions.set_model(rest))
        elif running:
            self.next_model = rest
            self.run_command("restart")
        else:
            self.next_model = rest
            self.flash(f"model {rest} is set for the start: enter starts the session")

    def _cmd_effort(self, rest: str) -> None:
        """Choose the effort (`/effort [level]`).

        A session takes its effort when it starts. For a stopped session the choice is used
        by the start; for a running one the client offers to stop and resume the conversation
        with it, and keeps the choice for the next start if the user declines.

        Args:
            rest: One of `EFFORTS`; empty opens the list.
        """
        running = self.model.state not in {"stopped", "failed"}
        if not rest:
            how = (
                "stops and resumes the session with it, after a confirmation"
                if running
                else "used by the start (enter)"
            )
            now = self.next_effort or self.model.effort or "default"
            entries = [
                (
                    f"{name}{'  (now)' if name == now else ''}",
                    partial(self.run_command, "effort", name),
                    how,
                )
                for name in EFFORTS
            ]
            self.search_commands(entries, placeholder="effort…")
            return
        if rest not in EFFORTS:
            self.flash(f"effort is one of: {', '.join(EFFORTS)}", error=True)
            return
        self.next_effort = rest
        if running:
            self.run_command("restart")
        else:
            self.flash(f"effort {rest} is set for the start: enter starts the session")

    def _cmd_restart(self, rest: str) -> None:
        """Stop the session and resume its conversation (`/restart [model] [effort]`).

        This is how a running session gets another effort (and another model where it cannot
        change the model while it runs). The client lists what the stop ends and asks for a
        yes first. A stopped session is started without a question.

        Args:
            rest: A model, an effort, or both, in any order; empty uses what `/model` and
                `/effort` chose.
        """
        for word in rest.split():
            if word in EFFORTS:
                self.next_effort = word
            else:
                self.next_model = word
        model, effort = self.next_model, self.next_effort
        resume = self.model.claude_session_id
        if self.model.state in {"stopped", "failed"}:
            self._spawn(self._restart(resume, model, effort))
            return
        chosen = f"{model or self.model.model_name or 'default'} / " + (
            effort or self.model.effort or "default"
        )

        def answered(confirmed: bool | None) -> None:
            """Restart after a yes; keep the choice for the next start after a no.

            Args:
                confirmed: The answer of the confirmation screen.
            """
            if confirmed:
                self._spawn(self._restart(resume, model, effort))
            else:
                self.flash(f"not restarted; {chosen} stays chosen for the next start")

        self.push_screen(
            ConfirmScreen(
                f"Stop the session and resume this conversation with {chosen}?",
                [
                    "the running turn ends; tool calls that run now are interrupted",
                    "background tasks and subagents of this session are lost",
                    "messages in the queue that Claude has not read are lost",
                    "steps that wait for a decision are cancelled",
                    "the conversation itself is kept: Claude resumes it"
                    if resume
                    else "the session has no conversation yet: a new one starts",
                ],
                self.palette,
            ),
            answered,
        )

    async def _restart(
        self, resume: str | None, model: str | None, effort: str | None, reload: bool = False
    ) -> None:
        """Stop if needed, start, and show the result.

        After a failed start the chosen model and effort stay, so that Enter on the start
        card tries again with them.

        Args:
            resume: The Claude session id to resume; None starts a new conversation.
            model: The model for the start; None keeps the setting.
            effort: The effort for the start; None keeps the setting.
            reload: The start shows another conversation: forget the transcript and load the
                stored history of the new one.
        """
        outcome = await self.actions.restart(resume, model, effort)
        if outcome.ok:
            self.next_model = self.next_effort = None
            if reload:
                self.link.reload()
        self.report(outcome)
        self.render_all()

    def _resume(self, claude_session_id: str) -> None:
        """Resume another stored conversation, after a yes if a session runs.

        Args:
            claude_session_id: The Claude session id of the conversation.
        """
        if self.model.state in {"stopped", "failed"}:
            self._spawn(
                self._restart(claude_session_id, self.next_model, self.next_effort, reload=True)
            )
            return

        def answered(confirmed: bool | None) -> None:
            """Stop and resume after a yes.

            Args:
                confirmed: The answer of the confirmation screen.
            """
            if confirmed:
                self._spawn(
                    self._restart(claude_session_id, self.next_model, self.next_effort, reload=True)
                )

        self.push_screen(
            ConfirmScreen(
                f"Stop this session and resume the conversation {claude_session_id[:8]}?",
                [
                    "the running turn ends; tool calls that run now are interrupted",
                    "background tasks and subagents of this session are lost",
                    "messages in the queue that Claude has not read are lost",
                    "the conversation shown now stays stored and can be resumed later",
                ],
                self.palette,
            ),
            answered,
        )

    def _cmd_level(self, rest: str) -> None:
        """Set the supervision level, or list the levels (`/level [name]`).

        Args:
            rest: The id or a part of the name of a ladder mode; empty opens the list.
        """
        if not rest:
            entries = [
                (mode.name, partial(self.run_command, "level", mode.id), mode.description)
                for mode in LADDER
            ]
            self.search_commands(entries, placeholder="supervision level…")
            return
        wanted = rest.lower()
        mode = next((m for m in LADDER if wanted == m.id or wanted in m.name.lower()), None)
        if mode is None:
            self.flash("levels: " + ", ".join(f"{m.id} ({m.name})" for m in LADDER), error=True)
            return
        self._request(self.actions.set_level(mode.id), f"supervision level: {mode.name}")

    def _cmd_mode(self, rest: str) -> None:
        """Switch Claude Code's permission mode, or list the modes (`/mode [mode]`).

        Args:
            rest: A mode, or the start of one; empty opens the list.
        """
        if not rest:
            current = self.model.permission_mode
            entries = [
                (
                    mode + (" (now)" if mode == current else ""),
                    partial(self.run_command, "mode", mode),
                    PERMISSION_NAMES[mode][1],
                )
                for mode in SWITCHABLE_PERMISSION_MODES
            ]
            self.search_commands(entries, placeholder="permission mode…")
            return
        found = argument_completions(f"/mode {rest.strip()}")
        exact = [mode for mode in found if mode.lower() == rest.strip().lower()]
        chosen = exact or found
        if len(chosen) != 1:
            # An unknown mode goes to the session, which says why it refuses it.
            chosen = [rest.strip()]
        self._request(self.actions.set_permission_mode(chosen[0]), "")

    def _page(
        self,
        title: str,
        body: Any,
        keys: dict[str, tuple[str, Callable[[], None]]] | None = None,
        build: Callable[[str], list[Text]] | None = None,
    ) -> TextScreen:
        """Open a full-screen page of text.

        Args:
            title: The title.
            body: Lines or a Rich renderable.
            keys: Keys of this page: key -> `(what it does, the function)`.
            build: Returns the body for a filter text; `/` on the page then filters.

        Returns:
            The screen, so that its body can be replaced when a request answers.
        """
        screen = TextScreen(title, body, keys=keys, build=build)
        self.push_screen(screen)
        return screen

    def _read_page(
        self,
        title: str,
        method: str,
        shape: Callable[[Any], Any],
        params: dict[str, Any] | None = None,
    ) -> None:
        """Open a page and fill it with the result of a request that only reads.

        Args:
            title: The title of the page.
            method: The request method.
            shape: Turns the result into the page's body.
            params: The request params.
        """
        screen = self._page(title, [Text("asking the session…", self.palette.muted)])

        async def load() -> None:
            """Send the request and show its result or the refusal."""
            outcome = await self.actions.read(method, params)
            if not screen.is_attached:
                return
            if outcome.ok:
                screen.set_body(shape(outcome.data))
            else:
                screen.set_body([Text(outcome.message, self.palette.red)])

        screen.reload = lambda: self._spawn(load())
        self._spawn(load())

    def _cmd_usage(self, rest: str) -> None:
        """Open the usage panel: limits, Claude Code's `/usage`, cost and context fill.

        The panel asks `usage.panel` (agent/records/PLAN.md D248), which reads Claude Code's
        `/usage` without a turn. A session that does not know that request gets the page of
        `usage.get` instead: cost, context fill and limits as the side panel shows them.

        Args:
            rest: Ignored.
        """
        title = "Usage: limits, Claude Code's /usage, cost, context"
        screen = self._page(title, [Text("asking the session…", self.palette.muted)])

        def older(data: Any) -> list[Text]:
            """Load a `usage.get` result into the model and return the SESSION figures.

            The whole supervision panel is drawn, and only the lines after its SESSION
            heading are kept. The needs-you, agents, queue, held drafts and honesty
            sections are built and then dropped.

            Args:
                data: The result of `usage.get`.

            Returns:
                The lines of the page, from below the SESSION heading.
            """
            if isinstance(data, dict):
                self.model.set_usage(data)
            lines, _ = render.panel_lines(
                self.model, self.view(min(70, self.size.width - 6)), self.capabilities
            )
            start = next(i for i, line in enumerate(lines) if line.plain.startswith("SESSION"))
            return lines[start + 1 :]

        async def load() -> None:
            """Ask the session and show the panel, or the refusal."""
            outcome = await self.actions.read("usage.panel")
            if outcome.unsupported:
                outcome = await self.actions.read("usage.get")
                body = older(outcome.data) if outcome.ok else None
            else:
                body = None
                if outcome.ok:
                    try:
                        result = UsagePanelResult.model_validate(outcome.data)
                    except ValidationError as error:
                        outcome = Outcome(False, f"the session's answer does not fit: {error}")
                    else:
                        self.model.set_usage(
                            {
                                "context": outcome.data.get("context"),
                                "rate_limits": outcome.data.get("limits") or [],
                                "cost_usd": outcome.data.get("cost_usd"),
                            }
                        )
                        body = render.usage_panel_lines(
                            result,
                            self.palette,
                            min(90, self.size.width - 6),
                            datetime.now(UTC),
                        )
            if not screen.is_attached:
                return
            if body is not None:
                screen.set_body(body)
            else:
                screen.set_body([Text(outcome.message, self.palette.red)])

        screen.reload = lambda: self._spawn(load())
        self._spawn(load())

    def _cmd_state(self, rest: str) -> None:
        """Show the session's state on a page.

        Args:
            rest: Ignored.
        """
        model = self.model
        rows = [
            ("state", render.STATE_WORDS.get(model.state, model.state)),
            ("project", model.project or ""),
            ("directory", model.workspace),
            ("model / effort", f"{model.model_name or 'default'} / {model.effort or 'default'}"),
            ("supervision level", model.level()),
            ("permission mode", model.permission_mode or "not known yet"),
            ("Claude session", model.claude_session_id or "none yet"),
            ("calu session", model.calu_session_id or "none yet"),
            ("open decisions", str(len(model.decisions))),
            ("queued messages", str(len(model.queue))),
            (
                "agents",
                ", ".join(f"{a.label} ({model.activity_of(a)})" for a in model.agents.values()),
            ),
            ("honesty", f"{model.honesty_mode}, {len(model.marks)} open marks"),
            ("connection", model.connection.status),
        ]
        body = [
            Text.assemble((f"{name:<20}", self.palette.muted), (value, self.palette.fg))
            for name, value in rows
        ]
        missing = self.capabilities.missing()
        if missing:
            body += [Text(""), Text("Not offered by this session:", f"bold {self.palette.fg}")]
            body += [
                Text(f"  {entry.title}: {entry.reason}", self.palette.muted) for entry in missing
            ]
        self._page("Session state", body)

    def _cmd_context(self, rest: str) -> None:
        """Show the conversation as the checkers see it.

        Args:
            rest: Ignored.
        """

        def shape(data: Any) -> Markdown:
            """Render the checker context as Markdown.

            Args:
                data: The result of `context.get`.

            Returns:
                The chat summary and the recent turns.
            """
            summary = str(data.get("chat_summary") or "").strip() or "_empty_"
            recent = str(data.get("recent") or "").strip() or "_empty_"
            return Markdown(
                f"## Chat summary (the older turns, folded)\n\n{summary}\n\n"
                f"## Recent turns\n\n{recent}"
            )

        self._read_page(
            "The conversation as the checkers see it (calu sends nothing to Claude here)",
            "context.get",
            shape,
        )

    def _cmd_checkers(self, rest: str) -> None:
        """Open the checkers screen: their instructions, to read and to edit (`/checkers`).

        The list comes from the session (`checkers.get`). Saving an edit uses the `admin`
        credential of this machine (`self.admin`), never the session.

        Args:
            rest: Ignored.
        """

        async def load() -> tuple[list[dict[str, Any]], str]:
            """Ask the session for its checkers.

            Returns:
                `(checkers, "")`, or `([], the refusal)`.
            """
            outcome = await self.actions.read("checkers.get")
            if not outcome.ok:
                return [], outcome.message
            return [dict(entry) for entry in (outcome.data or {}).get("checkers") or []], ""

        self.push_screen(CheckersScreen(load, self.admin, self.palette))

    # ------------------------------------------------------------------ honesty

    def _cmd_honesty(self, rest: str) -> None:
        """Show the honesty state, or change the mode (`/honesty [off | track | enforce]`).

        Without an argument a page shows the mode, the baseline, the marked code, the
        unreviewed files and whether a review is required or running. With a mode the
        setting `honesty.mode` is stored with this machine's `user` login, after a
        confirmation when the new mode enforces less; the session announces the mode it
        then uses. Without the credential the command that does the same is shown.

        Args:
            rest: Empty, or the mode.
        """
        wanted = rest.strip().lower()
        if not wanted:
            self._honesty_page = self._page(
                "Code honesty",
                render.honesty_page(self.model, self.view()),
                keys={
                    "t": ("trust HEAD", partial(self.run_command, "trust")),
                    "r": ("review now", partial(self.run_command, "honesty_review")),
                    "x": ("clear a mark", self._pick_mark),
                    "m": ("mode", self._pick_mode),
                },
            )
            return
        if wanted not in MODES:
            self.flash(f"usage: /honesty [{' | '.join(MODES)}]", error=True)
            return
        if wanted == self.model.honesty_mode:
            self.flash(f"honesty.mode is {wanted} already")
            return
        problem = self.admin.problem()
        if problem is not None:
            self.flash(
                f"not changed here; use: calu config set honesty.mode {wanted} · {problem}",
                error=True,
            )
            return

        def store(problem: str = "") -> None:
            """Ask for the password if one is needed, then store the mode.

            Args:
                problem: What was wrong with the password given before, or "".
            """

            async def write(password: str | None) -> None:
                """Store the mode and say where, or why it was not stored.

                Args:
                    password: The credential's password, or None if it has none.
                """
                try:
                    saved = await self.admin.set_honesty_mode(wanted, self.model.project, password)
                except PasswordNeeded as error:
                    store(str(error))
                    return
                except AdminFailed as error:
                    self.flash(f"honesty.mode not changed: {error}", error=True)
                    return
                with anyio.move_on_after(MODE_ANNOUNCE_S if self.live else 0.2):
                    while self.model.honesty_mode != saved.mode:
                        await self._honesty_changed.wait()
                if self.model.honesty_mode == saved.mode:
                    self.flash(
                        f"honesty.mode is now {saved.mode} ({saved.scope} setting) · the "
                        "session announced it"
                    )
                else:
                    self.flash(
                        f"stored honesty.mode = {saved.mode} ({saved.scope} setting) in the "
                        "database of this machine's calu login, but the attached "
                        f"session still reports {self.model.honesty_mode}: it uses another "
                        "database, or has not read the change",
                        error=True,
                    )

            def answered(password: str | None) -> None:
                """Go on with the password; without one nothing is changed.

                Args:
                    password: What the user typed, or None.
                """
                if password is None:
                    self.flash("honesty.mode not changed: no password given", error=True)
                else:
                    self._spawn(write(password))

            if self.admin.needs_password():
                self.push_screen(
                    PasswordScreen(f"It sets honesty.mode to {wanted}.", self.palette, problem),
                    answered,
                )
            else:
                self._spawn(write(None))

        if not weakens(self.model.honesty_mode, wanted):
            store()
            return
        loses = {
            "track": [
                "code that is marked or unreviewed may run and be committed again",
                "marks and unreviewed files are still recorded and shown",
            ],
            "off": [
                "no marks are recorded and nothing is blocked because of them",
                "commits are no longer certified by the session",
            ],
        }[wanted]

        def confirmed(yes: bool | None) -> None:
            """Store the weaker mode after a yes.

            Args:
                yes: The answer of the confirmation.
            """
            if yes:
                store()
            else:
                self.flash(f"honesty.mode stays {self.model.honesty_mode}")

        self.push_screen(
            ConfirmScreen(
                f"Change honesty.mode from {self.model.honesty_mode} to {wanted}?",
                loses,
                self.palette,
            ),
            confirmed,
        )

    def _cmd_trust(self, rest: str) -> None:
        """Certify a commit as honest after a yes (`/trust [worktree] [commit or branch]`).

            /trust                  HEAD of the main checkout
            /trust REV              REV resolved in the main checkout
            /trust WORKTREE REV     REV resolved in that worktree (D252; Tab completes the
                                    worktree names the session sent)

        The question (a confirmation box) names the commit: its short id and subject line if
        the checkout is on this machine, else the name as typed (HEAD without one), and the
        worktree. Only `y` certifies; `n`, Enter and Escape do not. The answer names the
        checkout the session used.

        Args:
            rest: The arguments: none, a commit id or branch name, or a worktree name and one.
        """
        words = rest.split()
        if len(words) > 2:
            self.flash("usage: /trust [worktree] [commit or branch]", error=True)
            return
        checkout, rev = (words[0], words[1]) if len(words) == 2 else ("", "".join(words))
        place = worktree_directory(self.model.workspace, checkout)
        named = self.describe_commit(place, rev or "HEAD") or (rev or "HEAD")
        if checkout and checkout != ".":
            named = f"{named} in worktree {checkout}"

        def certify() -> None:
            """Send the certification and report what the session recorded."""

            async def run() -> None:
                """Await the request and show the trusted commit or the refusal."""
                outcome = await self.actions.trust(rev, checkout)
                if outcome.ok:
                    data = outcome.data or {}
                    commit = str(data.get("commit_id") or "")[:10]
                    where = checkout_name(str(data.get("checkout") or "."))
                    self.flash(f"trusted: {commit or named} ({where}) is certified as honest")
                else:
                    self.flash(f"/trust: {outcome.message}", error=True)
                self.render_all()

            self._spawn(run())

        def answered(yes: bool | None) -> None:
            """Certify after a yes; say that nothing happened otherwise.

            Args:
                yes: The answer of the confirmation.
            """
            if yes:
                certify()
            else:
                self.flash("nothing was certified")

        self.push_screen(
            ConfirmScreen(
                "Certify this commit as honest?",
                [named, "calu then counts its code as reviewed and takes it as the baseline"],
                self.palette,
                yes="certifies",
                no="does not",
            ),
            answered,
        )

    def _cmd_trust_file(self, rest: str) -> None:
        """Certify the present content of one file as honest after a yes (`/trust-file <path>`).

        Args:
            rest: The path, relative to the project directory or absolute.
        """
        path = rest.strip()
        if not path:
            self.flash("usage: /trust-file <path>", error=True)
            return

        def answered(yes: bool | None) -> None:
            """Certify after a yes; say that nothing happened otherwise.

            Args:
                yes: The answer of the confirmation.
            """
            if yes:
                self._request(
                    self.actions.trust_file(path), f"trusted: the content of {path} is certified"
                )
            else:
                self.flash("nothing was certified")

        self.push_screen(
            ConfirmScreen(
                "Certify the present content of this file as honest?",
                [path, "calu then counts the file as reviewed while its content stays the same"],
                self.palette,
                yes="certifies",
                no="does not",
            ),
            answered,
        )

    def _pick_mark(self) -> None:
        """Choose an open honesty mark to clear (`x` on the honesty page), after a yes."""
        marks = self.model.marks
        if not marks:
            self.flash("no mark is open")
            return

        def ask(mark_id: int, spot: str) -> None:
            """Ask whether to clear one mark.

            Args:
                mark_id: The id of the mark.
                spot: Where it is, for the question.
            """

            def answered(yes: bool | None) -> None:
                """Clear the mark after a yes.

                Args:
                    yes: The answer of the confirmation.
                """
                if yes:
                    self.run_command("clear_mark", str(mark_id))

            self.push_screen(
                ConfirmScreen(
                    f"Clear the honesty mark #{mark_id}?",
                    [spot, "the code is then no longer marked; a later check may mark it again"],
                    self.palette,
                    yes="clears it",
                    no="keeps it",
                ),
                answered,
            )

        def spot_of(mark: Any) -> str:
            """Say where a mark is.

            Args:
                mark: The mark.

            Returns:
                `path:symbol`, or the path.
            """
            return f"{mark.path}:{mark.symbol}" if mark.symbol else str(mark.path)

        if len(marks) == 1:
            ask(marks[0].id, spot_of(marks[0]))
            return
        self.search_commands(
            [
                (f"#{mark.id}  {spot_of(mark)}", partial(ask, mark.id, spot_of(mark)), mark.reason)
                for mark in marks
            ],
            placeholder="clear which mark…",
        )

    def _pick_mode(self) -> None:
        """Choose the honesty mode from a list (`m` on the honesty page)."""
        about = {
            "off": "nothing is recorded or blocked",
            "track": "marks and unreviewed files are recorded; nothing is blocked",
            "enforce-commit": "marked or unreviewed code runs, and is not committed",
            "enforce": "marked or unreviewed code does not run and is not committed",
        }
        self.search_commands(
            [
                (
                    f"{mode}{'  (now)' if mode == self.model.honesty_mode else ''}",
                    partial(self.run_command, "honesty", mode),
                    about[mode],
                )
                for mode in MODES
            ],
            placeholder="honesty mode…",
        )

    def _cmd_honesty_review(self, rest: str) -> None:
        """Ask calu to review the unreviewed files now (`/honesty-review`).

        The composer's header says at once that the review was asked for and, when the
        session answers, whether a review ran and what it could not judge. The effect on the
        state arrives with the session's events.

        Args:
            rest: Ignored.
        """
        self.flash("the honesty review was asked for")

        async def run() -> None:
            """Await the review, which can take minutes, and say how it ended."""
            outcome = await self.actions.honesty_review()
            answer = outcome.data if isinstance(outcome.data, dict) else {}
            problem = str(answer.get("problem") or "")
            if not outcome.ok:
                self.report(outcome)
            elif not answer.get("ran"):
                self.flash(f"no honesty review ran: {problem or 'no reason given'}", error=True)
            elif problem:
                self.flash(f"the honesty review ran: {problem}", error=True)
            else:
                self.flash("the honesty review ran")
            self.render_all()

        self._spawn(run())

    # ------------------------------------------------------------------ git program

    def _run_program(self, argv: Sequence[str], cwd: str) -> int:
        """Hand the terminal to a program and take it back when the program ends.

        The client draws nothing and reads no key in the meantime, and it reads no events of
        the session either (`_launch` tells the connection so).

        While the program has the terminal, an interrupt from the keyboard (ctrl+c) goes to
        the whole foreground process group, this client included. The client ignores it for
        that time, so that ctrl+c ends or interrupts the program (a pager, `tig`) and not
        the client; the handler that was installed before is put back afterwards. The
        program itself starts with the default handling.

        A client that runs as root for a user starts the program as that user (`asuser.child`),
        with that user's home, and `gittool.local_bin()` (`~/.local/bin`, where gitui is
        installed) is put first on the program's search path. Any other client starts the
        program as itself, with its own search path.

        Args:
            argv: The command line.
            cwd: The directory the program starts in.

        Returns:
            The exit code of the program; 127 if it could not be started.

        Raises:
            textual.app.SuspendNotSupported: If this terminal driver cannot be suspended.
        """
        with self.suspend():
            try:
                previous: Any = signal.signal(signal.SIGINT, lambda *_: None)
            except ValueError:  # not the main thread: there is no handler to replace
                previous = None
            try:
                # A client that runs as root for a user starts its programs as that user,
                # with that user's home and `~/.local/bin` (where gitui is installed) on the
                # search path; any other client starts them as itself.
                started = asuser.child()
                if "env" in started:
                    found = started["env"].get("PATH", "/usr/local/bin:/usr/bin:/bin")
                    started["env"]["PATH"] = f"{gittool.local_bin()}{os.pathsep}{found}"
                return subprocess.call(list(argv), cwd=cwd, **started)
            except OSError:
                return 127
            finally:
                if previous is not None:
                    signal.signal(signal.SIGINT, previous)

    def _launch(self, argv: Sequence[str], what: str) -> int | None:
        """Run a program in the session's project directory and redraw afterwards.

        The connection is told before that the client stops reading (`Link.expect_drop`): if
        the session closes it meanwhile because its keepalive got no answer, the client
        attaches again afterwards and catches up on what it missed.

        Args:
            argv: The command line.
            what: The program's name for the message.

        Returns:
            The exit code, or None if the terminal could not be handed over.
        """
        self.link.expect_drop()
        try:
            code = self.run_program(argv, self.model.workspace)
        except SuspendNotSupported:
            self.flash(f"{what} needs a real terminal: this one cannot be handed over", error=True)
            return None
        finally:
            self.link.drop_over()
        self.refresh(layout=True)
        if code == 127:
            self.flash(f"{what} could not be started", error=True)
        return code

    def _cmd_git(self, rest: str) -> None:
        """Open the terminal git program in the session's project directory (`f4`, `/git`).

        The program is `CALU_GIT_TOOL`, `git_tool` of `tui.toml`, or gitui, the default. It
        is started as it is, whatever state the repository is in: what to show is the
        program's business. Without a program the client offers to install gitui, every
        time; the install command is run only after a yes and only if it needs no
        administrator rights, otherwise it is shown for the user to run. The client has no
        git viewer of its own and puts no git command in its place.

        Args:
            rest: Ignored.
        """
        problem = gittool.usable_directory(self.model.workspace)
        if problem is not None:
            self.flash(problem, error=True)
            return
        tool = gittool.choose(self.environ, self.options.git_tool, self.which)

        def run(chosen: gittool.GitTool) -> None:
            """Start the program and say that the client is back.

            Args:
                chosen: The program.
            """
            code = self._launch(chosen.argv, chosen.name)
            if code is not None and code != 127:
                self.flash(f"back from {chosen.name}")

        if isinstance(tool, gittool.GitTool):
            run(tool)
            return
        if not tool.offer_install:
            self.flash(f"f4: {tool.reason}", error=True)
            return
        plan = gittool.install_plan(self.which)
        lines = [
            "f4 opens a terminal git program in the project directory; gitui is the "
            "default: the working copy, staging, log and branches on one screen. Install "
            "it with:"
        ]
        footnote = "another program: CALU_GIT_TOOL or git_tool in tui.toml (f1 says more)"
        if not plan.runnable:
            footnote = (
                "calu runs no command with sudo: run it in a terminal of your own, then "
                f"press f4 again · {footnote}"
            )
        if plan.note:
            footnote = f"{plan.note}\n{footnote}"

        def answered(yes: bool | None) -> None:
            """Install after a yes, then open what is installed.

            Args:
                yes: The answer; always False for a command that is only shown.
            """
            if not (yes and plan.runnable):
                return
            code = self._launch(shlex.split(plan.command), plan.manager)
            if code is None:
                return
            if code != 0:
                self.flash(f"{plan.command} ended with exit code {code}", error=True)
                return
            again = gittool.choose(self.environ, self.options.git_tool, self.which)
            if isinstance(again, gittool.GitTool):
                run(again)
            else:
                self.flash(
                    f"the install ended without an error, but gitui is neither on the "
                    f"search path nor in {gittool.local_bin()}",
                    error=True,
                )

        self.push_screen(
            ConfirmScreen(
                "gitui is not installed",
                lines,
                self.palette,
                notice=not plan.runnable,
                command=plan.command,
                footnote=footnote,
                yes="runs it now in this terminal",
                no="closes",
            ),
            answered,
        )

    def _cmd_sessions(self, rest: str) -> None:
        """List the stored sessions of this project and resume the chosen one (`/sessions`).

        Args:
            rest: Ignored.
        """

        async def load() -> None:
            """Ask for the list and open the picker."""
            outcome = await self.actions.read("session.list", {"limit": STORED_SESSIONS})
            if not outcome.ok:
                self.flash(outcome.message, error=True)
                return
            listed = (outcome.data or {}).get("sessions") or []
            entries = []
            for entry in listed:
                claude_id = entry.get("claude_session_id")
                if not claude_id:
                    continue
                current = " (shown now)" if claude_id == self.model.claude_session_id else ""
                if not current and not str(entry.get("first_input") or "").strip():
                    continue  # nothing was said in it: there is nothing to continue
                title = render.cut(
                    " ".join(str(entry.get("first_input") or "no input yet").split()), 70
                )
                when = str(entry.get("started_at") or "")[:16].replace("T", " ")
                entries.append(
                    (
                        f"{when}  {title}",
                        partial(self._resume, claude_id),
                        f"{entry.get('state')} · {claude_id}{current}",
                    )
                )
            if not entries:
                self.flash("no stored session of this project can be resumed")
                return
            self.search_commands(entries, placeholder="resume a stored conversation…")

        self._spawn(load())

    def _cmd_history(self, rest: str) -> None:
        """Show the stored turns and steps of a session (`/history [id]`).

        Args:
            rest: A Claude session id; empty is the running session.
        """

        def shape(data: Any) -> list[Text]:
            """Render the stored turns and steps (`render.history_lines`).

            Args:
                data: The result of `session.history`.

            Returns:
                The chat summary, then each turn's input as a heading with its steps.
            """
            return render.history_lines(data, self.size.width - 6, self.palette)

        params = {"claude_session_id": rest} if rest else {}
        self._read_page(
            "Stored history (as recorded in the database)", "session.history", shape, params
        )

    def _cmd_log(self, rest: str) -> None:
        """Show the log lines of the session and of this client.

        Args:
            rest: Ignored.
        """
        styles = {"warning": self.palette.orange, "error": self.palette.red}
        body = [
            Text(f"[{entry.level}] {entry.message}", styles.get(entry.level, self.palette.muted))
            for entry in self.model.logs
        ]
        self._page("Log", body or [Text("no log lines yet", self.palette.muted)])

    def _with_user_login(
        self,
        what: str,
        work: Callable[[str | None], Coroutine[Any, Any, None]],
        command: str,
        problem: str = "",
    ) -> None:
        """Run a change with the user login, asking for the password where it is needed.

        `work` gets the password (None if the credential has none) and shows its own result.
        A missing or wrong password asks again; any other failure is shown in the header.

        Args:
            what: What the change does, for the password dialog and the failure line.
            work: `async (password) -> None`; raises `PasswordNeeded` or `AdminFailed`.
            command: The terminal command that does the same, shown where this machine has
                no calu login.
            problem: What was wrong with the password given before, or "".
        """
        missing = self.admin.problem()
        if missing is not None:
            self.flash(f"not done here; use: {command} · {missing}", error=True)
            return

        async def run(password: str | None) -> None:
            """Run `work`, and report a failure.

            Args:
                password: The password, or None.
            """
            try:
                await work(password)
            except PasswordNeeded as error:
                self._with_user_login(what, work, command, str(error))
            except AdminFailed as error:
                self.flash(f"{what}: {error}", error=True)

        def answered(password: str | None) -> None:
            """Go on with the typed password; without one nothing is done.

            Args:
                password: What the user typed, or None.
            """
            if password is None:
                self.flash(f"{what}: no password given, nothing done", error=True)
            else:
                self._spawn(run(password))

        if self.admin.needs_password():
            self.push_screen(PasswordScreen(f"{what}.", self.palette, problem), answered)
        else:
            self._spawn(run(None))

    def _cmd_rule(self, rest: str) -> None:
        """Add a temporary rule for the checkers (`/rule [3d] [--project | --global] text`).

        The rule is stored with the user login, never through the session, and never sent
        to Claude. It applies to this session unless `--project` or `--global` is given.

        Args:
            rest: The duration, the scope and the text.
        """
        if not rest.strip():
            self.flash("usage: /rule [3d] [--project | --global] text", error=True)
            return

        async def work(password: str | None) -> None:
            """Store the rule and say what was stored.

            Args:
                password: The password, or None.
            """
            line = await self.admin.add_temporary_rule(rest, self.model.calu_session_id, password)
            self.flash(f"temporary rule added: {line}")

        self._with_user_login("Add a temporary rule", work, f"calu rule add {rest}")

    def _cmd_rules(self, rest: str) -> None:
        """List the temporary rules that count now on a page (`/rules`).

        Args:
            rest: Ignored.
        """

        async def work(password: str | None) -> None:
            """Read the rules and open the page.

            Args:
                password: The password, or None.
            """
            rules = await self.admin.temporary_rules(self.model.calu_session_id, password)
            mine = [line for line, applies in rules if applies]
            others = [line for line, applies in rules if not applies]
            lines = [Text("No temporary rules are active.")] if not rules else []
            if mine:
                lines += [Text("Temporary rules that apply to this session", "bold")]
                lines += [Text(line) for line in mine] + [Text("")]
            if others:
                lines += [Text("Temporary rules of other sessions and projects", "bold")]
                lines += [Text(line) for line in others] + [Text("")]
            lines.append(Text("/rule-remove <id> removes one; /rule adds one.", "dim"))
            self._page("Temporary rules", lines)

        self._with_user_login("List the temporary rules", work, "calu rule list")

    def _cmd_rule_remove(self, rest: str) -> None:
        """End a temporary rule before it expires (`/rule-remove <id>`).

        Args:
            rest: The rule's number, with or without "#".
        """
        number = rest.strip().lstrip("#")
        if not number.isdigit() or int(number) < 1:
            self.flash("usage: /rule-remove <id> · /rules lists them", error=True)
            return

        async def work(password: str | None) -> None:
            """Remove the rule and say which one.

            Args:
                password: The password, or None.
            """
            line = await self.admin.remove_temporary_rule(
                int(number), self.model.calu_session_id, password
            )
            self.flash(f"temporary rule removed: {line}")

        self._with_user_login("Remove a temporary rule", work, f"calu rule remove {number}")

    def _cmd_clear_mark(self, rest: str) -> None:
        """Clear an honesty mark (`/clear-mark <id>`).

        Args:
            rest: The id of the mark.
        """
        if not rest.isdigit():
            marks = (
                ", ".join(f"{mark.id} ({mark.path})" for mark in self.model.marks) or "none open"
            )
            self.flash(f"usage: /clear-mark <id> · open marks: {marks}", error=True)
        else:
            self._request(self.actions.clear_mark(int(rest)), f"mark {rest} cleared")

    def _cmd_follow(self, rest: str) -> None:
        """Jump to the end of the transcript.

        Args:
            rest: Ignored.
        """
        self.transcript.follow()

    def _cmd_focus_transcript(self, rest: str) -> None:
        """Move the focus into the transcript.

        Args:
            rest: Ignored.
        """
        self.transcript.focus()

    def _cmd_thinking(self, rest: str) -> None:
        """Show thinking in full or as one line per block; the choice is stored.

        Args:
            rest: Ignored.
        """
        if not self.model.saw_thinking:
            self.flash("this session has sent no thinking (claude.thinking_display)")
        self.transcript.toggle_thinking()
        self._store("thinking", self.transcript.thinking_open)

    def _cmd_panel(self, rest: str) -> None:
        """Move into the side panel, or back (`f2`); on a narrow screen this opens and closes it.

        In the panel `j`/`k` move over its entries and Enter opens one; Escape returns.

        Args:
            rest: Ignored.
        """
        panel = self.query_one("#panel-lines", PanelList)
        if self.side_open:
            self.side_open = False
            self.mode = "chat"
        if self.size.width >= WIDE:
            if panel.has_focus:
                self.composer.focus()
            else:
                panel.focus()
        else:
            self.panel_open = not self.panel_open
            if self.panel_open:
                self.call_after_refresh(panel.focus)
            else:
                self.composer.focus()
        self._breakpoints()

    def _cursor_block(self) -> Block | None:
        """Return the block under the transcript's cursor while the transcript has the focus.

        Returns:
            The block, or None.
        """
        transcript = self.transcript
        if transcript.cursor is not None and transcript.has_focus:
            return self.model.block(transcript.cursor)
        return None

    def _last(self, wanted: Callable[[Block], bool]) -> Block | None:
        """Find the newest block of the shown tab that fits.

        Args:
            wanted: Tells whether a block fits.

        Returns:
            The block, or None.
        """
        blocks = self.model.blocks_of(self.model.selected_tab)
        return next((block for block in reversed(blocks) if wanted(block)), None)

    def _step_with_diffs(self) -> StepBlock | None:
        """Find the step whose diff a command means.

        Returns:
            The step under the transcript's cursor if it changed a file, else the newest step
            of the shown tab that did; None if there is none.
        """
        block = self._cursor_block()
        if isinstance(block, StepBlock) and block.diffs:
            return block
        found = self._last(lambda b: isinstance(b, StepBlock) and bool(b.diffs))
        return found if isinstance(found, StepBlock) else None

    def _cmd_copy(self, rest: str) -> None:
        """Copy to the clipboard (`/copy [answer | block | command | result | diff]`).

        Args:
            rest: What to copy. Empty: the block under the transcript's cursor, or Claude's
                last text. `answer`: Claude's last text. `command`, `result`: of the step
                under the cursor, or of the last step. `diff`: the unified diff of that step.
        """
        what = rest.strip().lower()
        cursor = self._cursor_block()
        step = cursor if isinstance(cursor, StepBlock) else None
        if step is None:
            last = self._last(lambda b: isinstance(b, StepBlock))
            step = last if isinstance(last, StepBlock) else None
        text = ""
        if what in {"", "block"} and cursor is not None:
            text = render.block_plain(cursor)
        elif what in {"", "answer", "block"}:
            answer = self._last(lambda b: isinstance(b, TextBlock))
            text = render.block_plain(answer) if answer is not None else ""
        elif what == "command" and step is not None:
            command = step.input.get("command") or step.input.get("file_path")
            text = str(command or render.block_plain(step))
        elif what == "result" and step is not None:
            text = step.result or ""
        elif what == "diff":
            changed = self._step_with_diffs()
            if changed is not None:
                text = "\n".join(
                    unified_text(diff.path, diff.before, diff.after) for diff in changed.diffs
                )
        elif what not in {"command", "result"}:
            self.flash("usage: /copy [answer | block | command | result | diff]", error=True)
            return
        if not text:
            self.flash("nothing to copy yet")
            return
        self.copy_to_clipboard(text)
        self.flash("copied (needs a terminal that accepts OSC 52; shift+drag selects natively)")

    def _cmd_diff(self, rest: str) -> None:
        """Open the full-screen diff of a step (`D` in the transcript, `/diff`).

        Args:
            rest: Ignored. The step is the one under the transcript's cursor, else the open
                decision's step if it is an edit, else the newest step that changed a file.
        """
        cursor = self._cursor_block()
        step = cursor if isinstance(cursor, StepBlock) and cursor.diffs else None
        diffs = step.diffs if step is not None else []
        title = render.step_title(step) if step is not None else ""
        decision = self.current_decision()
        if not diffs and decision is not None:
            diffs = proposed_diffs(decision, self.model, {})
            title = decision.tool_name
        if not diffs:
            step = self._step_with_diffs()
            if step is not None:
                diffs, title = step.diffs, render.step_title(step)
        if not diffs:
            self.flash("no step of this tab has changed a file yet")
            return
        self.push_screen(DiffScreen(diffs, title))

    def _cmd_search(self, rest: str) -> None:
        """Search the transcript as the text is typed (`ctrl+f`, `/` in the transcript).

        Args:
            rest: A text to start the search with.
        """
        self.mode = "search"
        self.composer.set_text(rest)
        self.composer.focus()
        self.transcript.search(rest)

    def _cmd_export(self, rest: str) -> None:
        """Write the shown tab's transcript to a Markdown file (`/export [file]`).

        Args:
            rest: The file; empty writes `calu-transcript-<date>-<time>.md` in the directory
                the client was started in. An existing file is not overwritten.
        """
        name = rest.strip() or f"calu-transcript-{time.strftime('%Y%m%d-%H%M%S')}.md"
        path = Path(name).expanduser()
        text = transcript_markdown(self.model, self.model.selected_tab)
        try:
            with path.open("x", encoding="utf-8") as file:
                file.write(text)
        except FileExistsError:
            self.flash(f"{path} exists already: /export <other file>", error=True)
        except OSError as error:
            self.flash(f"not written: {error}", error=True)
        else:
            self.flash(f"transcript written to {path.resolve()}")

    def _cmd_agent_info(self, rest: str) -> None:
        """Show the task a subagent was given and what it returned (`i`).

        Args:
            rest: An agent key; empty means the Agent call under the transcript's cursor,
                else the agent whose tab is shown.
        """
        key = rest.strip()
        named = next(
            (agent.key for agent in self.model.agents.values() if key and agent.label == key),
            None,
        )
        key = named or key
        cursor = self._cursor_block()
        if not key and isinstance(cursor, StepBlock) and cursor.tool_use_id in self.model.agents:
            key = cursor.tool_use_id or ""
        key = key or self.model.selected_tab
        agent = self.model.agents.get(key)
        if agent is None or key == MAIN:
            self.flash("put the cursor on an Agent call, or show a subagent's tab first")
            return
        call = self.model.step(key)
        palette = self.palette
        width = min(100, self.size.width - 6)
        body = [
            Text.assemble(
                (f"{agent.description or agent.label}", f"bold {palette.fg}"),
                (
                    f"  ·  {agent.subagent_type or 'subagent'}"
                    f"{' · background' if agent.background else ''}"
                    f"  ·  {self.model.activity_of(agent)}  ·  {agent.steps} "
                    f"step{'s' if agent.steps != 1 else ''}",
                    palette.muted,
                ),
            ),
            Text(""),
            Text("The task it was given", f"bold {palette.accent}"),
        ]
        prompt = str(call.input.get("prompt") or "") if call is not None else ""
        body += render.markdown_lines(
            prompt or "_not seen by this client (the call was made before it attached)_",
            width,
            palette,
            self.current_theme.dark,
        )
        body += [Text(""), Text("What it returned", f"bold {palette.accent}")]
        result = (call.result if call is not None else None) or ""
        body += render.markdown_lines(
            result or "_nothing yet_", width, palette, self.current_theme.dark
        )
        self._page(f"Subagent {agent.label}", body)

    def _cmd_hold(self, rest: str) -> None:
        """Keep the composer's text in this client until the session is idle (`alt+h`).

        A held draft is not sent and not in the session's queue: it can be edited or deleted
        in the side panel (`f2`) and is sent as a message for the next turn when the session
        turns idle. It is lost when the client ends.

        Args:
            rest: A text to hold instead of the composer's.
        """
        text = rest.strip() or self.composer.value.strip()
        if not text:
            self.flash("nothing to hold: type the message first")
            return
        if not rest.strip():
            self.composer.set_text("")
        self.held.append(text)
        idle = "" if self.model.working() else " (the session is idle now: enter sends at once)"
        self.flash(
            f"held, not sent: it goes out when the session turns idle{idle} · f2 lists the "
            "drafts · lost on detach"
        )

    def _cmd_expand(self, rest: str) -> None:
        """Show pasted texts in full in the composer in place of their markers (`alt+e`).

        Args:
            rest: Ignored.
        """
        if not self.composer.expand_pastes():
            self.flash("the input holds no pasted text marker")

    def _cmd_bell(self, rest: str) -> None:
        """Switch the bell for a new waiting step on or off; the choice is stored (`/bell`).

        Args:
            rest: `on` or `off`; empty switches.
        """
        word = rest.strip().lower()
        if word not in {"", "on", "off"}:
            self.flash("usage: /bell [on | off]", error=True)
            return
        self.options.bell = (word == "on") if word else not self.options.bell
        self._store("bell", self.options.bell)
        self.flash(f"bell for a new waiting step: {'on' if self.options.bell else 'off'}")

    def _cmd_theme(self, rest: str) -> None:
        """Switch the colour theme, or list the themes (`/theme [name]`); the choice is stored.

        Args:
            rest: A theme name; empty opens the list.
        """
        if rest:
            if rest not in self.available_themes:
                self.flash(f"no theme {rest}", error=True)
            else:
                self._apply_theme(rest)
                self._store("theme", rest)
            return
        names = sorted(self.available_themes, key=lambda name: (not name.startswith("calu"), name))
        self.search_commands(
            [(name, partial(self.run_command, "theme", name)) for name in names],
            placeholder="theme…",
        )

    def _store(self, name: str, value: bool | int | str) -> None:
        """Write one setting to `tui.toml`, if this client has a settings file.

        Args:
            name: The setting.
            value: Its value.
        """
        if self.options.settings_path is None:
            return
        problem = settings.remember(self.options.settings_path, name, value)
        if problem:
            self.flash(problem, error=True)

    def _remember(self, text: str) -> None:
        """Add a sent text to the composer's history, and to the history file if there is one.

        Args:
            text: The text.
        """
        self.composer.remember(text)
        if self.options.history_path is not None:
            settings.append_history(self.options.history_path, text)

    def _path_completions(self) -> tuple[tuple[int, int, int], list[str]] | None:
        """Find the project paths that complete the `@` word at the cursor.

        Returns:
            None if the cursor is not at the end of a word that starts with `@`. Otherwise
            `((row, column of the @, cursor column), paths)`; the list is empty if nothing
            matches or the project directory is not on this machine.
        """
        composer = self.composer
        row, column = composer.cursor_location
        found = completion.at_word(composer.document.get_line(row), column)
        if found is None or self.mode != "chat":
            return None
        start, partial_path = found
        return (row, start, column), completion.complete_path(self.model.workspace, partial_path)

    def _send_held(self) -> None:
        """Send the oldest held draft when the session has just turned idle.

        One draft per idle moment: the message starts a turn, and the next draft waits for
        the end of that turn.
        """
        working = self.model.working()
        turned_idle = self._was_working and not working and self.model.state == "idle"
        self._was_working = working
        if turned_idle and self.held and self.link.connection is not None:
            text = self.held.pop(0)
            self._spawn(self._send(text, MAIN, "queued", held=True))

    def _cmd_help(self, rest: str) -> None:
        """Show every key and command, and what this session does not offer.

        Args:
            rest: Ignored.
        """
        width = self.size.width - 6
        self._page(
            "Help",
            help_lines(self.palette, self.capabilities, width),
            build=lambda wanted: help_lines(self.palette, self.capabilities, width, wanted),
        )

    def _cmd_detach(self, rest: str) -> None:
        """Leave the client; the session keeps running.

        Args:
            rest: Ignored.
        """
        self.action_detach()


def card_button_key(escalation_id: str, question: int, value: str) -> str:
    """Build the key of a button under the decision card.

        card_button_key("e7", 0, "3") == "e7:q0:3"      card_button_key("e7", 1, "") == "e7:q1:"

    Args:
        escalation_id: The item the card shows.
        question: The index of the question shown; 0 for a step.
        value: The card's letter, the option's index, or "".

    Returns:
        The key; `parse_card_button_key` reads it back.
    """
    return f"{escalation_id}:q{question}:{value}"


def parse_card_button_key(key: str) -> tuple[str, int, str]:
    """Read the key of a button under the decision card (`card_button_key`).

    The escalation id may itself contain colons: the key is split from the right.

    Args:
        key: The key.

    Returns:
        `(escalation id, question index, value)`; `("", -1, "")` for a key of another form,
        which then matches no card.
    """
    parts = key.rsplit(":", 2)
    if len(parts) != 3 or not parts[1].startswith("q") or not parts[1][1:].isdigit():
        return "", -1, ""
    return parts[0], int(parts[1][1:]), parts[2]


def _question_index(decision: Decision) -> int:
    """Name the question of an item the card shows.

    Args:
        decision: The open item.

    Returns:
        The index of its current question; 0 for a step.
    """
    return decision.current if decision.is_question else 0


def switch_refusal(row: herd.SessionRow, current: str | None, host: str | None = None) -> str:
    """Say why `/switch` cannot attach to a session, by the rules `calu attach` applies.

    `calu attach --session <id>` (`cli._pick_session`) connects only to a session of this
    host that is not stale and publishes an address. The client checks the same before it
    ends, so that a switch never leaves the user at the shell with an error. Through a relay,
    the host is the relay's server (`AdminAccess.session_host`).

    Args:
        row: The session.
        current: The calu session id of the attached session, or None if unknown.
        host: The host whose sessions can be switched to; None is this machine.

    Returns:
        "" if the client can switch to it; else the reason, e.g. "it runs on host other".
    """
    if current is not None and row.id == current:
        return "it is the session this client shows"
    if row.hostname != (host or socket.gethostname()):
        return f"it runs on host {row.hostname}"
    if row.stale:
        return f"it has been silent for {row.silent_for_s / 60:.0f} min"
    if not row.address:
        return "it serves no clients"
    return ""


def session_state_text(row: herd.SessionRow) -> str:
    """Put a running session's state with its open decisions into words for `/running`.

    Args:
        row: The session.

    Returns:
        E.g. `escalated · 2 open`, or the bare state.
    """
    return row.state + (f" · {row.open_escalations} open" if row.open_escalations else "")


def session_row_text(row: herd.SessionRow, width: int, state_width: int = 10) -> str:
    """Put a running session on one line of the `/running` page.

    Args:
        row: The session.
        width: The columns the line may take, without the mark before it.
        state_width: The columns of the state column, the same for every row of the page
            (the longest `session_state_text` of them), so that the rows line up.

    Returns:
        The line starts with the first 8 characters of the id (enough for `/switch`), then the
        state with the number of open decisions, then the session's name in quotes if it has
        one. Next come host and directory, with the session user's home as `~`
        (`calu.homes.tilde_path`; cut at its beginning with `…` if the line would be too
        long). Last come how long the state has lasted, and "SILENT" with the minutes for a
        session whose process stopped reporting.

    Example:
        `4031fde1  escalated · 2 open  "payment refactoring"  box:~/shop  for 12 min`
    """
    state = session_state_text(row)
    name = f'"{row.name}"  ' if row.name else ""
    lasted = (datetime.now(UTC) - row.state_since).total_seconds()
    tail = f"  for {herd.age_text(lasted)}"
    if row.stale:
        tail += f"  SILENT for {row.silent_for_s / 60:.0f} min"
    head = f"{row.id[:8]}  {state:<{state_width}}  {name}"
    place = f"{row.hostname}:{tilde_path(row.directory, row.os_user, row.hostname)}"
    room = max(12, width - 2 - len(head) - len(tail))
    if len(place) > room:
        place = "…" + place[-(room - 1) :]
    return f"{head}{place}{tail}"


def client_os_user() -> str:
    """Name the OS user a session request of this client is for, as `calu start` does.

    A client that runs as root for another user (`asuser.active`) asks for that user's
    session, not for root's: the user's name, or the uid as text for a uid without a name.
    Any other client names the user it runs as (`calu.serve.os_user`, repeated here so that
    the client does not import the server).

    Returns:
        The user name or uid text; "unknown" if the system does not tell it.
    """
    run_as = asuser.active()
    if run_as is not None:
        return run_as.user or str(run_as.uid)
    try:
        return getpass.getuser() or "unknown"
    except OSError, KeyError:
        return "unknown"


def worktree_directory(workspace: str, name: str) -> str:
    """Return the directory of a worktree as `/trust` names it, for `describe_commit`.

    Args:
        workspace: The project directory.
        name: A worktree's name (`calu.checkouts.worktree_name`): "" or "." for the main
            checkout, `<name>` for `.claude/worktrees/<name>`, a path relative to the project
            or an absolute path otherwise.

    Returns:
        The directory; it may not exist on this machine.
    """
    if not name or name == "." or not workspace:
        return workspace
    if "/" in name:
        return str(Path(workspace) / name)
    return str(Path(workspace) / WORKTREES / name)


def describe_commit(workspace: str, rev: str) -> str:
    """Name a commit of the project for a question: short id and subject line.

    Args:
        workspace: The project directory; it does not have to exist on this machine.
        rev: A commit id, a branch name or `HEAD`. A value that starts with `-` is refused,
            because git would read it as an option.

    Returns:
        `HEAD = 4f2a9c1 Rename the helper` for HEAD, `4f2a9c1 Rename the helper` otherwise;
        "" if the directory is not on this machine, git is missing, `rev` starts with `-` or
        git does not know `rev`.
    """
    if not workspace or not Path(workspace).is_dir() or rev.startswith("-"):
        return ""
    try:
        # As the user the client works for (`asuser.child`): git reads the repository's
        # configuration, which that user controls, and must not do so with root's rights.
        done = subprocess.run(
            ["git", "-C", workspace, "log", "-1", "--format=%h %s", rev, "--"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            **asuser.child(),
        )
    except OSError, subprocess.SubprocessError:
        return ""
    line = done.stdout.strip().splitlines()[0] if done.returncode == 0 and done.stdout else ""
    if not line:
        return ""
    return f"HEAD = {line}" if rev == "HEAD" else line


def help_lines(
    palette: Palette, caps: Capabilities, width: int = 100, wanted: str = ""
) -> list[Text]:
    """Render the help page from the command table.

    Args:
        palette: The colours.
        caps: What the attached session offers.
        width: The width to lay the lines out for.
        wanted: A filter: only commands and paragraphs that contain this text (ignoring
            case) are listed; "" lists everything.

    Returns:
        The commands by group, each with its key, what it does and its slash command; the
        rules of typing and selecting; and the functions the session does not offer, with the
        reason for each. One line that says so if the filter matches nothing.
    """
    lines: list[Text] = []
    group = ""
    needle = wanted.strip().lower()
    key_width = min(22, max(len(command.key) for command in COMMANDS)) + 2
    for command in (*COMMANDS, *CLAUDE_COMMANDS):
        whole = f"{command.key} {command.title} {command.slash} {command.about}".lower()
        if needle and needle not in whole:
            continue
        if command.group != group:
            group = command.group
            lines += [Text(""), Text(group, f"bold {palette.accent}")]
        reason = command.unavailable(caps)
        title = Text(command.title, palette.faint if reason else palette.fg)
        if command.slash:
            title.append(f"   {command.slash}", palette.faint if reason else palette.accent)
        if reason:
            title.append(f"   ({reason})", palette.faint)
        elif command.about:
            title.append(f"   {command.about}", palette.muted)
        for index, row in enumerate(render.wrap(title, max(20, width - key_width - 4))):
            head = f"  {command.key:<{key_width}}" if index == 0 else " " * (key_width + 2)
            lines.append(
                Text.assemble((head, palette.faint if reason else f"bold {palette.fg}"), row)
            )
    typing = (
        "enter sends · ctrl+j or alt+enter starts a new line · up/down on the first/last line "
        "walk the history of sent texts. The keys of the decision card act only while the "
        "input is empty. Each letter (a allow, d deny, n note, w detail, o own answer) needs "
        "a second press. For n, w and o, Enter works as the second press as well. Any other "
        "key after the first press types both characters. A reply that begins with one of "
        "these letters is therefore typed, and nothing is decided. Both presses act on the "
        "step the first one was made for. If another step has taken its place, nothing is "
        "sent. For half a second after the card began to show another step, the keys that "
        "decide are ignored. Sometimes the command or change of a step does not fit on the "
        "card. The card then says how many lines are missing. Press a to open the detail "
        "screen, and allow the step from there. alt+a and alt+d decide at once. A step that "
        "a deny rule stopped needs alt+a twice. With text in the input, they ask whether "
        "the text goes along as a note: y with it, n without it, enter or esc decide "
        "nothing. Select text with the mouse while holding shift (option in iTerm). alt+c "
        "copies a block. @ at the start of a word completes a path of the project with tab. "
        "A large pasted text is shown as one marker and sent in full; alt+e shows it. alt+h "
        "holds the input as a draft until the session is idle."
    )
    claude = (
        "A slash command that is not calu's is Claude Code's: enter sends the line to Claude as "
        "it is, and Claude Code runs it (the list above names some; a skill or a command of "
        "the project works the same way). The slash list marks them with 'Claude Code:'. "
        "/checker-context is calu's view of the conversation; /context is Claude Code's table "
        "of the context window. /usage is calu's usage panel, which includes Claude Code's own "
        "/usage text."
    )
    paragraphs = [("Typing, deciding and selecting", typing), ("Claude Code's commands", claude)]
    rebind = (
        "Other keys are set in the table [keys] of tui.toml in calu's configuration directory, "
        'by the name of the binding, e.g. detach = "ctrl+q". The names: '
        + ", ".join(
            f"{binding.id} ({binding.key})"
            for binding in CaluApp.BINDINGS
            if isinstance(binding, Binding) and binding.id and not binding.id.startswith("tab-")
        )
        + ", tab-0 to tab-9 (alt+0 to alt+9). The same file holds theme, bell, toasts, "
        "thinking, panel_width and git_tool: the program f4 starts in the project directory "
        "(the environment variable CALU_GIT_TOOL overrides it). Left unset, f4 starts the "
        "gitui, and offers to install it when it is missing (else git diff through the "
        "pager). While that program has the terminal the client reads nothing; if the session "
        "closes the connection meanwhile, the client attaches again when the program ends."
    )
    paragraphs.append(("Settings and other keys", rebind))
    for heading, paragraph in paragraphs:
        if needle and needle not in paragraph.lower():
            continue
        lines += [Text(""), Text(heading, f"bold {palette.accent}")]
        lines += [
            Text.assemble("  ", row) for row in render.wrap(Text(paragraph, palette.fg), width - 4)
        ]
    missing = [entry for entry in CAPABILITIES if not caps.has(entry.key)]
    missing = [e for e in missing if not needle or needle in f"{e.title} {e.reason}".lower()]
    if missing:
        lines += [Text(""), Text("Not offered by this session", f"bold {palette.accent}")]
        for entry in missing:
            text = Text(f"{entry.title}: {entry.reason}", palette.muted)
            lines += [Text.assemble("  ", row) for row in render.wrap(text, width - 4)]
    if needle and not lines:
        lines.append(Text(f"nothing in the help contains {wanted.strip()!r}", palette.muted))
    return lines
