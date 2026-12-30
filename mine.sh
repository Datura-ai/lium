#!/bin/bash
# Lium Mine Installer & Runner
# curl -fsSL https://raw.githubusercontent.com/Datura-ai/lium-cli/main/mine.sh | bash -s -- -k <HOTKEY>
#   or, from the portal's Add Node page: ... | bash -s -- --register <TOKEN>   (adds the node to your account and waits until it is listed)

LIUM_INSTALL_HINT="Stuck? Open a ticket at discord.gg/lium → #tickets → Provider / node problem (no Discord: support@lium.io) with the error message, without your command and any token, API key, private key, seed phrase or password: we help until your node is listed."

# If running from pipe, save to temp file and re-execute
# (Preserves interactive capabilities if needed)
if [[ ! -t 0 ]] && [[ -z "$LIUM_INSTALLER_REEXEC" ]]; then
    bootstrap_error() { echo "$1"; (echo "$LIUM_INSTALL_HINT") || :; exit 1; }
    TEMP_SCRIPT=$(mktemp) || bootstrap_error "Failed to create temp file"
    trap 'rm -f "$TEMP_SCRIPT"' EXIT INT TERM
    cat > "$TEMP_SCRIPT" || bootstrap_error "Failed to write installer script"
    chmod 700 "$TEMP_SCRIPT" || bootstrap_error "Failed to make script executable"
    # The saved script starts after this block, so pass the hint to the child.
    export LIUM_INSTALLER_REEXEC=1 LIUM_INSTALL_HINT

    if { true < /dev/tty; } 2>/dev/null; then
        bash "$TEMP_SCRIPT" "$@" < /dev/tty
    else
        bash "$TEMP_SCRIPT" "$@"
    fi
    exit $?
fi

set -e

RED='\033[0;31m'
GREEN='\033[0;32m'
BLUE='\033[0;34m'
GRAY='\033[0;90m'
NC='\033[0m'

log_ok() { echo -e "${GREEN}✓${NC} $1"; }
log_err() { echo -e "${RED}✗${NC} $1"; }

# A run that works ends in `exec` and never gets here; after Ctrl-C or a dropped session $? is 0, so it is not asked.
# In a subshell: a reader that has gone away must not change the exit code
trap '(echo "$LIUM_INSTALL_HINT") || :' EXIT

LIUM_ARGS=("$@")

command_exists() { command -v "$1" >/dev/null 2>&1; }

# Try to find lium in path or common locations
find_lium() {
    command_exists lium && echo "lium" && return 0
    [[ -x "$HOME/.local/bin/lium" ]] && echo "$HOME/.local/bin/lium" && return 0
    [[ -x "/usr/local/bin/lium" ]] && echo "/usr/local/bin/lium" && return 0
    return 1
}

# Show elapsed time while waiting for background process
show_elapsed() {
    local start=$1 msg=$2 pid=$3
    while kill -0 "$pid" 2>/dev/null; do
        local elapsed=$(($(date +%s) - start))
        printf "\r${BLUE}▸${NC} %s... ${GRAY}%ds${NC}  " "$msg" "$elapsed"
        sleep 1
    done
    # Capture exit code safely to avoid set -e termination
    local exit_code=0
    wait "$pid" 2>/dev/null || exit_code=$?
    return $exit_code
}

run_with_timer() {
    local msg="$1"
    shift
    local start=$(date +%s)
    local log_file
    log_file=$(mktemp) || { log_err "Failed to create log file"; exit 1; }

    "$@" > "$log_file" 2>&1 &
    local pid=$!

    local exit_code=0
    show_elapsed "$start" "$msg" "$pid" || exit_code=$?

    local elapsed=$(($(date +%s) - start))
    if [[ $exit_code -eq 0 ]]; then
        printf "\r${GREEN}✓${NC} %s ${GRAY}(%ds)${NC}      \n" "$msg" "$elapsed"
    else
        printf "\r${RED}✗${NC} %s ${GRAY}(%ds)${NC}      \n" "$msg" "$elapsed"
        echo -e "${GRAY}--- Last 15 lines of log ---${NC}"
        tail -15 "$log_file"
        rm -f "$log_file"
        exit $exit_code
    fi
    rm -f "$log_file"
}

# A stock Ubuntu desktop has no git and no curl: uv's installer is fetched with curl, and `lium mine` step 1 clones with
# git. The Sysbox setup needs python3. Installed here, as root, before anything uses them.
OS_TOOLS=(git curl python3)
# A fresh machine often runs its own apt (unattended-upgrades) at boot: wait for it rather than fail
APT_LOCK_WAIT_S=600

# `apt-get update` takes the lists lock in one non-blocking try and DPkg::Lock::Timeout does not cover it, so the wait
# for another apt holding it is ours; any other failure stops at once. Arguments: the sudo prefix, if any.
apt_update_waiting_for_lock() {
    local deadline=$((SECONDS + APT_LOCK_WAIT_S)) out
    until out=$("$@" env LC_ALL=C apt-get update -qq 2>&1); do
        if [[ $out != *"Could not get lock"* ]] || ((SECONDS >= deadline)); then
            echo "$out" >&2
            return 1
        fi
        sleep 3
    done
}

