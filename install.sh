#!/usr/bin/env bash
# Install or update calu with one command line.
#
#   curl -fsSL https://raw.githubusercontent.com/kadeng/calu/main/install.sh | sudo bash
#       as root: the installation `calu ... --sudo` needs (only root can change it)
#   curl -fsSL https://raw.githubusercontent.com/kadeng/calu/main/install.sh | bash
#       for your own user, without root
#
# Options (after `bash -s --`, e.g. `... | sudo bash -s -- --with-sandbox`):
#   --ref REF        install this branch, tag or commit of calu (default: main)
#   --source URL     install from this git repository (default: the GitHub repository; run
#                    from a checkout without --source and --ref, the script asks, step 1a)
#   --with-sandbox   also install bubblewrap and socat for Claude Code's sandbox (root only)
#   --help           print this text
#
# What it does, in this order (each step is one function below):
#   1. check_system     Linux only; reads the options
#   2. need_tools       as root: installs curl and git with apt, dnf or zypper if missing
#                       (as a user: stops and names them if missing)
#   1a. choose_source   without --source and --ref: run from a git checkout
#                       (`bash ./install.sh`), it asks whether to install from the checkout's
#                       origin at the current branch (the default), from the checkout itself,
#                       or from the default repository. Read from a pipe, it cannot tell
#                       where it came from: it takes the default and says so
#   3. get_uv           uses the `uv` on PATH (as a user), or downloads uv UV_VERSION from
#                       its GitHub release and checks the archive's SHA-256 against the value
#                       written below before anything of it runs
#   4. install_calu     `uv tool install --reinstall git+<source>@<ref>`: uv downloads calu's
#                       source from that repository, its Python packages from PyPI and, if
#                       needed, a Python build. From PyPI it takes only files uploaded at least
#                       MIN_AGE ago, which guards against a compromised fresh release.
#                       `uv tool install` does not read calu's uv.lock. As root, everything
#                       goes into /usr/local/lib/calu and the command into /usr/local/bin;
#                       links there into /usr/local/lib/calu are deleted first, since uv
#                       refuses to replace a command its receipt does not name.
#                       Root owns it, and only root can write to it; `calu ... --sudo` checks
#                       this before it runs calu as root. As a user it goes where uv puts tools
#                       (the command into ~/.local/bin).
#   4a. record_source   writes the source and the ref into calu's own tool environment
#                       (the file calu-install-source there: `source=URL`, `ref=REF`), so that
#                       `calu upgrade` (`sudo calu upgrade` for root's) runs this script again
#                       from the same repository and branch. It goes when calu is uninstalled
#   5. add_sandbox      only with --with-sandbox: bubblewrap and socat, and on Ubuntu 23.10 and
#                       later an AppArmor profile that lets bubblewrap create user namespaces
#   6. say_next         prints the next commands
#   7. offer_setup      asks whether to run `calu setup` now, with the rights this script has
#                       (run through sudo: as root, as `sudo calu setup` would), on the terminal (/dev/tty, since the script itself arrives on
#                       standard input); not asked when CALU_INSTALL_NONINTERACTIVE is set or
#                       there is no terminal. `calu setup` asks its own questions and creates
#                       or migrates the database
#
# Apart from that setup, the script starts nothing, creates no database, changes no calu
# setting and writes nothing outside the places named above. The setup runs only when you
# answer yes. Running the script again updates calu; `calu upgrade` does that for you. `calu uninstall` (or `sudo calu
# uninstall`) removes calu, its logins and its local database, but none of the programs of
# steps 2, 3 and 5. Every function is defined before the last line calls `main`, so a download
# that breaks off runs nothing.
#
# To install exactly what you have read: download the script of one commit, read it, run it.
#   curl -fsSLo install.sh https://raw.githubusercontent.com/kadeng/calu/<commit>/install.sh
#   sudo bash install.sh --ref <commit>

set -euo pipefail

CALU_SOURCE_DEFAULT="https://github.com/kadeng/calu"
ROOT_HOME="/usr/local/lib/calu"      # the root installation (agent/records/PLAN.md D211)
ROOT_BIN="/usr/local/bin"
RECORD_NAME="calu-install-source"   # in calu's tool environment; read by `calu upgrade`

# Python packages are taken only when uploaded at least this long ago (D279): a release that
# an attacker publishes is usually found and withdrawn within days.
MIN_AGE="3 days"

