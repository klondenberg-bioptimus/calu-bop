# calu for VSCode

Attach to [calu](https://github.com/kadeng/calu) sessions from the editor: chat with Claude Code
while checker agents and you review its commands and edits, answer escalations, edit the checker
instructions and calu's settings.

Status: first version; the chat and the settings dialog follow `WEBVIEW_CONTRACT.md`.

## Where the chat is

The view **calu** opens in the secondary side bar (on the right in VSCode's default layout,
next to the editor's own chat), not in the activity bar on the left. Show it with
**calu: Open Chat** or **View: Toggle Secondary Side Bar** (Ctrl+Alt+B). Drag the view's title
to the activity bar or the panel to keep it elsewhere; VSCode remembers the place. The
extension needs VSCode 1.106 or newer: that version introduced view containers of extensions
in the secondary side bar (`contributes.viewsContainers.secondarySidebar`).

The **calu** item in the status bar (right) is always there: "calu: 2 waiting" with the
warning colour while decisions wait, otherwise the attached session's state ("working",
"idle", "connection lost", "not installed"). A click opens the chat. A new VSCode profile shows
its own chat in the secondary side bar first; calu's view is then one of its tabs or behind
its "…".

## How it runs

    VSCode (your computer)            workspace machine (local, WSL, SSH host, dev container)
    webviews: chat, settings  <-->    extension host  <--stdio-->  calu ide  <-->  calu serve, sessions

The extension is a workspace extension (`extensionKind: ["workspace"]`). With Remote-SSH, WSL or
a Dev Container, **everything runs on the remote machine**: the extension host, `calu ide`, the
calu server and the sessions; uv and calu are installed there too. Only the webviews are drawn
on your computer.

The extension starts `calu ide` and nothing else. Sessions run in `calu serve`, which you start
in a terminal (**calu: Start calu Server**): with tmux or screen it keeps running after VSCode
closes. Passwords the server needs (sudo, the calu user password) are typed into that terminal.
The chat itself asks for the calu user password at most once per window, and never if it is
empty.

A workspace with several root folders gets one chat per local root folder, up to eight. Each
chat has its own `calu ide`, which runs in its folder and attaches to that folder's session.

- A row of tabs below the text area names the folders. A click on a tab shows that folder's
  chat. Switching does not redraw the chat; it stays as you left it.
- The chat follows the active editor: open a file of another folder, and that folder's chat
  comes into view. The side bar and the keyboard focus are left alone.
- The pin at the end of the row keeps the current chat in view while you edit files of other
  folders.
- A tab blinks while its session waits for you (a steady highlight if your system reduces
  motion). The view's badge counts the waiting decisions of all folders. A notification
  "the session in <folder> needs you" has "Show", which brings that chat into view.
- All chats share one password prompt: when several need the password at once, you are asked
  once.

With one root folder there is one chat and no row of tabs.

### Remembered sessions

Each chat remembers the last session it was attached to. The workspace keeps it per root
folder.

- The chat forgets it only when you choose **Detach**. A lost connection, a stopped bridge or
  a failed attempt to attach does not make it forget.
- Each attach or new session replaces it. If calu resumed the session as a new one, the new
  one is remembered.
- After a window reload, and whenever the bridge connects again (after the password, after
  **Retry**), the chat tries the remembered session first, then the folder's running session.
- If the session stopped and a calu server runs, the bridge resumes its conversation in a new
  session.
- If nothing could be attached, the chat asks. A card names the session and says why. It
  offers **Restart it** (try again; with a running server the conversation is resumed),
  **New session** (a blank session in this folder), the running sessions and **Resume a
  stored conversation…**. If no server answered, the card says so; start the server with the
  card above it, then choose **Restart it**.
- While a locked chat waits for the password, it has not failed yet: it tries again after the
  unlock.
- A chat that asks and is not in view marks its tab like a waiting decision. The badge still
  counts only the waiting decisions.
- With several root folders: once one chat has attached a session, the chats that failed
  because no server answered try their remembered session again by themselves.

## What the chat shows

- **Earlier turns** of a resumed, forked or rewound conversation stand above the session's own
  output, under "Earlier in this conversation". They come from calu's record: your messages,
  each step with its decision and the checker's summary, and Claude's answers; thinking and
  diffs are not recorded. "Rewind" and "Fork from here" work on recorded messages too. The
  first message of a conversation has nothing before it, so both are disabled there.
- A session cut from another one is named "fork of <name>" or "rewind of <name>"; rename it
  with `/rename`.
- **A message to a background subagent** (written in its tab) is shown in that tab; Main only
  notes "Sent to subagent <name>". The main agent relays the text.
- **Closing a subagent tab.** A tab whose subagent has finished, failed or stopped has a
  "×". Click it, middle-click the tab, or press Delete on the focused tab. A tab with an open
  decision or held steps cannot be closed. The tab is hidden in this chat only; the session
  and its record keep the subagent. The menu "N finished" has the same "×" on each entry and
  "Close all finished".
- **Restoring closed tabs.** While tabs are closed, the bar ends with "N closed". Its menu
  reopens one tab or all of them ("Restore all"). A click on the subagent's row in Main
  reopens its tab too. A closed tab comes back by itself when its subagent runs again or
  needs a decision. Closed tabs stay closed after a reload; each session keeps its own.
- **Slow steps say what they do** from the click on: a spinner line names the step
  ("Checking the setup…", "Checking the password and connecting to the database…",
  "Attaching to <name>…", "Listing the sessions…", "Restoring the conversation…"). The session
  dropdown shows the same text, and its button's dot pulses. While calu connects or attaches,
  the controls that would start another attach, start or fork are disabled until the step
  ends, for at most 60 seconds. A step that has not answered by then no longer blocks them:
  the chat says which step did not answer and that the controls work again. The step itself
  is not cancelled; a late answer is still handled. Restoring the conversation alone disables
  no control and has no time limit. If the
  earlier turns cannot be read, the chat says so.
- **New session** shows at once that the calu server is asked, with **Cancel**; after three
  seconds without an answer it says that no server may be running and offers **Start calu
  server** while the request keeps waiting.
- **If the bridge (`calu ide`) stops**, open approval cards stay open and say "connection lost"
  (nothing was decided). **Restart bridge** attaches to the same session again and continues
  the transcript; the session list appears only if that session is gone.
- **If the calu server stops**, the chat says "The calu server stopped" with **Start server**
  (a terminal with the server command, as "Open terminal with this command") and **Retry**.
  The last session's transcript stays readable, greyed under "Session ended". Its open cards
  become one line "Session ended" each, since nothing can decide them any more.
- **When a server runs again**, the chat attaches as at the start. The server counts as
  running again after **Retry**, or after the chat's own check. That check runs every 10
  seconds while the chat is visible and every 30 seconds otherwise. The chat attaches to the
  same session if it still runs. Otherwise it attaches to the session of the workspace, and
  if there is none, it offers a new one.
- **A loss for another reason**, such as a revoked token or a refused connection, keeps
  "connection lost" with **Attach again**.
- **"Waiting for you"** under the transcript counts from the time the session gives for the
  oldest open step, so a window reload, a bridge restart or a reattach does not start it again.
- **Approval cards** keep Allow and Deny at the lower edge of the view while a long card
  scrolls.
- **Honesty mode**: the menu (off, track, enforce before commits, enforce) stores
  `honesty.mode` in calu's settings; the running session
  reads the change and the chip follows. If the session does not report the stored mode, the
  chip shows both ("stored: track").
  Below the modes, "Check my own saves" stores `honesty.check_human_edits`: each save you make
  in this editor is then checked for honesty like an edit of Claude's (one checker call per
  save). It is disabled while the mode is off.
