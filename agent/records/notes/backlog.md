# Backlog

Work and ideas that are not in the next steps of `agent/records/HANDOFF.md`. Each entry
says who asked, when, and where the detail is. "Record" below means
`handoff-until-2026-12-01.md`, the handoff as it stood until that day; the quoted section
names are its headings.

## Scheduled after the honesty work

1. **Temporary rules, step 6: the documentation.** Steps 1 to 5 are built and tried in the
   Cua desktop. `DOCUMENTATION.md` still lacks the `/rule` commands, `calu rule`, the
   settings pane and card, the rule field of the escalation dialogs and
   `built_in_rules.*`; the extension specs lack the new protocol fields. Design:
   `temporary-rules-design.md`.
2. **Stopping and resuming sessions** (the owner's report of 2026-11-27): "Did you test
   and improve session stop and resume behavior? Both if an escalation times out or when a
   calu serve process was ended and started again, sessions in the IDE had issues to
   resume. I sometimes got this to work, but it was not smooth, and it's not clear to me
   why some methods worked while others refused to. There are a lot of ways to resume
   sessions, and this is also confusing."
   - The web session list has "history", "chat", "live" and "resume". The difference
     between "chat" and "live" is not clear, and "resume" never worked for the owner.
   - In the IDE a session is picked from a dropdown by its id. The IDE offers to start the
     server, which the owner does not want there: their `calu serve` runs in tmux.
   - To do: test an escalation timeout (D282) and a restarted `calu serve` in the Cua
     desktop with the VSCode chat and the web interface; reduce the ways to resume to few
     that always work; name sessions so that a person recognises them; never offer to
     start the server where one runs or is started by hand.

## Asked for by the owner, not scheduled

| What | When | Detail |
|---|---|---|
| Subagent task notifications and result handbacks shown as formatted text, not as XML; the whole context after a compaction stays visible | 2026-11-27 | Record, "Backlog (the owner, 2026-11-27): subagent messages as formatted text" |
| A stronger advisor model for honesty the small model is unsure about (HONEST, DISHONEST or UNSURE, with a budget) | 2026-11-27 | Record, "a stronger advisor model"; the appeal of requirement 67 is the related, scheduled piece |
| Tool documentation for the checkers: a description of each tool and its parameters, treated as untrusted text | 2026-11-20 | Record, "Tool documentation for the checkers" |
| Claude Code as a whole inside namespaces, as hardening without root; three spikes first | 2026-11-19 | Record, "Claude Code as a whole inside namespaces" |
| macOS support | 2026-11-19 | Record, "macOS support", lists what ties calu to Linux |
| Checker instructions per project, with a global default | 2026-11-20 | The owner: later, after everything works |
| Development channels between agents on one machine | 2026-11-12 | Decided against for now; record, item 11 of "What was done, item by item" |
| A git browser bundled with the web interface (today it links into the project's own git browser); a schema per database user | 2026-11-12 | `REQUIREMENTS.md`, soft goals 6 and 7 |
| Honesty F4: fewer spurious users of a changed unit (strings, comments, unreachable units in TS/JS) | 2026-12-05 | `honesty-worktree-misattribution.md`, section 4; requirement 108 |
| Honesty F5: stable ids, so that units to judge again can clear | 2026-12-05 | Same note, section 4 |
| Honesty F7: late notes only for findings on code the session wrote, never for another checkout | 2026-12-05 | Same note, section 6 |
| Changes blamed on the wrong agent: built in commit 34d728d9, in `calu.write_log`. Two points are open, in the next two rows | 2026-12-05 | `checker-notes-attribution.md`, section 7 and "Built:"; tests in `tests/unit/test_write_log.py` and `test_write_attribution.py` |
| Attribution, open: no run with a real Claude Code shows that a subagent reads the context attached to its tool call | 2026-12-05 | `test-plan.md`, AO13 to AO15 |
| Attribution, open: a command in another worktree was blamed for an edit in the main checkout. The cause is not found. One guess: the command's worktree was seconds old, calu's registry did not list it yet, and calu then counts such a command for the main checkout | 2026-12-05 | `checker-notes-attribution.md`, "Built:" |
| Honesty hardening, low priority by the owner's word. Only an agent that works against calu on purpose reaches the five items below | 2026-12-05 | `review-honesty-per-checkout.md`, "Hardening, low priority"; `honesty-per-checkout-design.md`, section 6 |
| Hardening: a worktree directory replaced by a symbolic link moves the checkers' read root | 2026-12-05 | Same |
| Hardening: worktree names reach text for a person unescaped | 2026-12-05 | Same |
| Hardening: a file made untracked and ignored runs unjudged with the default exclusions | 2026-12-05 | Same |
| Hardening: the language servers' sandbox does not hide calu's private directories. `calu_private_paths()` returns unexpanded `~` paths; one line | 2026-12-05 | Same |
| Hardening: `confined` falls back to an unsandboxed start, and `calu doctor` starts programs it finds | 2026-12-05 | Same |
| A commit that holds left-out files is certified, and those files count as reviewed also after the exclusion settings are switched off (review finding S5). A fix would store per certified commit which files were left out | 2026-12-05 | `honesty-per-checkout-design.md`, section 6 |
| `calu.run` stops a session at its own end without a time limit, so a stop that hangs blocks the shutdown of `calu serve` | 2026-12-05 | `review-honesty-scope.md`, S7; PLAN D337 |

**An idea, not on the backlog** (the owner, 2026-11-20: it needs planning with them
first): capability requests instead of an all-or-nothing sandbox, with nono as a candidate
engine. Notes: record, "Capability requests instead of an all-or-nothing sandbox".

## Reported and not investigated

- Under `honesty.mode` "enforce" a read-only shell command (`grep`, `sed -n`) that names a
  git-ignored file (`node_modules/`, `.venv/`) makes calu watch the file. calu then
  reports the file as changed by the command and records a dishonesty mark, which blocks
  every run and commit. The owner, 2026-12-02: a bug of the honesty checking. The
  evidence, the cause as far as the code shows it, and the regression tests to write are
  in `cases/honesty-mark-on-read-ignored-file.md`.
- An empty calu user password made `calu web` ask for a separate password and
  `calu serve --sudo --web` fail to start (the owner, 2026-11-26).
- `tests/unit/test_protocol_side_usage.py::test_the_usage_panel_reads_claude_codes_usage_without_a_turn`
  fails with an extra `session.state` event when it runs after other tests. Alone it
  passes. `uv run pytest tests/unit -q -k pane -p no:randomly` fails every time, also on
  the commit `8306387` of 2026-12-01, so the cause is the order of the tests, not timing
  and not a change of that day.
- Three browser tests failed once each under load and pass alone. They assert right after
  a click without waiting for a condition. Record, item 7 of "What was done, item by item".

## Built, never run for real

- RDS with IAM authentication (`docs/TESTING.md` item 26); rootless Docker; the Bedrock
  path of the automatic model choice.
- `calu acp` driven by a real editor (Zed, JetBrains).
- Publishing to PyPI: `release.yml` is inert until the owner creates the PyPI project and
  the `pypi` GitHub environment.
- The hand checks of `docs/TESTING.md` that only a person can do. The record lists which
  were open on 2026-11-20 (items 30 to 32, 46, 48, 49).

## Smaller work that needs no decision

- `src/calu/cli.py` should become a package with one module per command group.
- A checker's model and limits live in two stores (the configuration for the four route
  checkers, the `checker_types` row for the others).
- The terminal clients and the PyCharm plugin have no pause button, no "Send now" and
  "Retract", no honesty graph and no list of the code to judge again.
- `/trust` for a worktree in the web interface; a checker cannot mark files of a worktree
  outside the project.
- A save through the file sync of `calu ide` (PyCharm over SSH) is still named as a running
  command's change: `files.user_edit` would have to carry the hash of the content it is
  about to write. Also: an editor opened on a subfolder reports paths relative to that
  subfolder (`_report_user_edit` in src/calu/ide/bridge.py).
- The length guard of the checker instructions has allowances for the generated-code
  sections and the owner's AI-slop rule. A checker suggested shortening the sections
  instead; not weighed yet.
- `calu container join` stores the `user` login for root only. The container-setup skill and
  DOCUMENTATION.md ("In a dev container") copy the encrypted entry into the unprivileged
  user's store after the join. An option of the join itself (for example `--login-for dev`)
  would make the extra step unnecessary and repeat it at every join. A sudo-capable `dev` as
  the container's default user (`calu container create --user dev --sudo`, `USER dev`) was
  discussed with the owner on 2026-12-09 as the simpler arrangement; not designed yet.
