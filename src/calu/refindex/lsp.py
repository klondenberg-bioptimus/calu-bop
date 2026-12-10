"""A code navigator that asks a language server (`calu.refindex.navigator.CodeNavigator`).

A language server is the program an editor uses for "find all references" and "go to
definition". It understands one language well, including the types of variables. The
default here is basedpyright, for Python.

`LspNavigator` starts the server as a child process and talks to it in the Language Server
Protocol over its standard input and output. It answers the navigator's questions with these
requests:

| Question | Request of the protocol |
|---|---|
| `references` | `textDocument/references`, without the declaration |
| `definitions` | `textDocument/definition` |
| `implementations` | `textDocument/implementation` |
| `symbols` | `workspace/symbol`, keeping functions and methods of exactly that name |
| `changed` | `workspace/didChangeWatchedFiles` |

Before each question about a file the server gets the file's present text
(`textDocument/didOpen`, and `didClose` after the answer), so the answer is about the file as
it is on disk now, also when it changed since the server read it.

Two things were measured with basedpyright 1.40.2 on calu's own code and shaped this module
(`agent/records/notes/spike-results.md`, "The reference index"):

- A server that has not finished reading the project answers with an empty list and no
  error. So the navigator is only `ready` after the server showed that it has read the
  project. basedpyright shows it with a log message (`ready_log`). Other servers show it by
  the rule `calu.refindex.servers` names for them (`ready_rule`). The client keeps what the rules
  read: log messages, work-done progress (`$/progress`) and status notifications.
- For about two seconds after it was told about a new file, the server still answers without
  it. So after `changed` the next question waits `SETTLE_S`.

`lsp_index` builds the reference index on this navigator (`NavigatorIndex`).

Safety: the server reads files that the supervised coding agent writes. This module runs the
command it is given and nothing more. Whoever creates the navigator decides which user and
which sandbox the server runs in.
"""

import json
import os
import re
import shutil
import subprocess
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast
from urllib.parse import unquote, urlparse

from calu import debuglog
from calu.refindex.launch import Launch, Launcher, plain
from calu.refindex.navigator import (
    NavigatorError,
    NavigatorIndex,
    OutlineUnit,
    Position,
    name_column,
    nested_names,
)
from calu.refindex.servers import ServerKind

BASEDPYRIGHT = ("basedpyright-langserver", "--stdio")
"""The command of the Python language server the index was measured with."""

BASEDPYRIGHT_READY = r"Found \d+ source files?"
"""The log message with which basedpyright and pyright say that they have read the project."""

START_TIMEOUT_S = 60.0
"""Longest wait for the server's answer to `initialize` and for its ready message."""

FIRST_PROGRESS_S = 10.0
"""Rule "progress": how long a started server may take to report its first work. A server
that reports none in that time is not waited for any longer; it stays not ready until it
reports work that ends."""

QUIET_S = 3.0
"""Rule "progress": how long after the end of its last reported work a server must report no
new work before it counts as ready. Servers report their work in stages (load, then index),
with a moment between them in which no progress is open."""

POLL_S = 0.2
"""How often a wait for the server's readiness looks at the clock."""

REQUEST_TIMEOUT_S = 30.0
"""Longest wait for the answer to one request."""

REAP_WAIT_S = 5.0
"""How long the reader thread waits for the server process to end after its output ended."""

SETTLE_S = 2.0
"""How long the server is left alone after files were announced as changed: it rebuilds its
file list in the background and reports no end of that (measured: a new file was seen 2 s
after the notification, not at once)."""

LANGUAGE_IDS: Mapping[str, str] = {
    ".tsx": "typescriptreact",
    ".js": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".jsx": "javascriptreact",
    ".c": "c",
}
"""The protocol's language id of the file endings whose id is not their server's main one
(`ServerKind.language`)."""

METHOD_KINDS = frozenset({6, 12})
"""`SymbolKind` Method and Function of the protocol."""

UNIT_KINDS = frozenset({5, 6, 9, 10, 11, 12, 23})
"""The `SymbolKind` values that are units of code: Class, Method, Constructor, Enum,
Interface, Function and Struct. A variable, a field or a constant is none."""

CONTAINER_KINDS = frozenset({2, 3, 4, 19})
"""`SymbolKind` Module, Namespace, Package and Object: not units themselves, but their name
is part of the dotted name of what they contain (a namespace, a Rust `impl` block)."""


class LspError(NavigatorError):
    """The language server did not answer a request, or answered with an error."""


