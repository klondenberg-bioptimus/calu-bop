---
name: container-setup
description: Set up calu to run inside a Docker container or a devcontainer for a project, step by step, from choosing the container to the running server. Use when the person wants calu in a container.
---

# calu in a container

calu runs inside the container (`calu serve`, its sessions, Claude Code); its database stays
on the host, as calu's local PostgreSQL in Docker, which the container reaches over the
Docker network `calu`. The container stays up (`--restart unless-stopped`).

## Your situation

- You run in `calu wizard`: plain Claude Code, not supervised by calu. The person approves
  every command and every write. Before each command, say in one line what it does.
- **Never ask for, read, type or store a password or a key**: not the calu user password,
  not a sudo password, not an API key. Do not look into `/etc/calu`, `/var/lib/calu`,
  `~/.config/calu` or `.env` files. Give the person the exact command for a step that needs
  one, to run in a terminal of their own, and wait until they say it is done.
- Steps that are always the person's: `calu setup`, `calu container join`, `calu keys set`,
  typing the password into the server's tmux session, `calu login` in the container (it
  opens a browser sign-in), `calu project add`, and anything with `sudo`.
- **Sudo.** Your system prompt says what `calu wizard` found at its start: whether calu's
  login is root's, and whether this account may use Docker. Give every line the person
  runs in the form it says, from the first one on. When calu's login is root's, the host's
  commands that use the login or the database need `sudo` (`sudo calu container join NAME`,
  `sudo calu keys set ...`, `sudo calu db migrate`), and the ones that use only Docker do
  not. A command inside the container (`docker exec ...`) runs as the container's user and
  never needs sudo for calu's login. Without that note in the system prompt, `calu doctor`
  tells it: "credentials: none in this account; calu runs as root here" means root's login.
  The error "There is no calu login on this machine" from a host command means it lacked
  `sudo`; never answer it with `calu setup` without sudo, which would create a second
  database.
- Ask one question at a time, with your recommendation first and why.

## 1. Look at what is there (read-only)

```bash
calu --version
calu doctor                       # what is installed; reports a missing credential store
docker info --format '{{.ServerVersion}}'
calu container status             # the host's containers; "joined" = on calu's network
calu container status NAME --json # one container: mounts, users, programs, calu, logins, server
```

Also look at the project: `.devcontainer/devcontainer.json`, a compose file, a Dockerfile,
`git remote -v`.

If `calu doctor` reports no credential store or no database: the person runs
`calu setup --database docker` (with `sudo` for calu installed as root) first.

## 2. Decide with the person

| Question | Options | Recommend |
|---|---|---|
| Which container | an existing one from `status`; a devcontainer of the project; a new one from calu's image | what the person already works in |
| Who runs Claude Code | root only; root and an unprivileged user (calu as root, Claude Code as the user) | the user: the operating system keeps it away from calu's login and keys, and files it writes in the mounted folder stay the person's |
| Claude Code's sandbox | on: the container needs `seccomp`, `systempaths` (and on AppArmor hosts `apparmor`) unconfined, which makes it less isolated from the host; off: no such options, and the project needs `claude.sandbox.enabled` false | on |
| The project folder | an existing checkout; a git repository to clone; an empty folder | - |

A devcontainer: calu has no command for it yet that survives a rebuild. Start the
devcontainer (VSCode "Reopen in Container" or `devcontainer up`), then treat the running
container as an existing one (step 3 on). After every rebuild the person runs
`calu container join NAME` again. Its sandbox needs the options above in `runArgs` or the
compose file's `security_opt`; an existing container cannot get them without a rebuild.

## 3. The container

A new one (builds calu's image: Ubuntu 24.04 with uv, git, curl, tmux; nothing of calu or
Claude Code):

```bash
calu container create NAME --folder ~/projects/shop [--clone URL] [--mount /projects/shop] \
    [--user dev [--uid UID --gid GID]] [--no-sandbox-support]
```

The uid and gid default to the folder's owner; the mount to `/projects/<folder name>`. It
also creates the volume `NAME-home` for the home of the user Claude Code runs as.