ensure_os_tools() {
    local missing=() t
    for t in "${OS_TOOLS[@]}"; do command_exists "$t" || missing+=("$t"); done
    [[ ${#missing[@]} -eq 0 ]] && return 0
    if ! command_exists apt-get; then
        log_err "Missing: ${missing[*]}. Install them with your package manager and re-run."
        exit 1
    fi
    local sudo=()
    [[ $EUID -ne 0 ]] && sudo=(sudo)
    echo -e "${BLUE}▸${NC} Installing ${missing[*]} (needs root)..."
    apt_update_waiting_for_lock "${sudo[@]}"
    "${sudo[@]}" env DEBIAN_FRONTEND=noninteractive apt-get install -y -qq -o DPkg::Lock::Timeout="$APT_LOCK_WAIT_S" \
        "${missing[@]}" >/dev/null
    hash -r
    for t in "${missing[@]}"; do
        command_exists "$t" || { log_err "Could not install $t. Install it and re-run."; exit 1; }
    done
    log_ok "Installed ${missing[*]}"
}

install_uv() {
    # Install uv package manager (fast, better dependency resolution)
    # pipefail: without it a curl that got nothing still reads as installed
    set -o pipefail
    curl -LsSf --connect-timeout 20 https://astral.sh/uv/install.sh | sh
}

install_lium() {
    # Ensure uv is installed
    if ! command_exists uv; then
        run_with_timer "Installing uv" install_uv
        export PATH="$HOME/.local/bin:$PATH"
        hash -r
    fi

    # Install lium-cli using uv tool (isolated environment in ~/.local/bin)
    run_with_timer "Installing lium-cli" uv tool install lium.io

    # CRITICAL: Reset bash hash table to find the new command
    hash -r
}

ensure_path() {
    if [[ ":$PATH:" != *":$HOME/.local/bin:"* ]]; then
        export PATH="$HOME/.local/bin:$PATH"
    fi
    if [[ ":$PATH:" != *":$HOME/.cargo/bin:"* ]]; then
        export PATH="$HOME/.cargo/bin:$PATH"
    fi
}

main() {
    echo -e "${BLUE}══════════════════════════════════════${NC}"
    echo -e "${BLUE}     Lium Mine Installer & Runner${NC}"
    echo -e "${BLUE}══════════════════════════════════════${NC}"
    echo ""

    # Debian installs no sudo when it is set up with a root password
    if [[ $EUID -ne 0 ]] && ! command_exists sudo; then
        log_err "This install needs root, and this machine has no sudo. Log in as root (su -) and run the same command there."
        exit 1
    fi

    ensure_os_tools
    ensure_path

    if LIUM_BIN=$(find_lium); then
        log_ok "lium-cli found"
    else
        echo -e "${BLUE}▸${NC} lium-cli not found, installing via pip..."

        install_lium

        # CRITICAL: Safe assignment with error handling
        # This prevents 'set -e' from killing the script if finding the binary fails immediately
        LIUM_BIN=$(find_lium) || { log_err "Critical: Could not locate lium binary after install. Please check your PATH."; exit 1; }
    fi

    echo ""

    # Final sanity check
    if [[ -z "$LIUM_BIN" ]]; then
        log_err "Binary path is empty."
        exit 1
    fi

    # Upgrade an installed lium on every run: an older one runs an older preflight image, which refuses
    # GPU models supported since (RTX PRO 6000 Max-Q, 23 Oct 2026), and may not know --register.
    if command_exists uv; then
        # soft: a pip/pipx-installed lium is not uv's to upgrade; the --register refusal below is then what the provider reads
        echo -e "${BLUE}▸${NC} Updating lium-cli..."
        uv tool upgrade lium.io >/dev/null 2>&1 || true
        hash -r
        LIUM_BIN=$(find_lium) || LIUM_BIN="$LIUM_BIN"
    fi

    # --register needs a lium that knows the flag: an older one would treat the token as a stray argument
    # (`lium mine` passes unknown options on to the preflight image).
    if [[ " ${LIUM_ARGS[*]} " == *" --register "* || " ${LIUM_ARGS[*]} " == *" --register="* ]]; then
        if ! "$LIUM_BIN" mine --help 2>/dev/null | grep -q -- '--register'; then
            log_err "This lium ($("$LIUM_BIN" --version 2>/dev/null)) has no 'mine --register'. Upgrade it (uv tool upgrade lium.io) and re-run."
            exit 1
        fi
    fi

    # Before the start: `exec` hands signals and the exit code to lium, so nothing of this script runs after it
    (echo "$LIUM_INSTALL_HINT") || :

    # Execute lium mine
    if [[ ${#LIUM_ARGS[@]} -gt 0 ]]; then
        exec "$LIUM_BIN" mine "${LIUM_ARGS[@]}"
    else
        exec "$LIUM_BIN" mine
    fi
}

main