@dataclass
class LspClient:
    """One language server process and the JSON-RPC conversation with it.

    A thread reads the server's messages. Requests of the server to the client are answered
    with empty results (`workspace/configuration`: one null per item), so that the server
    does not wait for an editor.
    """

    command: tuple[str, ...]
    root: Path
    launch: Launch | None = None
    """How the process is started (`calu.refindex.launch`); None starts `command` as it is,
    with calu's environment."""
    _process: subprocess.Popen[bytes] | None = field(default=None, init=False, repr=False)
    _next_id: int = field(default=0, init=False, repr=False)
    _answers: dict[int, dict[str, Any]] = field(default_factory=dict, init=False, repr=False)
    _changed: threading.Condition = field(default_factory=threading.Condition, init=False)
    _logs: list[str] = field(default_factory=list, init=False, repr=False)
    _ended: bool = field(default=False, init=False, repr=False)
    _open: set[str] = field(default_factory=set, init=False, repr=False)
    """The tokens of the work-done progresses that began and did not end."""
    _progress_ended: int = field(default=0, init=False, repr=False)
    _progress_at: float = field(default=0.0, init=False, repr=False)
    """When a progress was last created, begun or ended (`time.monotonic`)."""
    _progress_seen: bool = field(default=False, init=False, repr=False)
    _last: dict[str, Any] = field(default_factory=dict, init=False, repr=False)
    """Per notification method other than logs and progress: the parameters of the last one."""
    _seen: set[str] = field(default_factory=set, init=False, repr=False)
    """Every such notification that came, as its method and, if its parameters have a
    `type`, also as "<method>:<type>"."""

    def start(self) -> None:
        """Start the server process and the thread that reads its messages.

        Side effects: starts `command` in `root` with its error output discarded, or the
        command line and options of `launch` if one is given.

        Raises:
            LspError: If the command cannot be started.
        """
        launch = self.launch or Launch(self.command)
        try:
            # The options never switch the pipes to text mode; the cast says so.
            self._process = cast(
                "subprocess.Popen[bytes]",
                subprocess.Popen(
                    launch.command,
                    cwd=self.root,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    **launch.options,
                ),
            )
        except OSError as exc:
            raise LspError(f"{self.command[0]} could not be started ({exc}).") from exc
        threading.Thread(target=self._read, daemon=True).start()

    @property
    def ended(self) -> bool:
        """Say whether the server can no longer answer.

        Returns:
            True if the server's output ended or could not be read, or its process has
            exited. False before `start` and after `close`, when there is no process.
        """
        process = self._process
        if process is None:
            return False
        with self._changed:
            return self._ended or process.poll() is not None

    def close(self) -> None:
        """End the server process: `shutdown`, `exit`, then kill it if it is still there.

        Side effects: ends the child process and closes the pipe to it. Never raises.
        """
        process = self._process
        if process is None:
            return
        self._process = None
        try:
            self.request("shutdown", None, timeout=3.0, process=process)
            self._send({"jsonrpc": "2.0", "method": "exit"}, process)
            process.wait(timeout=3.0)
        except LspError, OSError, subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        try:
            # Closing the pipe here avoids a broken-pipe warning when the object is freed.
            if process.stdin is not None:
                process.stdin.close()
        except OSError:
            pass

    def request(
        self,
        method: str,
        params: Any,
        timeout: float = REQUEST_TIMEOUT_S,
        process: subprocess.Popen[bytes] | None = None,
    ) -> Any:
        """Send one request and wait for its answer.

        At level DEBUG the current debug log names the method and how long the answer took,
        or that it failed (`calu.debuglog`).

        Args:
            method: The protocol method.
            params: Its parameters.
            timeout: Longest wait in seconds.
            process: The process to write to; None for the running one.

        Returns:
            The `result` of the answer.

        Raises:
            LspError: If the server is not running, ends, answers with an error or does not
                answer in time.
        """
        process = process or self._process
        if process is None:
            raise LspError("The language server is not running.")
        with self._changed:
            self._next_id += 1
            number = self._next_id
        message: dict[str, Any] = {"jsonrpc": "2.0", "id": number, "method": method}
        if params is not None:
            # A request without parameters has no `params` member: TypeScript 7's server
            # refuses `shutdown` with `"params": null` (measured 2026-12-05).
            message["params"] = params
        self._send(message, process)
        dlog = debuglog.current()
        started = time.monotonic()
        end = started + timeout
        with self._changed:
            while number not in self._answers:
                left = end - time.monotonic()
                if self._ended or left <= 0:
                    why = "ended" if self._ended else "did not answer in time"
                    dlog.debug(f"language server: {method}: {why}", time.monotonic() - started)
                    raise LspError(f"The language server {why} ({method}).")
                self._changed.wait(left)
            answer = self._answers.pop(number)
        failed = " failed" if "error" in answer else ""
        dlog.debug(f"language server: {method}{failed}", time.monotonic() - started)
        if "error" in answer:
            raise LspError(f"{method}: {json.dumps(answer['error'])[:300]}")
        return answer.get("result")

    def notify(self, method: str, params: Any) -> None:
        """Send one notification.

        Args:
            method: The protocol method.
            params: Its parameters.

        Raises:
            LspError: If the server is not running or cannot be written to.
        """
        if self._process is None:
            raise LspError("The language server is not running.")
        self._send({"jsonrpc": "2.0", "method": method, "params": params}, self._process)

    def wait_for_log(self, pattern: str, timeout: float) -> bool:
        """Wait until the server has logged a message that matches `pattern`.

        Args:
            pattern: A regular expression, searched in each `window/logMessage`.
            timeout: Longest wait in seconds.

        Returns:
            True if such a message came, also before the call; False if the time ran out or
            the server ended.
        """
        wanted = re.compile(pattern)
        end = time.monotonic() + timeout
        with self._changed:
            while not any(wanted.search(text) for text in self._logs):
                left = end - time.monotonic()
                if self._ended or left <= 0:
                    return False
                self._changed.wait(left)
        return True

    def logged(self, pattern: str) -> bool:
        """Say whether the server has logged a message that matches `pattern`.

        Args:
            pattern: A regular expression, searched in each `window/logMessage`.

        Returns:
            True if such a message came.
        """
        wanted = re.compile(pattern)
        with self._changed:
            return any(wanted.search(text) for text in self._logs)

    def wait_until(self, holds: Callable[[], bool], timeout: float) -> bool:
        """Wait until a condition about the server's messages holds.

        The condition is asked again after every message of the server, and at least every
        `POLL_S`, so it may depend on the time.

        Args:
            holds: The condition; it may call the client's own methods.
            timeout: Longest wait in seconds.

        Returns:
            True as soon as the condition holds; False if the time ran out or the server
            ended first.
        """
        end = time.monotonic() + timeout
        with self._changed:
            while not holds():
                left = end - time.monotonic()
                if self._ended or left <= 0:
                    return False
                self._changed.wait(min(left, POLL_S))
        return True

    def progress_open(self) -> int:
        """Count the work-done progresses the server began and did not end.

        Returns:
            Their number.
        """
        with self._changed:
            return len(self._open)

    def progress_seen(self) -> bool:
        """Say whether the server ever created or began a work-done progress.

        Returns:
            True if it did.
        """
        with self._changed:
            return self._progress_seen

    def progress_done(self, quiet: float) -> bool:
        """Say whether the server's reported work is over.

        Args:
            quiet: How long ago the last progress must have been created, begun or ended,
                in seconds.

        Returns:
            True if at least one work-done progress ended, none is open, and the last
            progress message is at least `quiet` old.
        """
        with self._changed:
            return (
                self._progress_ended > 0
                and not self._open
                and time.monotonic() - self._progress_at >= quiet
            )

    def last(self, method: str) -> Any:
        """Return the parameters of the last notification of one method.

        Args:
            method: The notification's method; not a log message and not a progress.

        Returns:
            Its parameters; None if none came.
        """
        with self._changed:
            return self._last.get(method)

    def seen(self, what: str) -> bool:
        """Say whether a notification came.

        Args:
            what: A method, or "<method>:<type>" for a notification whose parameters have
                that `type`.

        Returns:
            True if one came.
        """
        with self._changed:
            return what in self._seen

    def _note(self, method: str, params: Any) -> None:
        """Keep what a notification or a request of the server says about its state.

        Args:
            method: The message's method.
            params: Its parameters.
        """
        values: dict[str, Any] = params if isinstance(params, dict) else {}
        with self._changed:
            if method == "window/logMessage":
                self._logs.append(str(values.get("message", "")))
            elif method == "window/workDoneProgress/create":
                self._progress_seen = True
                self._progress_at = time.monotonic()
            elif method == "$/progress":
                value = values.get("value")
                kind = value.get("kind") if isinstance(value, dict) else None
                token = json.dumps(values.get("token"))
                if kind == "begin":
                    self._open.add(token)
                    self._progress_seen = True
                    self._progress_at = time.monotonic()
                elif kind == "end":
                    # Only a progress that began counts as ended work; other `$/progress`
                    # messages are partial results of requests.
                    if token in self._open:
                        self._open.discard(token)
                        self._progress_ended += 1
                    self._progress_at = time.monotonic()
            else:
                self._last[method] = params
                self._seen.add(method)
                kind = values.get("type")
                if isinstance(kind, str):
                    self._seen.add(f"{method}:{kind}")
            self._changed.notify_all()

    def _send(self, message: dict[str, Any], process: subprocess.Popen[bytes]) -> None:
        """Write one framed message to the server.

        Args:
            message: The JSON-RPC message.
            process: The server process.

        Raises:
            LspError: If the server's input is closed.
        """
        body = json.dumps(message).encode()
        try:
            assert process.stdin is not None
            process.stdin.write(b"Content-Length: %d\r\n\r\n" % len(body) + body)
            process.stdin.flush()
        except (OSError, ValueError) as exc:
            raise LspError(f"The language server cannot be written to ({exc}).") from exc

    def _read(self) -> None:
        """Read the server's messages until its output ends (the reader thread).

        Side effects: stores answers and log messages. Stores what the other notifications
        say about the server's state (`_note`). Answers the server's own requests. Sets
        `_ended` at the end of the output or at a message that cannot be read. At
        the end of the output it also waits up to `REAP_WAIT_S` for the process to end, so
        that a server that ended by itself does not stay a zombie until `close`.
        """
        process = self._process
        assert process is not None and process.stdout is not None
        try:
            while True:
                length = 0
                while line := process.stdout.readline().strip():
                    if line.lower().startswith(b"content-length:"):
                        length = int(line.split(b":", 1)[1])
                if not length:
                    break
                message = json.loads(process.stdout.read(length))
                if "method" in message and "id" in message:
                    self._note(str(message["method"]), message.get("params"))
                    items = (message.get("params") or {}).get("items") or []
                    result = [None] * len(items) if items else None
                    self._send({"jsonrpc": "2.0", "id": message["id"], "result": result}, process)
                elif "method" in message:
                    self._note(str(message["method"]), message.get("params"))
                elif "id" in message:
                    with self._changed:
                        self._answers[message["id"]] = message
                        self._changed.notify_all()
        except OSError, ValueError, LspError:
            pass
        with self._changed:
            self._ended = True
            self._changed.notify_all()
        try:
            process.wait(timeout=REAP_WAIT_S)
        except subprocess.TimeoutExpired:
            pass  # still running with its output closed; `close` kills it


