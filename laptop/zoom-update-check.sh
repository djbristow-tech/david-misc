#!/bin/bash
# Say whether Zoom has a newer Linux .deb than the one installed.
#
#   zoom-update-check.sh            print the result
#   zoom-update-check.sh --notify   also pop up a desktop notification when
#                                   there's an update (for the systemd timer)
#
# Zoom has no apt repository for Linux, so `apt upgrade` never updates it.
# Its latest-download link, https://zoom.us/client/latest/zoom_amd64.deb,
# redirects to https://cdn.zoom.us/prod/<version>/zoom_amd64.deb, so the
# redirect target names the latest version without downloading anything.
#
# Output, one line:
#   NEW: zoom <latest> (installed <installed>): <deb url>
#   OK: no newer Zoom release (installed <installed>)
# The URL must be exactly https://cdn.zoom.us/prod/<version>/zoom_amd64.deb,
# reached over HTTPS only, before it's printed or put in a notification.
# Exit 0 either way; 1 if Zoom isn't installed or the latest version can't be
# worked out (network down, redirect changed shape); 2 for usage errors.
# A notification that can't be shown (no desktop session) is reported on
# stderr but doesn't change the exit status.

set -uo pipefail

LATEST_URL=${ZOOM_LATEST_URL:-https://zoom.us/client/latest/zoom_amd64.deb}
me=${0##*/}

# The package's state alone ("installed"), not ${Status}: that also carries
# the selection, so a held package reads "hold ok installed".
installed_version() {
    local status
    status=$(dpkg-query -W -f='${db:Status-Status} ${Version}' zoom 2>/dev/null) || return 1
    [[ $status == "installed "?* ]] || return 1
    echo "${status#installed }"
}

# Follow the redirect with HEAD requests only; print the final URL.
latest_url() {
    curl -fsSIL --proto =https --proto-redir =https --max-time 30 \
        -o /dev/null -w '%{url_effective}' "$LATEST_URL"
}

# GNOME (and any freedesktop notification server) over the session bus;
# libnotify-bin's notify-send isn't installed on the laptop, gdbus is.
notify() {
    local body=$1
    gdbus call --session --dest org.freedesktop.Notifications \
        --object-path /org/freedesktop/Notifications \
        --method org.freedesktop.Notifications.Notify \
        "'Zoom'" 0 "'zoom'" "'Zoom update available'" "'${body//\'/}'" \
        '@as []' '@a{sv} {}' 0 >/dev/null
}

main() {
    local do_notify=0 installed url latest
    case ${1:-} in
        '') ;;
        --notify) do_notify=1 ;;
        *) echo "usage: $me [--notify]" >&2; return 2 ;;
    esac
    (( $# <= 1 )) || { echo "usage: $me [--notify]" >&2; return 2; }

    if ! installed=$(installed_version); then
        echo "$me: zoom is not installed (dpkg package 'zoom')" >&2
        return 1
    fi
    if ! url=$(latest_url) || [[ -z $url ]]; then
        echo "$me: couldn't reach $LATEST_URL" >&2
        return 1
    fi
    if [[ $url =~ ^https://cdn\.zoom\.us/prod/([0-9]+(\.[0-9]+)+)/zoom_amd64\.deb$ ]]; then
        latest=${BASH_REMATCH[1]}
    else
        echo "$me: unexpected download URL $url (wanted https://cdn.zoom.us/prod/<version>/zoom_amd64.deb; did Zoom change its links?)" >&2
        return 1
    fi

    if dpkg --compare-versions "$latest" gt "$installed"; then
        echo "NEW: zoom $latest (installed $installed): $url"
        if (( do_notify )) && ! notify "Zoom $latest is out (installed: $installed). Download: $url"; then
            echo "$me: couldn't show a desktop notification" >&2
        fi
    else
        echo "OK: no newer Zoom release (installed $installed)"
    fi
    return 0
}

main "$@"
exit