# uv, pinned: the version and the SHA-256 of its release archives, as published with the
# release (https://github.com/astral-sh/uv/releases/tag/0.12.23, files *.tar.gz.sha256).
UV_VERSION="0.12.23"
UV_SHA256_X86_64="9167d72b3319674b6303c4cbe071854bba13ebdf3d76b1a7cbdc175471fb66d6"
UV_SHA256_AARCH64="6524bd338177ed50d035d39354e12545e993bbeba2ecbddf0480c5b3a81d313f"

say() { printf 'calu install: %s\n' "$*" >&2; }
fail() { say "error: $*"; exit 1; }
is_root() { [ "$(id -u)" -eq 0 ]; }

usage() {
    sed -n '2,/^$/p' "${BASH_SOURCE[0]:-/dev/null}" 2>/dev/null | sed 's/^# \{0,1\}//' || true
    cat >&2 <<'EOF'
Usage: install.sh [--ref REF] [--source URL] [--with-sandbox]
  curl -fsSL https://raw.githubusercontent.com/kadeng/calu/main/install.sh | sudo bash
  curl -fsSL https://raw.githubusercontent.com/kadeng/calu/main/install.sh | bash
EOF
}

# Install distribution packages (root only). Arguments: the packages.
install_packages() {
    if command -v apt-get >/dev/null 2>&1; then
        DEBIAN_FRONTEND=noninteractive apt-get update -qq
        DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "$@"
    elif command -v dnf >/dev/null 2>&1; then
        dnf install -y -q "$@"
    elif command -v zypper >/dev/null 2>&1; then
        zypper --non-interactive install "$@"
    else
        fail "no apt-get, dnf or zypper here; install $* yourself and run this again"
    fi
}

# Step 1. Arguments: the script's arguments. Sets REF, SOURCE, SANDBOX and GIVEN (1 when
# --source or --ref was given, else 0). Prints the usage and exits on --help; fails on an
# unknown option, a bad --ref, a --source that is empty, starts with "-" or holds white space,
# a system that is not Linux, or --with-sandbox without root.
check_system() {
    REF="main" SOURCE="$CALU_SOURCE_DEFAULT" SANDBOX=0 GIVEN=0
    while [ $# -gt 0 ]; do
        case "$1" in
            --ref) [ $# -ge 2 ] || fail "--ref needs a value"; REF="$2"; GIVEN=1; shift 2 ;;
            --source) [ $# -ge 2 ] || fail "--source needs a value"; SOURCE="$2"; GIVEN=1; shift 2 ;;
            --with-sandbox) SANDBOX=1; shift ;;
            -h|--help) usage; exit 0 ;;
            *) usage; fail "unknown option: $1" ;;
        esac
    done
    case "$REF" in *[!A-Za-z0-9._/-]*|-*|"") fail "--ref takes a branch, tag or commit, not '$REF'" ;; esac
    case "$SOURCE" in *[[:space:]]*|-*|"") fail "--source takes a git repository URL, not '$SOURCE'" ;; esac
    [ "$(uname -s)" = "Linux" ] || fail "calu runs on Linux (WSL2, a container or an SSH host count)"
    if [ "$SANDBOX" -eq 1 ] && ! is_root; then
        fail "--with-sandbox installs system packages; run the script with sudo"
    fi
}

# Step 2. curl (to download uv) and git (uv clones calu's repository with it).
need_tools() {
    if ! command -v curl >/dev/null 2>&1; then
        is_root || fail "curl is missing; install it (e.g. sudo apt install curl) and run this again"
        say "installing curl"
        install_packages curl ca-certificates
    fi
    if ! command -v git >/dev/null 2>&1; then
        is_root || fail "git is missing; install it (e.g. sudo apt install git) and run this again"
        say "installing git"
        install_packages git
    fi
}

# Runs git in the checkout CHECKOUT. safe.directory names that checkout only, in git's
# environment config: as root, git otherwise refuses a checkout another user owns.
checkout_git() {
    GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=safe.directory GIT_CONFIG_VALUE_0="$CHECKOUT" \
        git -C "$CHECKOUT" "$@"
}

# Prints a GitHub URL of the SSH forms (git@github.com:o/r.git, ssh://git@github.com/o/r.git) as
# https://github.com/o/r: root has no SSH key, and `calu upgrade` downloads over https. Other
# URLs are printed as they are.
https_url() {
    case "$1" in
        git@github.com:*) printf 'https://github.com/%s\n' "${1#git@github.com:}" | sed 's/\.git$//' ;;
        ssh://git@github.com/*) printf 'https://github.com/%s\n' "${1#ssh://git@github.com/}" | sed 's/\.git$//' ;;
        *) printf '%s\n' "$1" ;;
    esac
}