@dataclass
class LspNavigator:
    """A code navigator on a language server (see the module docstring).

    The server is started by `start` and kept until `close`. The methods block; they must not
    be called from two threads at once (`NavigatorIndex` calls them one at a time).
    """

    root: Path
    """The project directory."""
    command: tuple[str, ...] = BASEDPYRIGHT
    """The server's command line; it must speak the protocol on stdin and stdout."""
    ready_log: str = BASEDPYRIGHT_READY
    """A regular expression for the log message with which the server says that it has read
    the project, for the rule "log"; "" for a server without such a message."""
    language: str = "python"
    """The protocol's language id of the files the server reads."""
    suffixes: tuple[str, ...] = (".py", ".pyi")
    """The endings of the file names the server understands."""
    launcher: Launcher = plain
    """Decides how the server process is started (`calu.refindex.launch`): a session passes
    `confined`."""
    ready_rule: str = ""
    """How the server shows that it has read the project: one of
    `calu.refindex.servers.READY_RULES`, which explains each. "" means "log" if `ready_log`
    is set, else that the server is never `ready`."""
    init_options: Mapping[str, Any] = field(default_factory=dict[str, Any])
    """The `initializationOptions` of the `initialize` request; none are sent if empty."""
    launched: Launch | None = field(default=None, init=False)
    """How the server was started at the last `start`; None before the first."""
    _client: LspClient | None = field(default=None, init=False, repr=False)
    _asked_last: str | None = field(default=None, init=False, repr=False)
    _gave_up: bool = field(default=False, init=False, repr=False)
    """True after a wait for readiness ran out: `start` does not wait again until the server
    was seen ready."""
    _retired: bool = field(default=False, init=False, repr=False)
    _declares: bool = field(default=False, init=False, repr=False)
    """Whether the running server said that it answers `textDocument/declaration`."""
    _quiet_until: float = field(default=0.0, init=False, repr=False)

    @property
    def ready(self) -> bool:
        """Say whether the server runs and shows, by its rule, that it has read the project.

        The answer is about now. A server that was ready is not ready while it reports new
        work (the rules that look at progress or at a status). So a caller that dismisses a
        place on an answer asks this before the question and after the answer.

        Returns:
            True when both hold (`calu.refindex.servers`, the table of the rules).
        """
        client = self._client
        if client is None:
            return False
        rule = self.ready_rule or ("log" if self.ready_log else "")
        if rule == "log":
            return bool(self.ready_log) and client.logged(self.ready_log)
        if rule == "tsserver":
            return client.seen("$/typescriptVersion") and client.progress_open() == 0
        if rule == "tsgo":
            return client.progress_open() == 0
        if rule == "rust-analyzer":
            status = client.last("experimental/serverStatus")
            return (
                isinstance(status, dict)
                and status.get("quiescent") is True
                and status.get("health") == "ok"
            )
        if rule == "jdtls":
            return client.seen("language/status:ServiceReady") and client.progress_open() == 0
        if rule == "progress":
            return client.progress_done(QUIET_S)
        return False

    def covers(self, path: str) -> bool:
        """Say whether the server understands a file, by the ending of its name.

        Args:
            path: The file, relative to the project directory.

        Returns:
            True if the name ends with one of `suffixes`.
        """
        return path.endswith(self.suffixes)

    def start(self) -> None:
        """Start and initialize the server if it does not run, then wait for it to be ready.

        Side effects: starts the process, sends `initialize` and `initialized`, and waits up
        to `START_TIMEOUT_S` for the answer to `initialize`. Then it waits for the server to
        be `ready`. With the rule "progress" it first waits up to `FIRST_PROGRESS_S` for the
        server to report work, and gives up if none came; once work was reported, it waits
        up to `START_TIMEOUT_S` more. With any other rule it waits up to `START_TIMEOUT_S`.
        A server that is not ready then keeps running. Later calls do not wait for it again.
        Once it was seen ready, a call waits again while the server reports new work. A
        server without a rule is not waited for. Also waits until `SETTLE_S` after the last
        `changed`. A server that ended by itself since the last call (`LspClient.ended`) is
        closed and started again. Inside a sandbox, and when the server runs as another user
        than calu's process, the `initialize` request names no process (`_watched_pid`), so
        the server does not end when calu's process ends. The current debug log
        (`calu.debuglog`) gets the start of the process at level INFO, and a warning when
        the server had ended. At level DEBUG it gets the wait for the server's readiness
        with its duration, and the settling time.

        Raises:
            LspError: If the server is not installed, cannot be started, does not answer
                `initialize`, or was retired (`retire`).
        """
        if self._retired:
            raise LspError(f"The language server {self.command[0]} was stopped for good.")
        dlog = debuglog.current()
        name = f"language server {self.command[0]} in {self.root}"
        if self._client is not None and self._client.ended:
            dlog.warning(f"{name}: it ended by itself and is started again")
            self.close()
        if self._client is None:
            if shutil.which(self.command[0]) is None:
                raise LspError(f"The language server {self.command[0]} is not installed.")
            dlog.info(f"{name}: starts")
            self.launched = self.launcher(self.command, self.root)
            client = LspClient(self.command, self.root, self.launched)
            client.start()
            try:
                answer = client.request("initialize", self._initialize(), timeout=START_TIMEOUT_S)
                client.notify("initialized", {})
            except LspError:
                client.close()
                raise
            able = answer.get("capabilities") if isinstance(answer, dict) else None
            self._declares = isinstance(able, dict) and bool(able.get("declarationProvider"))
            self._client = client
            self._gave_up = False
        with dlog.timed(f"{name}: waiting until it is ready"):
            self._await_ready(self._client)
        wait = self._quiet_until - time.monotonic()
        if wait > 0:
            dlog.debug(f"{name}: waiting {wait:.3f} s after the last change")
            time.sleep(wait)

    def _await_ready(self, client: LspClient) -> None:
        """Wait for the server to be ready, as `start` says.

        Side effects: blocks up to `START_TIMEOUT_S`, and with the rule "progress" up to
        `FIRST_PROGRESS_S` before that; sets `_gave_up` when a wait ran out and clears it
        when the server is ready.

        Args:
            client: The running server.
        """
        rule = self.ready_rule or ("log" if self.ready_log else "")
        if not rule:
            return
        if self.ready:
            self._gave_up = False
            return
        if self._gave_up:
            return
        if rule == "progress" and not client.wait_until(client.progress_seen, FIRST_PROGRESS_S):
            self._gave_up = True
            return
        self._gave_up = not client.wait_until(lambda: self.ready, START_TIMEOUT_S)

    def references(self, at: Position) -> list[Position]:
        """List the uses of the name at `at`, without its definition.

        Args:
            at: The position of a name.

        Returns:
            The positions inside the project.

        Raises:
            LspError: If the file cannot be read or the server fails.
        """
        answer = self._ask(
            "textDocument/references", at, {"context": {"includeDeclaration": False}}
        )
        return [spot for spot in self._positions(answer) if not spot.outside]

    def definitions(self, at: Position) -> list[Position]:
        """List where the name at `at` is defined.

        Args:
            at: The position of a name.

        Returns:
            The definitions, inside or outside the project.

        Raises:
            LspError: If the file cannot be read or the server fails.
        """
        return self._positions(self._ask("textDocument/definition", at))

    def declarations(self, at: Position) -> list[Position]:
        """List where the name at `at` is declared, for a server that tells that apart.

        In C and C++ a function has a declaration in a header and a definition in a source
        file, and both are the same unit.

        Args:
            at: The position of a name.

        Returns:
            The declarations, inside or outside the project; empty for a server that did
            not say that it answers `textDocument/declaration`.

        Raises:
            LspError: If the file cannot be read or the server fails.
        """
        if not self._declares:
            return []
        return self._positions(self._ask("textDocument/declaration", at))

    def implementations(self, at: Position) -> list[Position]:
        """List the methods that implement or override the method defined at `at`.

        Args:
            at: The position of a method's name in its definition.

        Returns:
            The positions inside the project.

        Raises:
            LspError: If the file cannot be read or the server fails.
        """
        answer = self._ask("textDocument/implementation", at)
        return [spot for spot in self._positions(answer) if not spot.outside]

    def outline(self, path: str, text: str | None = None) -> list[OutlineUnit]:
        """List the units a file defines, from the server's `textDocument/documentSymbol`.

        Both answer shapes of the protocol are read: nested symbols with their children, and
        the flat list with a container name. A unit is a symbol of `UNIT_KINDS`; the name of
        an enclosing unit or container (`CONTAINER_KINDS`) comes before its own, with a dot.
        A unit whose lines lie inside another unit's is named after that unit
        (`nested_names`), whatever container the server named.

        Side effects: `textDocument/didOpen` with the text before the request and
        `textDocument/didClose` after it. The server reads the file from disk again after
        the close, so a `text` that is not the file's content does not stay its view of it.

        Args:
            path: The file, relative to the project directory.
            text: The text to outline under the file's name, for example an earlier
                content of it; None reads the file.

        Returns:
            The units with the lines they span, outer ones before the ones inside them.

        Raises:
            LspError: If the file cannot be read or the server fails.
        """
        client = self._client_or_fail()
        self._asked_last = path
        uri = (self.root / path).as_uri()
        if text is None:
            try:
                text = (self.root / path).read_text("utf-8", errors="replace")
            except OSError as exc:
                raise LspError(f"{path} cannot be read ({exc}).") from exc
        document = {"uri": uri, "languageId": self._id_of(path), "version": 1, "text": text}
        client.notify("textDocument/didOpen", {"textDocument": document})
        try:
            answer = client.request("textDocument/documentSymbol", {"textDocument": {"uri": uri}})
        finally:
            client.notify("textDocument/didClose", {"textDocument": {"uri": uri}})
        found: list[OutlineUnit] = []

        def walk(symbols: list[dict[str, Any]], prefix: str) -> None:
            """Collect the units of nested symbols.

            Args:
                symbols: Symbols of one level.
                prefix: The dotted name of what contains them, with a trailing dot, or "".
            """
            for symbol in symbols:
                kind, name = symbol.get("kind"), str(symbol.get("name", "")).strip()
                span = symbol.get("range") or (symbol.get("location") or {}).get("range") or {}
                inner = prefix
                if name and kind in UNIT_KINDS | CONTAINER_KINDS:
                    holder = str(symbol.get("containerName") or "").strip()
                    inner = f"{prefix or (holder + '.' if holder else '')}{name}."
                if name and kind in UNIT_KINDS and span:
                    found.append(
                        OutlineUnit(
                            inner.rstrip("."),
                            int(span["start"]["line"]) + 1,
                            int(span["end"]["line"]) + 1,
                        )
                    )
                walk(symbol.get("children") or [], inner)

        walk(answer or [], "")
        return nested_names(found)

    def symbols(self, name: str) -> list[Position]:
        """List the functions and methods whose name is exactly `name`.

        The server answers with the line of each definition. The column of the name on that
        line is looked up in the file.

        Args:
            name: The bare name.

        Returns:
            The positions of their names inside the project.

        Side effects: if the server refuses the request, it is sent once more with the file
        that was asked about last opened (`textDocument/didOpen`, then `didClose`).

        Raises:
            LspError: If the server fails.
        """
        found: list[Position] = []
        client = self._client_or_fail()
        try:
            answer = client.request("workspace/symbol", {"query": name})
        except LspError:
            # Some servers (TypeScript's) answer this only while a file of the project is
            # open. The file asked about last is opened for a second try.
            if self._asked_last is None:
                raise
            uri = (self.root / self._asked_last).as_uri()
            try:
                text = (self.root / self._asked_last).read_text("utf-8", errors="replace")
            except OSError:
                raise LspError(f"{self._asked_last} cannot be read.") from None
            document = {
                "uri": uri,
                "languageId": self._id_of(self._asked_last),
                "version": 1,
                "text": text,
            }
            client.notify("textDocument/didOpen", {"textDocument": document})
            try:
                answer = client.request("workspace/symbol", {"query": name})
            finally:
                client.notify("textDocument/didClose", {"textDocument": {"uri": uri}})
        for symbol in answer or []:
            if symbol.get("name") != name or symbol.get("kind") not in METHOD_KINDS:
                continue
            spots = self._positions([symbol.get("location") or {}])
            if not spots or spots[0].outside:
                continue
            column = name_column(self.root, spots[0].path, spots[0].line, name)
            if column is not None:
                found.append(Position(spots[0].path, spots[0].line, column))
        return found

    def changed(self, paths: list[str]) -> None:
        """Tell the server that files were written, created or deleted.

        Side effects: sends `workspace/didChangeWatchedFiles` if the server runs; the next
        question waits until `SETTLE_S` after now. A server that cannot be told is stopped
        and started again with the next question. Never raises.

        Args:
            paths: The files, relative to the project directory.
        """
        client = self._client
        if client is None or not paths:
            return
        changes = [
            {"uri": (self.root / name).as_uri(), "type": 2 if (self.root / name).exists() else 3}
            for name in paths
        ]
        try:
            client.notify("workspace/didChangeWatchedFiles", {"changes": changes})
        except LspError:
            self.close()
        self._quiet_until = time.monotonic() + SETTLE_S

    def close(self) -> None:
        """Stop the server, if it runs. Never raises."""
        if self._client is not None:
            self._client.close()
        self._client = None

    def retire(self) -> None:
        """Stop the server for good: a later `start` fails instead of starting it again.

        For a session that stops the servers of a checkout it no longer works in. A task
        may still hold the index. Its next question then gets an error, which the index
        reports as "does not know". So the task cannot start a process that nobody would
        stop. Never raises.
        """
        self._retired = True
        self.close()

    def _watched_pid(self) -> int | None:
        """Return the process the server is told to watch, if it can watch calu's.

        A server ends when the process its client names is gone. It finds that out by
        sending signal 0 to the process, and takes every error for "gone".

        Returns:
            calu's process id. None in two cases, in which the server would end although
            calu runs. Inside a sandbox with its own process namespace the server cannot
            see calu's process. A server that was started as another user than calu's
            process (`Launch.options` names a `user` that is not calu's) may not signal
            it: basedpyright ended within 6 s under `calu serve --user` (measured
            2026-12-10). Such a server ends when its input closes.
        """
        launched = self.launched
        if launched is not None:
            if launched.sandboxed or launched.options.get("user") not in (None, os.getuid()):
                return None
        return os.getpid()

    def _initialize(self) -> dict[str, Any]:
        """Build the parameters of the `initialize` request.

        Returns:
            The process id for the server to watch (`_watched_pid`), the project directory
            and `init_options` if there are any. The client's capabilities name the requests
            the navigator uses. They also ask for work-done progress and for rust-analyzer's
            status notification, which `ready` reads.
        """
        options = {"initializationOptions": dict(self.init_options)} if self.init_options else {}
        return {
            **options,
            "processId": self._watched_pid(),
            "rootUri": self.root.as_uri(),
            "workspaceFolders": [{"uri": self.root.as_uri(), "name": self.root.name}],
            "capabilities": {
                "textDocument": {
                    "references": {},
                    "implementation": {},
                    "definition": {},
                    "declaration": {},
                },
                "workspace": {"symbol": {}, "workspaceFolders": True},
                "window": {"workDoneProgress": True},
                "experimental": {"serverStatusNotification": True},
            },
        }

    def _id_of(self, path: str) -> str:
        """Return the protocol's language id of one file.

        One server reads several languages that the protocol tells apart. TypeScript's
        server parses a file by the id it is opened with.

        Args:
            path: The file's name or path.

        Returns:
            The id in `LANGUAGE_IDS` for the file's ending; `language` for any other ending.
        """
        return LANGUAGE_IDS.get(os.path.splitext(path)[1], self.language)

    def _client_or_fail(self) -> LspClient:
        """Return the running server.

        Returns:
            The client.

        Raises:
            LspError: If the server was not started.
        """
        if self._client is None:
            raise LspError("The language server is not running.")
        return self._client

    def _ask(self, method: str, at: Position, extra: dict[str, Any] | None = None) -> Any:
        """Ask one question about a position, with the file's present text sent first.

        Side effects: `textDocument/didOpen` with the file's text before the request and
        `textDocument/didClose` after it.

        Args:
            method: The protocol method.
            at: The position.
            extra: Further parameters of the request.

        Returns:
            The `result` of the answer.

        Raises:
            LspError: If the file cannot be read or the server fails.
        """
        client = self._client_or_fail()
        self._asked_last = at.path
        uri = (self.root / at.path).as_uri()
        try:
            text = (self.root / at.path).read_text("utf-8", errors="replace")
        except OSError as exc:
            raise LspError(f"{at.path} cannot be read ({exc}).") from exc
        document = {"uri": uri, "languageId": self._id_of(at.path), "version": 1, "text": text}
        client.notify("textDocument/didOpen", {"textDocument": document})
        try:
            return client.request(
                method,
                {
                    "textDocument": {"uri": uri},
                    "position": {"line": at.line - 1, "character": at.column},
                    **(extra or {}),
                },
            )
        finally:
            client.notify("textDocument/didClose", {"textDocument": {"uri": uri}})

    def _positions(self, answer: Any) -> list[Position]:
        """Turn the locations of an answer into positions.

        Args:
            answer: A `Location`, a `LocationLink`, a list of them, or null.

        Returns:
            One position per location with a file URI; a location outside the project gets
            its absolute path and `outside` set.
        """
        items = answer if isinstance(answer, list) else [answer] if answer else []
        found: list[Position] = []
        for item in items:
            uri = item.get("uri") or item.get("targetUri") or ""
            span = item.get("range") or item.get("targetSelectionRange") or {}
            parsed = urlparse(uri)
            if parsed.scheme != "file" or "start" not in span:
                continue
            line, column = int(span["start"]["line"]) + 1, int(span["start"]["character"])
            path = Path(unquote(parsed.path)).resolve()
            try:
                found.append(Position(str(path.relative_to(self.root.resolve())), line, column))
            except ValueError:
                found.append(Position(str(path), line, column, outside=True))
        return found


