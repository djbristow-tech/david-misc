#!/bin/bash
# Mirror rsync archives into /data/mirrors/<name>.
#
#   mirror.sh <name>...     run each named mirror in turn
#   mirror.sh --all         run every mirror in turn (alphabetical order)
#   mirror.sh               show the mirrors and their sources (also --list)
#
# /data is a VHDX attached at Windows logon (systemd automount). Before each
# transfer, cd into the mirror root (which triggers the mount) and require that
# the device mounted exactly at /data is the data disk's UUID; findmnt/lsblk
# show no UUID for a regular user under WSL, so compare against the
# /dev/disk/by-uuid link instead. Each mirror is one module into its own folder
# with nothing nested, so --delete only ever prunes that mirror.
#
# Exit 0 if every mirror succeeded; 1 if an rsync failed or the disk check
# failed (either way the batch stops there, so the error stays the last thing
# on screen; after an rsync failure it also lists the mirrors after the failed
# one that didn't run); 2 for usage errors.
#
# The whole script runs from main(), which bash parses completely before it
# starts, so editing this file during a long mirror can't change what's running.

set -uo pipefail

MIRROR_ROOT=${MIRROR_ROOT:-/data/mirrors}
DATA_MOUNT=${DATA_MOUNT:-/data}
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
    # a folder rsync can't enter (exit 3), so give the owner rwx on directories.
    [netlib]='-avP --chmod=Du+rwx netlib.org::netlib'
    [rfc]='-avzP ftp.rfc-editor.org::rfc-ed-all'
    # Active drafts only; expired ones drop out. rfc-editor.org no longer has
    # an internet-drafts module (2026-12-20).
    [internet-drafts]='-avzP rsync.ietf.org::internet-drafts'
    # Source only: bin/ (prebuilt Windows/macOS packages) was 461 of 654 GiB
    # on 2026-12-21. Funet has no CRAN copy; this is CRAN's master server.
    [cran]='-avzP --exclude=/bin/ cran.r-project.org::CRAN'
)

usage() {
    echo "usage: ${0##*/} <name>... | --all | --list" >&2
    echo "mirrors: $(printf '%s\n' "${!MIRRORS[@]}" | sort | tr '\n' ' ')" >&2
}

data_disk_ok() {
    cd "$MIRROR_ROOT" 2>/dev/null &&
        [[ "$(findmnt -n -M "$DATA_MOUNT" -t ext4 -o SOURCE)" -ef "$DATA_DEVICE" ]]
}

main() {
    local names=() name i spec rc
    if (( $# == 0 )) || [[ $1 == --list ]]; then
        for name in $(printf '%s\n' "${!MIRRORS[@]}" | sort); do
            printf '%-16s %s -> %s/%s\n' "$name" "${MIRRORS[$name]}" "$MIRROR_ROOT" "$name"
        done
        return 0
    elif [[ $1 == --all ]]; then
        (( $# == 1 )) || { echo "${0##*/}: --all takes no names" >&2; usage; return 2; }
        mapfile -t names < <(printf '%s\n' "${!MIRRORS[@]}" | sort)
    else
        names=("$@")
    fi
    for name in "${names[@]}"; do
        [[ -n ${MIRRORS[$name]+x} ]] || { echo "${0##*/}: unknown mirror '$name'" >&2; usage; return 2; }
    done
    for i in "${!names[@]}"; do
        name=${names[i]}
        # Checked before every transfer, not once: a batch can run for hours,
        # and --delete into an absolute path must never land anywhere but the
        # data disk. If it's gone or changed, stop the whole batch.
        if ! data_disk_ok; then
            echo "${0##*/}: $DATA_MOUNT is not the data disk (not mounted?); not mirroring $name or anything after it" >&2
            return 1
        fi
        read -r -a spec <<< "${MIRRORS[$name]}"
        (( ${#names[@]} > 1 )) && echo "=== $name"
        # spec is options then the source; --delete and the destination are common.
        rsync "${spec[@]:0:${#spec[@]}-1}" --delete "${spec[-1]}" "$MIRROR_ROOT/$name"
        rc=$?
        if (( rc != 0 )); then
            echo "${0##*/}: $name failed (rsync exit $rc); stopping" >&2
            (( i + 1 < ${#names[@]} )) && echo "${0##*/}: not run: ${names[*]:i+1}" >&2
            return 1
        fi
    done
    return 0
}

main "$@"; exit