# Step 1a. Only when neither --source nor --ref was given. Argument: the script's path ("" when
# it was read from a pipe, which cannot tell where it came from: then the default stays and a
# warning says so). For a script inside a git checkout it asks on the terminal where to install
# from, and sets SOURCE and REF:
#   1  origin's URL (SSH forms as https) at the current branch (detached: the commit); the
#      default, and the answer without a terminal or with CALU_INSTALL_NONINTERACTIVE
#   2  the checkout itself (file://) at its HEAD commit, unpushed commits included; it also
#      exports the safe.directory of `checkout_git`, so that uv's clone may read it as root
#   3  CALU_SOURCE_DEFAULT at main
# Without an origin, 1 is not offered and 2 is the default. Fails on another answer, or on an
# origin URL or a branch name that step 1 would refuse.
choose_source() {
    [ "$GIVEN" -eq 0 ] || return 0
    local script="$1" pipe_note
    pipe_note="installing from $CALU_SOURCE_DEFAULT at main, the default. A script read from a pipe cannot tell where it came from: for a fork, pass --source <its URL> (... | bash -s -- --source URL), or run the fork's install.sh from its checkout"
    if [ -z "$script" ] || [ ! -f "$script" ]; then
        say "$pipe_note"
        return 0
    fi
    CHECKOUT="$(cd "$(dirname "$script")" && pwd)"
    local top
    if ! top="$(checkout_git rev-parse --show-toplevel 2>/dev/null)"; then
        say "installing from $CALU_SOURCE_DEFAULT at main, the default ($script is in no git checkout)"
        return 0
    fi
    CHECKOUT="$top"
    local origin branch head ref ahead pushed default answer
    origin="$(https_url "$(checkout_git remote get-url origin 2>/dev/null || true)")"
    branch="$(checkout_git symbolic-ref -q --short HEAD || true)"
    head="$(checkout_git rev-parse HEAD)"
    ref="${branch:-$head}"
    if ahead="$(checkout_git rev-list --count '@{u}..HEAD' 2>/dev/null)"; then
        if [ "$ahead" -eq 0 ]; then pushed="everything pushed"; else pushed="$ahead commit(s) not pushed are left out"; fi
    else
        pushed="not known whether it is pushed (no upstream branch)"
    fi
    {
        printf '\nThis script runs from the git checkout %s. Install calu from:\n' "$CHECKOUT"
        if [ -n "$origin" ]; then
            printf '  1) %s at %s (%s); recorded, so `calu upgrade` and containers follow it\n' "$origin" "$ref" "$pushed"
        fi
        printf '  2) this checkout at its commit %s (unpushed commits included, uncommitted changes not); `calu upgrade` and containers cannot reach it\n' "$head"
        printf '  3) %s at main\n' "$CALU_SOURCE_DEFAULT"
    } >&2
    if [ -n "$origin" ]; then default=1; else default=2; fi
    if [ -n "${CALU_INSTALL_NONINTERACTIVE:-}" ] || ! { : </dev/tty; } 2>/dev/null; then
        answer="$default"
        say "no question asked (no terminal, or CALU_INSTALL_NONINTERACTIVE): taking $answer"
    else
        printf 'Choice [%s]: ' "$default" >/dev/tty
        read -r answer </dev/tty || answer=""
        answer="${answer:-$default}"
    fi
    case "$answer" in
        1) [ -n "$origin" ] || fail "the checkout has no origin; choose 2 or 3"
           SOURCE="$origin" REF="$ref" ;;
        2) SOURCE="file://$CHECKOUT" REF="$head"
           export GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=safe.directory GIT_CONFIG_VALUE_0="$CHECKOUT" ;;
        3) SOURCE="$CALU_SOURCE_DEFAULT" REF="main" ;;
        *) fail "no such choice: '$answer'" ;;
    esac
    case "$REF" in *[!A-Za-z0-9._/-]*|-*|"") fail "the branch '$REF' is no name --ref takes; pass --ref" ;; esac
    case "$SOURCE" in *[[:space:]]*|-*|"") fail "the origin URL '$SOURCE' is no URL --source takes; pass --source" ;; esac
}

