# Spectator mode of the VSCode extension (requirement 110, D339)

## 1. The owner's request (2026-12-08)

"In the VSCode extension, implement a "Spectator Mode" that can be toggled in one of three
states: Off, Edits, Git diffs. When enabled, it should automatically open (and close again)
the latest agent diffs, either the edit diff as seen by edit checkers (so regardless of
whether it happened via edit tool or bash command) or the diff wrt the last git HEAD (on the
last edited lines) in the VSCode editor diff view. If multiple files are edited, they are
enqueued. Every diff needs to show at least 6 seconds, if the queue reaches 20 edits,
subsequent tool calls / edits have to wait until the queue drains. (Maybe configurable).
[...] Spectator mode is VSCode extension client side transient state. There should be a
toggle button in a suitable place."

## 2. What is there already

| Piece | Where | Use here |
|---|---|---|
| `edit.diff {tool_use_id, path, before, after, start_line, end_line}` | `gate.py` emits it when an edit-tool call is checked | the "Edits" source for edit tools |
| changes found after a shell command, checked as a Write by the edit checkers | `Session._check_found` -> `_check_written` | the "Edits" source for commands; today no event reaches a client |
| `DiffStore`, documents `calu-diff:` | `extensions/vscode/src/diffView.ts` | opens the before/after diff |
| HEAD against the working file | `itemActions.ts`, `showUncommittedChanges` (built-in git API `toGitUri`) | the "Git diffs" view |
| the user's pause: an approved checked call waits inside the PreToolUse hook | `calu.pause.Pause.wait`, `session.py` hook | the shape of the wait when the queue is full |

## 3. The design

```
 calu session                                   VSCode extension (one window)
 ────────────                                   ─────────────────────────────
 edit tool checked ──► edit.diff {origin:"edit"} ─┐
 command changed X ──► edit.diff {origin:"command",├─► SpectatorQueue (src/shared/spectator.ts)
                       tool_use_id: the command}  ┘      mode Off | Edits | Git diffs
                                                         entries, each shown >= minSeconds
                                                    ┌── length >= maxQueue ──► spectator.hold {held:true}
 SpectatorHolds (spectator.py) ◄────────────────────┤
   approved checked call waits ─ step.held          └── queue empty ────────► spectator.hold {held:false}
   (after the user's pause, bounded by the hook)
   a client's hold ends when it disconnects
```

### 3.1 Server

1. **`edit.diff` for command changes.** `_check_found` emits `edit.diff` with
   `origin: "command"`, the command's `tool_use_id`, the path and the texts the edit checkers
   get (`earlier`, `text`), for the attributions that go to the edit checkers (COMMAND,
   WORKTREE, UNKNOWN, OPEN_EDIT). EDITS sends nothing: its edit calls sent their own.
   USER_SAVE and CHECKED send nothing either. The new field `origin` ("edit" | "command",
   default "edit") tells the two apart; one command can change several files, so a client
   keys a diff by `tool_use_id` and path.
2. **`spectator.hold {held}`**, a request of a client. `SpectatorHolds` keeps the
   connections that hold. While one holds, an approved call that needed a check waits after
   the user's pause, in the same hook and within the same time limit, with `step.held`
   (reason "a spectator's queue of diffs") and a log line. `held: false` releases. The
   protocol server releases a connection's hold when it disconnects, so a closed window never
   holds the agent; the hook's time (15 minutes) bounds every wait anyway.

### 3.2 Extension

1. **Mode**: Off, Edits, Git diffs. Transient: kept in memory per window, Off at every start,
   never written to settings or workspace state. The context key `calu.spectatorMode` selects
   the icon of the button in the chat view's title bar (`view/title`, navigation group); a
   click moves to the next mode (Off -> Edits -> Git diffs -> Off). The command
   `calu.spectatorMode` asks with a QuickPick. A flash in the status bar names the new mode.
2. **Sources**: the live `edit.diff` events of every pane's session. The events an attach
   replays are not queued: the spectator shows what happens from now on.
3. **Queue** (`SpectatorQueue`, no `vscode` import, unit-tested):
   - Edits: one entry per `edit.diff` (key `tool_use_id` + path).
   - Git diffs: one entry per file; an event for a file that is already waiting updates its
     line in place, because the HEAD diff shows the file as it is when it opens.
   - Each entry is shown at least `calu.spectator.minSeconds` (default 6). When the time is up
     and another entry waits, the tab is closed and the next opens. The last entry stays open
     until the next one comes, or the mode goes Off.
   - When the waiting entries reach `calu.spectator.maxQueue` (default 20; 0 = never hold),
     the extension sends `spectator.hold {held:true}` to every attached session; when nothing
     waits any more it sends `held:false`. Switching to Off clears the queue and releases.
4. **Showing**: in the active editor group as a preview tab, `preserveFocus: true`, so typing
   elsewhere is not taken over. Edits: `DiffStore` documents, cursor at `start_line`. Git
   diffs: `toGitUri(file, "HEAD")` against the file, cursor at `start_line`; a file outside a
   git repository falls back to the edit diff. Closing: the extension closes only the tab it
   opened, and only while it is still a preview tab; a tab the user pinned or kept (double
   click, an edit) stays. A tab with unsaved changes (`isDirty`) stays, and so does a tab with
   the same documents that was open before the entry was shown (the owner, 2026-12-09: the
   spectator must never close a modified tab).

### 3.3 Reads (the owner, 2026-12-09)

The owner asked that the spectator mode can also show the files the agents read, not as
diffs, centred on the lines read: the `Read` tool and the commands that print lines of a file,
`sed` above all, also after `cd` ("regex parsing and heuristics that cover most cases are
fine"). Reads are off by default, and the minimum display times of reads and writes are set
separately.

```
 calu session                                         VSCode extension
 tool.use Read / Bash ─► calu.file_reads.reads_of ─┐
 tool.result, not an error ─► file.read {path,      ├─► SpectatorQueue: kind "read"
   start_line, end_line, checkout} per file  ───────┘     only with calu.spectator.showReads
                                                          shown >= calu.spectator.readMinSeconds
                                                          never counted for the hold
                                                          > READS_KEPT waiting: oldest read dropped
```

- `calu.file_reads` reads the simple commands of `parse_command`, follows `cd`, and takes
  `sed -n` with a line range, `head`, `tail` (the last N lines counted in the file), `awk`
  with `NR` ranges, `bat -r`, and `cat`, `nl`, `less`, `more` for a whole file. A range
  command without a file narrows the read before it (`cat -n F | sed -n 5,9p`). A path counts
  only if it is an existing file; `sed -i` is a write. At most 8 reads per call.
- The event is sent after the result, so a refused or failed read shows nothing.
- The extension opens the file as a preview tab, selects the lines and puts them in the
  middle of the editor (the first line, if they do not fit). It closes the tab as it closes
  a diff: only while it is still a preview tab.
- `calu.spectator.minSeconds` stays the time of a diff; `calu.spectator.readMinSeconds`
  (default 3) is the time of a read.

### 3.4 Not done

- The web chat pane has no spectator mode; the requirement names the VSCode extension.
- No count of the queue in the session's other clients: the hold shows there as `step.held`.

## 4. Tests

- Python: `SpectatorHolds` (wait, release, disconnect, the hook limit); the request in the
  protocol server; `edit.diff` with `origin: "command"` after a command that changed a file.
- Extension unit tests (vitest): the queue (order, merge for git mode, min time, hold and
  release at the limit, Off).
- UI test in the Cua desktop (`agent/ui-test/scenarios/`): the button cycles the three modes,
  a scripted session's edits open and close diff tabs in order, at least 6 s each.