- **Ask Claude to fix the marks**: this entry of the honesty menu sends Claude a chat message
  that lists the open marks (file, unit and reason; at most 20, then "and N more"). It asks
  Claude to make name, documentation and code agree for each mark and to say which of them it
  changed. The message shows in the chat like one you typed and waits in the queue while
  Claude works. The entry is disabled while there is no open mark.
- **Add Comment for Claude** (context menu of an editor or a diff): the comment shows in the
  chat as your message, with the label "Comment on <path>:<lines>" above it. It shows as soon
  as the session accepted it. Until Claude has read it, a note below it says so. A comment
  Claude has read is part of the conversation's record and is shown again after a reload.
- **Ask Claude About This** (Ctrl+Alt+A, or the context menu of an editor): a question about
  the selected lines, or the cursor's line, of a file in a root folder. A thread opens at the
  lines, and its reply box takes the question. The thread then shows the question and the
  answer, which is rewritten while it grows; a line in italics says what the session does ("Reading
  src/app.py"). A place the answer names, such as `src/app.py:12`, is a link to that line.
  The thread's reply box sends a follow-up question. Its title has "Stop the Answer" while
  an answer is written and "Close the Question" always.

  The answer does not come from the session in the chat. `calu ide` starts a Claude Code of
  its own that can only read (DOCUMENTATION.md, "Questions about code: a session that can
  only read"). It needs no attached session and no `calu serve`.

  | Setting | Default | Meaning |
  |---|---|---|
  | `calu.codeQuestion.model` | `opus` | the model that answers |
  | `calu.codeQuestion.effort` | empty | the reasoning effort; empty is Claude Code's default |
  | `calu.codeQuestion.lookups` | on | the session may ask VSCode's language features: definition, references, implementations, hover, symbols |
- **Honesty graph**: "Graph" next to the Honesty chip shows the honesty state in place of the
  transcript; a second click, a click on a tab or a new approval card shows the chat again. A
  node is a unit of code. The colour and the border say what state the unit is in (table
  below). Each state also has its own sign, explained under "Legend". The session is asked for
  the graph only while it is open.
- **Honesty graph gestures**: a click opens the source. A right click (or the context-menu
  key, or Shift+F10) offers "Mark as honest", "Mark as dishonest…" and "Open the source".
  Drag to pan. Ctrl and the scroll wheel zoom.

  | Colour | Border | Meaning |
  |---|---|---|
  | Red | | dishonest |
  | Yellow | | changed and unverified |
  | Orange | strong | to judge again |
  | Orange | thin | a caller of a dishonest unit |
  | Green | | just settled |
- **Usage panel**: a click on the context chip below the message field asks the session
  (`usage.panel`) and shows the 5-hour and weekly limits as Claude Code reported them, each
  with the time of the report or "not reported yet by Claude Code", the plan's limits when
  Claude Code can read them, Claude Code's own `/usage` text, the cost and the context fill.
  The request makes no model call and starts no turn. **Ask again** repeats it.
- **Status bar** (off by default): the session asks Claude on a schedule what it is doing
  right now and why. The toggle button next to the side-question button switches it, and so
  does `/statusbar`. The newest answer shows above the activity line with its time. `/statusbar on` and
  `/statusbar off` switch it; `/statusbar <text>` switches it on with your own instructions;
  `/statusbar 5 <text>` renews it after every 5 interactions (messages, Claude's texts,
  thinking blocks and tool calls), `/statusbar 2m <text>` or `/statusbar 30s <text>` every 2
  minutes or 30 seconds. Each update is a side question: it costs one model call over the
  conversation, and Claude and the checkers never see it. `DOCUMENTATION.md` has the bounds
  and the rules of the schedule.
- **Images**: up to 4 per message, at most 5 MB each (what a session accepts); a larger one is
  refused with a message and nothing is sent. A click on a thumbnail shows the image large.
- **Text direction**: invisible characters that reorder text (right-to-left override and the
  like) are shown as placeholders such as `⟦RLO⟧`, so a command or file name reads as it is
  stored. Arabic and Hebrew text reads right to left as usual.

## Spectator mode

The eye button in the chat view's title bar follows the agents' changes in the diff editor
(requirement 110). A click goes Off → Edits → Git diffs → Off; **calu: Spectator Mode...**
picks one. The mode belongs to the window: it starts Off and is never stored.

| Mode | Shows, for each change of the attached sessions |
|---|---|
| Off | nothing |
| Edits | the diff the edit checkers saw: an edit tool's before and after, or a file a shell command changed ("changed by a command") |
| Git diffs | the file against git HEAD, at the changed lines; several waiting changes of one file are shown once. A file outside a git repository, or a new file HEAD does not have, shows its edit diff instead |

The diffs open one after the other as preview tabs, without taking the focus, each for at
least `calu.spectator.minSeconds` (6). When the time is up and another one waits, the tab
closes and the next one opens; the last one stays open. The spectator never closes a tab you
keep (double click, an edit) or pin, a tab with unsaved changes, or a tab of the same file or
diff that was open before it showed the entry. Closing a tab yourself shows the next diff at
once. Only changes from
the moment the mode is on are shown, not those an attach replays.

When `calu.spectator.maxQueue` (20) diffs wait, the agents' next approved edits, commands and
subagent starts wait until every waiting diff was shown; the chat shows them as held. `0`
never holds. Switching to Off, closing the window or losing the connection ends the hold.

With `calu.spectator.showReads` on (off by default), the spectator also shows the files the
agents read. They are not shown as diffs: the file opens with the lines that were read
selected, in the middle of the editor. calu finds the reads in the `Read` tool's calls and in
shell commands that print lines of a file: `sed -n '10,20p' F`, `head`, `tail`,
`awk 'NR>=3 && NR<=9' F`, `cat`, `nl`, also after `cd` and through a pipe such as
`cat -n F | sed -n 5,9p`. The lines are worked out from the command, so they are a good
guess, not a measurement. Each read is shown at least `calu.spectator.readMinSeconds` (3).
Reads wait in the same queue as the diffs but never hold the agents. When more than 20 reads
wait, the oldest waiting read is dropped.

## Install

1. Install the extension (`calu.vsix`, built with `npm run package`).
2. If calu is missing on the workspace machine, the chat view offers **Install calu**: uv is
   installed first if needed (official script from astral.sh, into `~/.local/bin`), then
   `uv tool install --python 3.14 <calu.install.source>`. **calu: Update calu** runs
   `uv tool upgrade calu`.
3. Claude Code (`claude`) is only checked, never installed: see
   <https://docs.anthropic.com/en/docs/claude-code>.
4. `calu serve --sudo` needs calu installed for root; **calu: Show Root Installation Command**
   shows the command to run in a terminal. The extension does not run it.

## Settings of the editor (`calu.*`)

`calu.command`, `calu.install.source`, `calu.server.sudo`, `calu.server.insecure`,
`calu.server.extraArgs`, `calu.chat.showThinking`, `calu.chat.escalationSound`,
`calu.spectator.minSeconds`, `calu.spectator.maxQueue`, `calu.spectator.showReads`,
`calu.spectator.readMinSeconds`. Everything about
calu itself is stored in calu's database and edited in **calu: Open Settings**. That dialog
also shows the four `calu.spectator.*` settings, in the card "Spectator mode (this editor)".
A change there is stored in VSCode's user settings, not in calu's database.

## Development

    npm install            # once
    npm run gen:protocol   # after changes of calu's session protocol (needs uv)
    npm run check-types
    npm run test:unit      # vitest, pure modules only
    npm run build          # dist/extension.js, dist/webview.js, dist/settings.js
    npm run package        # calu.vsix
    scripts/test-in-docker.sh   # unit and integration tests in a real VSCode under xvfb (Docker)

Layout: `src/shared/*.ts`, `src/rpc.ts`, `src/caluCommand.ts`, `src/commentPayload.ts` and
`src/bridgeProtocol.ts` import no `vscode` and hold the logic (unit-tested). The other files in
`src/` are thin wrappers around the VSCode API. `webview/` holds the two webview scripts.
`test/integration/` holds the integration tests (`@vscode/test-cli`, `.vscode-test.mjs`) and
the scripted session they attach to; `docs/TESTING.md` says what they cover.

License: GPL-2.0-only (see `LICENSE` and `LICENSE.md` at the repository root).
