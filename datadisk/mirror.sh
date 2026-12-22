#!/bin/bash
# Mirror rsync archives into /data/mirrors/<name>.
#
#   mirror.sh <name>...     run each named mirror in turn
#   mirror.sh --all         run every mirror in turn (alphabetical order)
#   mirror.sh --resume      run whatever earlier runs started but didn't finish
#   mirror.sh               show the mirrors and their sources (also --list)
#   mirror.sh --help        explain the options (also -h)
#
# /data is a VHDX attached at Windows logon (systemd automount). Before each
# transfer, cd into the mirror root (which triggers the mount) and require that
# the device mounted exactly at /data is the data disk's UUID; findmnt/lsblk
# show no UUID for a regular user under WSL, so compare against the
# /dev/disk/by-uuid link instead. Each mirror is one module into its own folder
# with nothing nested, so --delete only ever prunes that mirror.
#
# --resume: every run adds its mirrors to a pending list (STATE_FILE) before it
# starts, and each mirror comes off the list when its rsync succeeds. So the
# list survives a failed rsync, Ctrl-C, a closed terminal or a reboot. Each run
# holds a shared lock; --resume needs it exclusively to start, so it can't pick
# up mirrors another run is still working on. Runs may overlap, but each
# mirror's folder is locked during its transfer: a run that reaches a mirror
# another run is updating waits, whichever state file either one uses.
#
# Exit 0 if every mirror succeeded; 1 if an rsync failed or the disk check
# failed (either way the batch stops there, so the error stays the last thing
# on screen; after an rsync failure it also lists the mirrors after the failed
# one that didn't run), if --resume found another run active, or if the pending
# list or a lock couldn't be read or written; 2 for usage errors. A mirror that
# can't be queued isn't transferred; one that succeeds but can't be taken off
# the list stays on it, and the batch carries on and exits 1 at the end.
#
# The whole script runs from main(), which bash parses completely before it
# starts, so editing this file during a long mirror can't change what's running.

set -uo pipefail

MIRROR_ROOT=${MIRROR_ROOT:-/data/mirrors}
DATA_MOUNT=${DATA_MOUNT:-/data}
STATE_FILE=${MIRROR_STATE:-${XDG_STATE_HOME:-$HOME/.local/state}/mirror.sh/pending}
[[ $STATE_FILE == /* ]] || STATE_FILE=$PWD/$STATE_FILE     # the script changes directory
DATA_UUID=9b598cd3-8791-4059-97ad-2ba9f6f930d7
DATA_DEVICE=${DATA_DEVICE:-/dev/disk/by-uuid/$DATA_UUID}

# name -> rsync options and source. Every mirror also gets --delete.
declare -A MIRRORS=(
    [alpha]='-avP ftp.funet.fi::ftp/pub/mirrors/alpha.gnu.org/gnu/'
    [cpan]='-avP ftp.funet.fi::CPAN'
    # RIT (Rochester, NY): about 1.5x funet's speed for CTAN in a 2026-12-21 test.
    [ctan]='-avP mirrors.rit.edu::CTAN/'
    [gnu]='-avP ftp.funet.fi::ftp/pub/mirrors/ftp.gnu.org/pub/gnu/'
    # The archive's own rsync service; funet's copy stopped updating in Nov 2023.
    [if-archive]='-avP rsync://rsync.ifarchive.org/if-archive/'
    [rtfm]='-avP ftp.funet.fi::ftp/pub/mirrors/rtfm.mit.edu/pub/'
    # The server lists its top directory as mode 0644. Copied as is, that leaves
    # a folder rsync can't enter (exit 3), so make every directory 755.
    [netlib]='-avP --chmod=D755 netlib.org::netlib'
    [rfc]='-avzP ftp.rfc-editor.org::rfc-ed-all'
    # Active drafts only; expired ones drop out. rfc-editor.org no longer has
    # an internet-drafts module (2026-12-20).
    [internet-drafts]='-avzP rsync.ietf.org::internet-drafts'
    # Source only: bin/ (prebuilt Windows/macOS packages) was 461 of 654 GiB
    # on 2026-12-21. Funet has no CRAN copy; this is CRAN's master server.
    [cran]='-avzP --exclude=/bin/ cran.r-project.org::CRAN'
)

usage() {
    echo "usage: ${0##*/} <name>... | --all | --resume | --list | --help" >&2
    echo "mirrors: $(printf '%s\n' "${!MIRRORS[@]}" | sort | tr '\n' ' ')" >&2
}