An existing one: it must run (`docker start NAME`, after asking). One on the host's network
(`docker inspect -f '{{.HostConfig.NetworkMode}}' NAME` says `host`) cannot join calu's
network; join leaves that step out and gives it the login for 127.0.0.1, where it reaches
the database as the host does. `calu container status` does not show it as "joined". For an unprivileged user
that is missing, use the owner of the project folder on the host (`stat -c '%u:%g' DIR`):

```bash
calu container add-user NAME dev --uid UID --gid GID
docker exec -u dev NAME test -w /projects/shop && echo writable
```

## 4. Join: the person's step

```bash
calu container join NAME        # sudo calu container join NAME when calu's login is root's
```

It asks for the calu user password, connects the container to the network, installs calu
there in the host's version, offers bubblewrap and socat (yes), stores the login and runs
`calu doctor` inside. The host's version means the same repository and the same commit as
the host's calu, a fork included: both use one database, so they must agree on its schema.
`calu upgrade --dry-run` on the host shows the repository and branch; `calu --version` the
commit. The container must be able to clone that repository (a private fork needs git
credentials there).

When the host's calu comes from a local checkout, join says so. Then name the repository the
checkout was pushed to and the host's commit, not another repository's `main`:
`--calu-source <the checkout's GitHub URL> --calu-ref <the commit of calu --version>`. The
commit must be pushed there. After an upgrade on the host, join again: it installs the new
commit.

`calu doctor` run as root in a container with the sandbox options can say that bubblewrap
cannot create a sandbox; as an unprivileged user it can. Whether Claude Code's sandbox
starts as root there is not tested yet: say so when the person chose root only.

## 5. What the server needs

```bash
calu container install NAME tmux             # if status does not list tmux
calu container status NAME --json            # "logins": Claude Code per user
```

- Claude Code's login, the person's step: `docker exec -it NAME calu login --user USER`
  (USER is `root` for root only).
- Checker keys: calu reads them from its database. If `calu doctor --keys` on the host names
  none, the person runs `calu keys set ANTHROPIC_API_KEY` (or `calu keys import`) on the host.

## 6. The server

```bash
calu container serve NAME --user USER --projects /projects
```

It starts `calu serve` detached in the tmux session `calu`, where it waits for the password.
The person attaches, types it, waits for the start lines, and detaches with Ctrl-b d:

```bash
docker exec -it NAME tmux attach -t calu
```

`calu container serve NAME --status` says "running", "ended" (the window keeps its last
output) or "none"; `--stop` ends it with Ctrl-C and closes the session. After a restart of
the container the server is not running: it needs the password again.

## 7. Optional: ask about each

- **Register the project**, the person's step (asks the password):
  `docker exec -it -w /projects/shop NAME calu project add . --name shop`. An unregistered
  folder's sessions reach nothing on the network.
- **A start script under version control**, e.g. `scripts/calu-container.sh`: the
  `calu container create` line with this project's choices, followed by the person's steps
  as comments. No password, key or token in it. Commit only when the person asks.
- **The editor**: VSCode attaches with "Dev Containers: Attach to Running Container"; calu's
  extension is installed in the container's window from a `.vsix` built from calu's source
  (`extensions/vscode`: `npm ci && npm run package`).
- **Language servers** for calu's honesty checks: the language's server installed in the
  container (for Python `basedpyright`, e.g. as a dev dependency of the project). calu finds
  it in the project's tools or on the path; `honesty.language_servers` names another one.
- **The code-honesty skill**: every calu session gets it already. Copy it into the project
  (`.claude/skills/honest-code/`, from the path this session's instructions name) only when
  the person also wants it in Claude Code sessions without calu.

## 8. At the end

Tell the person, with the real names filled in:

```bash
docker exec -it NAME tmux attach -t calu           # the server; detach with Ctrl-b d
docker exec -it -w /projects/shop NAME calu start  # a session
docker exec -it [-u USER] NAME bash                # a shell
```

After an update of calu on the host: `calu db migrate`, then `calu container join NAME`
again (both the person's). Removing everything (ask first):
`docker rm -f NAME && docker volume rm NAME-home`; the project folder on the host stays.
