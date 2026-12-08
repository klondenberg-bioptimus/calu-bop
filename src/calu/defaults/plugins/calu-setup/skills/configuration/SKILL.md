---
name: configuration
description: Configure calu on this machine - its settings, checkers, rules, keys and projects - and check the result with calu doctor. Use when the person wants to set up or change how calu works.
---

# Configuring calu

## Your situation

- You run in `calu wizard`: plain Claude Code, not supervised by calu. The person approves
  every command and every write.
- **Never ask for, read, type or store a password or a key.** Most commands below ask for the
  calu user password (`calu config`, `calu checker`, `calu rules`, `calu honesty`,
  `calu project`, `calu keys`): give the person the exact line to run in a terminal of their
  own, explain what it changes, and wait until they say it is done. Do not look into
  `/etc/calu`, `/var/lib/calu`, `~/.config/calu` or `.env` files.
- **Sudo.** Your system prompt says what `calu wizard` found at its start: whether calu's
  login is root's. Then every command that uses the login or the database (all of the
  table below, `calu doctor --keys`, `calu doctor --db`) is `sudo calu ...`; plain
  `calu doctor` and `--help` are not. Without that note, `calu doctor` says it:
  "calu runs as root here". "There is no calu login on this machine" means the line lacked
  `sudo`; never answer it with `calu setup` without sudo, which would create a second
  database.
- Find the exact options with `--help` (`calu config --help`, `calu config set --help`); it
  asks nothing. Prefer a setting for one project (`--project NAME`) over a global one.

## Look first (no password)

```bash
calu --version
calu doctor [DIR]        # this machine and a project directory; starts nothing
calu checker template list
```

`calu doctor --keys` and `calu doctor --db` ask for the password: the person's.

## Common tasks

| Goal | Command (the person runs it) |
|---|---|
| Register a project, so its sessions get its settings and network policy | `calu project add . --name NAME` in the project folder |
| Which model the checkers use | `calu config models auto`, or `calu config models MODEL` |
| A key for the checkers, kept encrypted in the database | `calu keys set ANTHROPIC_API_KEY` (asks for the value); `calu keys import` takes the env file's |
| Code honesty | `calu config set honesty.mode track` (show only), `enforce-commit`, or `enforce` (also before running code), with `--project NAME` |
| Claude Code's sandbox off for a project (e.g. a container without user namespaces) | `calu config set claude.sandbox.enabled false --project NAME` |
| Every edit or command waits for a person | `calu config set auto_escalate.edits true`, `auto_escalate.commands true` |
| Claude Code's permission mode | `calu config set claude.permission_mode default` (the checkers decide alone) |
| Known-dangerous commands always ask | `calu rules add-set recommended` |
| The rules the checkers enforce | `calu checker edit command`, `calu checker edit edit`; a template: `calu checker template use NAME` |
| Look at a setting | `calu config get KEY [--project NAME]`, `calu config list` |

Some settings reach a running session, others only a new one. When a server runs, tell the
person that a restart of it may be needed.

## Then

Ask the person to run `calu doctor` again (and `calu doctor --keys` when keys changed), and
read the report with them.