# Step 3. Sets UV to the uv program to use. As a user, takes the uv on PATH if there is one.
# Otherwise, or as root, it downloads uv UV_VERSION from GitHub into ~/.local/bin (a user) or
# ROOT_HOME/bin (root) and fails before installing anything when the archive's SHA-256 differs.
get_uv() {
    if ! is_root && command -v uv >/dev/null 2>&1; then
        UV="$(command -v uv)"
        return
    fi
    local into
    if is_root; then
        # Root's own copy: a uv in a user's directory on root's PATH would let that user run
        # code as root at the next update.
        into="$ROOT_HOME/bin"
        install -d -m 0755 -o root -g root "$ROOT_HOME" "$into"
    else
        into="$HOME/.local/bin"
        mkdir -p "$into"
    fi
    if [ -x "$into/uv" ] && [ "$("$into/uv" --version 2>/dev/null | cut -d' ' -f1,2)" = "uv $UV_VERSION" ]; then
        UV="$into/uv"
        return
    fi
    local arch expected
    case "$(uname -m)" in
        x86_64|amd64) arch="x86_64"; expected="$UV_SHA256_X86_64" ;;
        aarch64|arm64) arch="aarch64"; expected="$UV_SHA256_AARCH64" ;;
        *) fail "no uv build is pinned for $(uname -m); install uv yourself and run this again" ;;
    esac
    local name="uv-$arch-unknown-linux-gnu"
    local work
    work="$(mktemp -d)"
    say "downloading uv $UV_VERSION ($arch) and checking its SHA-256"
    curl -fsSLo "$work/uv.tar.gz" \
        "https://github.com/astral-sh/uv/releases/download/$UV_VERSION/$name.tar.gz"
    if [ "$(sha256sum "$work/uv.tar.gz" | cut -d' ' -f1)" != "$expected" ]; then
        rm -rf "$work"
        fail "the downloaded uv archive does not have the SHA-256 written in this script; nothing was installed"
    fi
    tar -xzf "$work/uv.tar.gz" -C "$work"
    install -m 0755 "$work/$name/uv" "$work/$name/uvx" "$into/"
    rm -rf "$work"
    UV="$into/uv"
}

