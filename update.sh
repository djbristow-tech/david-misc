#!/bin/bash
set -euo pipefail

# --- Colors (only if stdout is a TTY and term supports colors) ---
if [[ -t 1 ]] && tput colors &>/dev/null && (( $(tput colors) >= 8 )); then
    RED=$(tput setaf 1)
    GREEN=$(tput setaf 2)
    BOLD=$(tput bold)
    RESET=$(tput sgr0)
else
    RED="" GREEN="" BOLD="" RESET=""
fi

info() { echo "${BOLD}==> $*${RESET}"; }
ok()   { echo "${GREEN}==> $*${RESET}"; }
err()  { echo "${RED}==> $*${RESET}" >&2; }

has() { command -v "$1" &>/dev/null; }

info "Update started: $(date '+%Y-%m-%d %H:%M:%S %Z')"

failed=()

run_step() {
    local name="$1"; shift
    info "$name"
    # Temporarily disable 'set -e' so we can capture failures and continue.
    set +e
    "$@"
    local rc=$?
    set -e
    if (( rc == 0 )); then
        ok "$name — done"
    else
        err "$name — failed (exit $rc)"
        failed+=("$name")
    fi
}

# --- Package Managers ---
if has brew; then
    run_step "Homebrew: update"   brew update
    run_step "Homebrew: upgrade"  env HOMEBREW_NO_ASK=1 brew upgrade </dev/null
    run_step "Homebrew: cleanup"  brew cleanup --prune=30
fi

if has apt-get; then
    run_step "APT: update"        sudo apt-get update
    run_step "APT: full-upgrade"  sudo apt-get -y full-upgrade
    run_step "APT: autoremove"    sudo apt-get -y autoremove
    run_step "APT: clean"         sudo apt-get -y clean
fi

if has dnf; then
    run_step "DNF: upgrade"       sudo dnf -y upgrade
    run_step "DNF: autoremove"    sudo dnf -y autoremove
fi

if has pacman; then
    run_step "Pacman: upgrade"    sudo pacman -Syu --noconfirm
fi

# --- Language-level Package Managers ---
# Global npm packages: show what's outdated, update, then list exactly what
# changed (npm's own "changed N packages" counts dependencies too, so it says
# much the same every run).
npm_update_globals() {
    local before after line pkg name rc=0
    declare -A old=()
    before=$(npm ls -g --depth=0 2>/dev/null | tail -n +2)
    # `npm outdated` exits 1 when anything is outdated; that isn't a failure here.
    # Its stderr is deliberately NOT redirected, so a registry/network error
    # still shows up even though the exit code is ignored.
    npm outdated -g || true
    npm update -g || rc=$?
    after=$(npm ls -g --depth=0 2>/dev/null | tail -n +2)
    while read -r line; do
        pkg=${line##* }; [[ -n $pkg ]] && old[${pkg%@*}]=${pkg##*@}
    done <<< "$before"
    local changed=0
    while read -r line; do
        pkg=${line##* }; [[ -z $pkg ]] && continue
        name=${pkg%@*}
        if [[ -z ${old[$name]+x} ]]; then
            echo "  added   $name ${pkg##*@}"; changed=1
        elif [[ ${old[$name]} != "${pkg##*@}" ]]; then
            echo "  updated $name ${old[$name]} -> ${pkg##*@}"; changed=1
        fi
    done <<< "$after"
    (( changed )) || echo "  no top-level npm packages changed"
    return $rc
}

if has npm; then
    run_step "npm: update globals" npm_update_globals
fi

if has rustup; then
    run_step "Rust: rustup update" rustup update
fi

if [ -d "$HOME/.local/go" ]; then
    run_step "Go: update" bash -c '
        set -euo pipefail
        current=$(~/.local/go/bin/go env GOVERSION)
        json=$(curl -fsSL "https://go.dev/dl/?mode=json")
        latest=$(echo "$json" | python3 -c "import sys,json; print(json.load(sys.stdin)[0][\"version\"])")
        if [ "$current" = "$latest" ]; then
            echo "Go already up to date ($current)"
            exit 0
        fi
        echo "Updating Go $current -> $latest"
        case "$(uname -m)" in
            x86_64)  goarch=amd64 ;;
            aarch64) goarch=arm64 ;;
            *)       echo "Unsupported arch: $(uname -m)"; exit 1 ;;
        esac
        filename="${latest}.linux-${goarch}.tar.gz"
        sha256=$(echo "$json" | python3 -c "
import sys, json
goarch = sys.argv[1]
d = json.load(sys.stdin)
for f in d[0][\"files\"]:
    if f[\"os\"] == \"linux\" and f[\"arch\"] == goarch and f[\"kind\"] == \"archive\":
        print(f[\"sha256\"])
        break
" "$goarch")
        curl -fsSL --http1.1 "https://dl.google.com/go/$filename" -o /tmp/go-update.tar.gz
        echo "$sha256  /tmp/go-update.tar.gz" | sha256sum -c
        rm -rf ~/.local/go
        tar -C ~/.local -xzf /tmp/go-update.tar.gz
        rm /tmp/go-update.tar.gz
        ~/.local/go/bin/go version
    '
fi

if [ -d /usr/local/texlive ]; then
    tlmgr_bin=$(find /usr/local/texlive -name tlmgr 2>/dev/null | sort | tail -1)
    if [ -n "$tlmgr_bin" ]; then
        run_step "TeX Live: update"          "$tlmgr_bin" update --self --all
    fi
fi

if has claude; then
    run_step "Claude Code: update" claude update
fi

if has flatpak; then
    run_step "Flatpak: update"    flatpak update -y
fi

if has snap; then
    run_step "Snap: refresh"      sudo snap refresh
fi

# --- Upstream source releases (datadisk/check-source-releases.sh, via its
# ~/bin symlink; only where it exists) ---
# The checker prints "NEW: <pkg> <version> (have <old>)" for packages with a
# newer upstream release and "MISSING: ..." for an installed version with no
# kept tarball; those lines are repeated in the summary.
notices=()
check_source_releases() {
    local out rc=0 line
    out=$("$HOME/bin/check-source-releases.sh") || rc=$?
    [[ -n $out ]] && echo "$out"
    while IFS= read -r line; do
        [[ $line == NEW:* || $line == MISSING:* ]] && notices+=("$line")
    done <<< "$out"
    return $rc
}

if [[ -x $HOME/bin/check-source-releases.sh ]]; then
    run_step "Source releases: check" check_source_releases
fi

# --- Summary ---
echo ""
for n in "${notices[@]}"; do
    info "$n"
done
if (( ${#failed[@]} == 0 )); then
    ok "All updates completed successfully."
else
    err "The following steps failed:"
    for f in "${failed[@]}"; do
        err "  - $f"
    done
    exit 1
fi