show_help() {
    cat <<EOF
usage: ${0##*/} <name>... | --all | --resume | --list | --help

Keep rsync mirrors of software archives in $MIRROR_ROOT/<name>.

  <name>...    run each named mirror in turn
  --all        run every mirror in turn (alphabetical order)
  --resume     run whatever earlier runs started but didn't finish
  --list       show the mirrors and their sources (also with no arguments)
  -h, --help   show this help

A batch stops at the first mirror that fails. --resume runs pending mirrors in
alphabetical order, including any left over from earlier runs.

mirrors: $(printf '%s\n' "${!MIRRORS[@]}" | sort | paste -sd ' ')
EOF
}

data_disk_ok() {
    cd "$MIRROR_ROOT" 2>/dev/null &&
        [[ "$(findmnt -n -M "$DATA_MOUNT" -t ext4 -o SOURCE)" -ef "$DATA_DEVICE" ]]
}

require_data_disk() {
    data_disk_ok && return 0
    echo "${0##*/}: $DATA_MOUNT is not the data disk (not mounted?); not mirroring $1 or anything after it" >&2
    return 1
}

# The pending list, one known mirror per line, sorted. No file means an empty
# list; a file that can't be read is an error, never an empty list.
pending() {
    local text name
    [[ -e $STATE_FILE || -L $STATE_FILE ]] || return 0
    text=$(cat -- "$STATE_FILE") || return 1
    while read -r name; do
        if [[ -n $name && -n ${MIRRORS[$name]+x} ]]; then echo "$name"; fi
    done <<< "$text" | sort -u
}

# update_pending add|remove <name>...: rewrite the list in one step (rename),
# under a lock so that two runs can't lose each other's changes. On any failure
# the old list stays as it was and the result is nonzero.
update_pending() {
    local action=$1; shift
    (
        flock 8 || exit 1
        list=$(pending) || exit 1
        if [[ $action == add ]]; then
            list=$(printf '%s\n' "$list" "$@" | sed '/^$/d' | sort -u) || exit 1
        else
            for name; do
                list=$(sed "/^$name\$/d" <<< "$list") || exit 1
            done
        fi
        printf '%s' "${list:+$list$'\n'}" > "$STATE_FILE.new" &&
            mv -f -- "$STATE_FILE.new" "$STATE_FILE"
    ) 8> "$STATE_FILE.lock"
}

main() {
    local names=() name i spec rc list dest resume='' status=0
    if (( $# == 0 )) || [[ $1 == --list ]]; then
        for name in $(printf '%s\n' "${!MIRRORS[@]}" | sort); do
            printf '%-16s %s -> %s/%s\n' "$name" "${MIRRORS[$name]}" "$MIRROR_ROOT" "$name"
        done
        return 0
    elif [[ $1 == -h || $1 == --help ]]; then
        show_help
        return 0
    elif [[ $1 == --all ]]; then
        (( $# == 1 )) || { echo "${0##*/}: --all takes no names" >&2; usage; return 2; }
        mapfile -t names < <(printf '%s\n' "${!MIRRORS[@]}" | sort)
    elif [[ $1 == --resume ]]; then
        (( $# == 1 )) || { echo "${0##*/}: --resume takes no names" >&2; usage; return 2; }
        resume=1
    else
        names=("$@")
    fi
    for name in "${names[@]}"; do
        [[ -n ${MIRRORS[$name]+x} ]] || { echo "${0##*/}: unknown mirror '$name'" >&2; usage; return 2; }
    done
    mkdir -p "${STATE_FILE%/*}" || return 1
    # fd 9 stays open (rsync inherits it), so the lock lasts as long as the run.
    exec 9> "$STATE_FILE.running" || return 1
    if [[ $resume ]]; then
        flock -n -x 9; rc=$?
        if (( rc == 1 )); then
            echo "${0##*/}: another mirror.sh is still running; not resuming" >&2
            return 1
        elif (( rc != 0 )); then
            echo "${0##*/}: can't lock $STATE_FILE.running" >&2
            return 1
        fi
        list=$(pending) || { echo "${0##*/}: can't read $STATE_FILE; not resuming" >&2; return 1; }
        [[ $list ]] || { echo "${0##*/}: nothing to resume"; return 0; }
        mapfile -t names <<< "$list"
        echo "${0##*/}: resuming: ${names[*]}"
    fi
    flock -s 9 || { echo "${0##*/}: can't lock $STATE_FILE.running" >&2; return 1; }
    update_pending add "${names[@]}" ||
        { echo "${0##*/}: can't update $STATE_FILE; nothing run" >&2; return 1; }
    for i in "${!names[@]}"; do
        name=${names[i]}
        # Checked before every transfer, not once: a batch can run for hours,
        # and --delete into an absolute path must never land anywhere but the
        # data disk. If it's gone or changed, stop the whole batch.
        require_data_disk "$name" || return 1
        # One run at a time per destination. The lock (fd 7) is on the folder
        # itself, so it holds between runs with different state files too.
        dest=$MIRROR_ROOT/$name
        if ! { mkdir -p -- "$dest" && exec 7< "$dest"; }; then
            echo "${0##*/}: can't open $dest; stopping" >&2
            return 1
        fi
        flock -n 7; rc=$?
        if (( rc == 1 )); then
            echo "${0##*/}: another run is updating $name; waiting for it"
            flock 7; rc=$?
        fi
        (( rc == 0 )) || { echo "${0##*/}: can't lock $dest; stopping" >&2; return 1; }
        # Another run that finished this mirror has taken it off the list.
        update_pending add "$name" ||
            { echo "${0##*/}: can't update $STATE_FILE; stopping before $name" >&2; return 1; }
        # Either lock may have been waited for, so check again right before the
        # transfer: the disk, and that $dest is still the folder locked on fd 7
        # (one renamed and recreated meanwhile wouldn't be covered by the lock).
        require_data_disk "$name" || return 1
        if ! [[ $dest -ef /dev/fd/7 ]]; then
            echo "${0##*/}: $dest was replaced while locking it; stopping" >&2
            return 1
        fi
        read -r -a spec <<< "${MIRRORS[$name]}"
        (( ${#names[@]} > 1 )) && echo "=== $name"
        # spec is options then the source; --delete and the destination are common.
        rsync "${spec[@]:0:${#spec[@]}-1}" --delete "${spec[-1]}" "$dest"
        rc=$?
        if (( rc != 0 )); then
            echo "${0##*/}: $name failed (rsync exit $rc); stopping" >&2
            (( i + 1 < ${#names[@]} )) && echo "${0##*/}: not run: ${names[*]:i+1}" >&2
            echo "${0##*/}: to continue: ${0##*/} --resume" >&2
            return 1
        fi
        update_pending remove "$name" || {
            echo "${0##*/}: warning: $name succeeded but is still in $STATE_FILE" >&2
            status=1
        }
        exec 7>&-
    done
    return "$status"
}

main "$@"; exit