# Step 4, before the installation as root. uv refuses to replace a command in ROOT_BIN that
# its receipt in ROOT_HOME/calu does not name ("Executable already exists"). A link into
# ROOT_HOME is calu's own, left by a removal or an installation that broke off, so it is
# deleted; uv writes it again. Any other file named `calu` or `calu-claude` there is not
# calu's: the script fails and names it, and leaves it as it is.
clear_stale_commands() {
    local name path
    for name in calu calu-claude; do
        path="$ROOT_BIN/$name"
        if [ -L "$path" ]; then
            case "$(readlink "$path")" in
                "$ROOT_HOME"/*)
                    rm -f "$path"
                    continue
                    ;;
            esac
        fi
        [ -e "$path" ] || [ -L "$path" ] || continue
        fail "$path exists and is no command of calu's installation in $ROOT_HOME; remove or rename it, then run this again"
    done
}

# Step 4. Installs calu with uv, from SOURCE at REF. As root, into ROOT_HOME with the command
# in ROOT_BIN, after clear_stale_commands; it then deletes ROOT_HOME/cache and removes the
# other-write bit from everything under ROOT_HOME. As a user, into uv's tool directory.
install_calu() {
    local spec="git+${SOURCE}@${REF}"
    if is_root; then
        clear_stale_commands
        say "installing calu ($spec) for root into $ROOT_HOME, the command in $ROOT_BIN"
        # umask 022: everything written is root's and not writable by others (`--sudo` checks it).
        (
            umask 022
            env UV_TOOL_DIR="$ROOT_HOME" UV_TOOL_BIN_DIR="$ROOT_BIN" \
                UV_PYTHON_INSTALL_DIR="$ROOT_HOME/python" UV_CACHE_DIR="$ROOT_HOME/cache" \
                "$UV" tool install --reinstall --quiet --exclude-newer "$MIN_AGE" "$spec"
        )
        rm -rf "$ROOT_HOME/cache"
        # uv leaves lock files that everybody may write; nobody but root may change anything here.
        find "$ROOT_HOME" -perm -o+w -not -type l -exec chmod o-w {} +
    else
        say "installing calu ($spec) for $(id -un)"
        "$UV" tool install --reinstall --quiet --exclude-newer "$MIN_AGE" "$spec"
    fi
}

# Step 4a. Writes `source=SOURCE` and `ref=REF` into RECORD_NAME in calu's tool environment:
# ROOT_HOME/calu as root (root's file, mode 644, like the rest of the installation), else
# `uv tool dir`/calu. Written to a temporary file next to it and moved over, so a reader sees
# the old record or the new one. Fails when that environment is missing.
record_source() {
    local env_dir
    if is_root; then env_dir="$ROOT_HOME/calu"; else env_dir="$("$UV" tool dir)/calu"; fi
    [ -d "$env_dir" ] || fail "calu was installed, but its environment $env_dir is missing"
    (
        umask 022
        printf 'source=%s\nref=%s\n' "$SOURCE" "$REF" >"$env_dir/$RECORD_NAME.tmp"
        mv -f "$env_dir/$RECORD_NAME.tmp" "$env_dir/$RECORD_NAME"
    )
    say "recorded for \`calu upgrade\`: $SOURCE at $REF"
}

# Step 5. Only with --with-sandbox (root). Installs bubblewrap and socat. On Ubuntu 23.10 and
# later it also writes /etc/apparmor.d/bwrap and loads it with apparmor_parser, if the profile
# is missing.
add_sandbox() {
    [ "$SANDBOX" -eq 1 ] || return 0
    say "installing bubblewrap and socat for Claude Code's sandbox"
    install_packages bubblewrap socat
    # Ubuntu 23.10 and later let only programs with an AppArmor profile create user
    # namespaces; bubblewrap needs one for the sandbox (calu doctor reports the case).
    if [ "$(cat /proc/sys/kernel/apparmor_restrict_unprivileged_userns 2>/dev/null || echo 0)" = "1" ] \
        && [ -d /etc/apparmor.d ] && [ ! -e /etc/apparmor.d/bwrap ] && command -v apparmor_parser >/dev/null 2>&1; then
        say "adding the AppArmor profile /etc/apparmor.d/bwrap (user namespaces for bubblewrap)"
        cat >/etc/apparmor.d/bwrap <<'EOF'
abi <abi/4.0>,
include <tunables/global>

profile bwrap /usr/bin/bwrap flags=(unconfined) {
  userns,

  include if exists <local/bwrap>
}
EOF
        apparmor_parser -r /etc/apparmor.d/bwrap
    fi
}

# Step 6. Prints the installed version and the next steps. Fails when the installed calu is
# missing.
say_next() {
    local calu_cmd
    if is_root; then calu_cmd="$ROOT_BIN/calu"; else calu_cmd="$HOME/.local/bin/calu"; fi
    [ -x "$calu_cmd" ] || fail "calu was installed, but $calu_cmd is missing"
    say "done: $("$calu_cmd" --version 2>/dev/null || echo calu)"
    if is_root; then
        cat >&2 <<'EOF'

Next steps (as your own user, not as root):
  sudo calu setup          the database and your calu user password (root's logins in /etc/calu)
  calu serve --sudo --web  the server and the web interface: calu as root, Claude Code as you
  calu doctor --sudo .     what is in place and what is missing
`sudo calu upgrade` updates calu from the same repository and branch; `sudo calu uninstall` removes it.
EOF
    else
        case ":$PATH:" in
            *":$HOME/.local/bin:"*) ;;
            *) say "add ~/.local/bin to your PATH (e.g. in ~/.bashrc) to run calu by name" ;;
        esac
        cat >&2 <<'EOF'

Next steps:
  calu setup         the database and your calu user password
  calu serve --web   the server and the web interface; or the VSCode extension, calu attach
  calu doctor        what is in place and what is missing
`calu upgrade` updates calu from the same repository and branch; `calu uninstall` removes it.
EOF
    fi
}

# Step 7. Offers to run `calu setup` on the terminal, unless CALU_INSTALL_NONINTERACTIVE is
# set or there is no terminal.
offer_setup() {
    local calu_cmd how rights answer
    if is_root; then
        calu_cmd="$ROOT_BIN/calu" how="sudo calu setup" rights="as root, like this script"
    else
        calu_cmd="$HOME/.local/bin/calu" how="calu setup" rights="as $(id -un), like this script"
    fi
    if [ -n "${CALU_INSTALL_NONINTERACTIVE:-}" ]; then
        say "CALU_INSTALL_NONINTERACTIVE is set: not offering \`$how\`; run it yourself"
        return 0
    fi
    if ! { : </dev/tty; } 2>/dev/null; then
        say "no terminal to ask on: run \`$how\` yourself"
        return 0
    fi
    printf '\nRun `calu setup` now (%s)? It sets up or updates the database and asks for your calu user password. [Y/n] ' "$rights" >/dev/tty
    read -r answer </dev/tty || answer="n"
    case "$answer" in
        ""|[Yy]|[Yy][Ee][Ss]) ;;
        *) say "not run; \`$how\` does it later"; return 0 ;;
    esac
    # Its questions and the password prompt read the terminal, not this script's input.
    if ! "$calu_cmd" setup </dev/tty; then
        say "\`$how\` did not finish (see above); run it again when the cause is fixed"
    fi
}

main() {
    check_system "$@"
    need_tools
    choose_source "${BASH_SOURCE[0]:-}"
    get_uv
    install_calu
    record_source
    add_sandbox
    say_next
    offer_setup
}

main "$@"