def lsp_index(
    root: Path,
    command: tuple[str, ...] = BASEDPYRIGHT,
    ready_log: str = BASEDPYRIGHT_READY,
    launcher: Launcher = plain,
    language: str = "python",
    suffixes: tuple[str, ...] = (".py", ".pyi"),
    ready_rule: str = "",
    init_options: Mapping[str, Any] | None = None,
    other_roots: Sequence[Path] | Callable[[], Sequence[Path]] = (),
) -> NavigatorIndex:
    """Build the reference index on a language server.

    Args:
        root: The project directory.
        command: The server's command line.
        ready_log: Its ready message (`LspNavigator.ready_log`).
        launcher: Decides how the server process is started; a session passes
            `calu.refindex.launch.confined`.
        language: The protocol's language id of the files the server reads.
        suffixes: The endings of the file names it understands.
        ready_rule: How the server shows that it has read the project
            (`LspNavigator.ready_rule`).
        init_options: The `initializationOptions` it is started with; None for none.
        other_roots: The roots of the repository's checkouts, or a function that lists
            them (`NavigatorIndex.other_roots`).

    Returns:
        The index; the server starts with its first question.
    """
    navigator = LspNavigator(
        root,
        command,
        ready_log,
        language,
        suffixes,
        launcher=launcher,
        ready_rule=ready_rule,
        init_options=init_options or {},
    )
    return NavigatorIndex(root, navigator, other_roots)


def kind_index(
    root: Path,
    kind: ServerKind,
    command: tuple[str, ...],
    launcher: Launcher = plain,
    other_roots: Sequence[Path] | Callable[[], Sequence[Path]] = (),
) -> NavigatorIndex:
    """Build the reference index on a known language server (`calu.refindex.servers`).

    Args:
        root: The checkout's root.
        kind: The server, for its language, file endings, readiness rule and options.
        command: The command line to start (`find_server`), which may name the program by
            its path.
        launcher: As `lsp_index`.
        other_roots: As `lsp_index`.

    Returns:
        The index; the server starts with its first question.
    """
    return lsp_index(
        root,
        command,
        kind.ready_log,
        launcher,
        kind.language,
        kind.suffixes,
        kind.ready_rule,
        kind.init_options,
        other_roots,
    )
