#!/bin/bash
# Report new upstream releases for every package kept in /data/source.
# For each /data/source/<pkg> folder, compares the newest upstream release with
# the newest tarball kept there and prints one line:
#   NEW: <pkg> <latest> (have <local>)    a newer release exists
#   <pkg> <version> is current
#   NOTE: <pkg>: ...                      no rule for this folder, or no upstream
# bash is also checked for new official patches (bash53-NNN) for the newest
# series kept. Then the versions installed or running on this machine are
# checked against what's kept (the policy keeps those too):
#   MISSING: <pkg> <version> (<where>) has no tarball in /data/source/<pkg>
# A dated version (2.47.20260726) counts as kept only if the kept release
# tarball reports that same build date; otherwise it's a snapshot and is MISSING.
# Exit 0 unless an upstream listing can't be fetched or parsed
# (exit 1, with ERROR lines on stderr). If /data/source isn't available (other
# machines, disk not attached) it says so and exits 0.
set -uo pipefail

SRC=${SOURCE_ROOT:-/data/source}
TUHS_MIRROR=${TUHS_MIRROR:-/data/tuhs}
GNU=https://ftp.gnu.org/gnu

# How to find the newest upstream version, per package:
#   gnu:<regex>         grep the ftp.gnu.org/gnu/<pkg>/ listing; the version is
#                       what's left after stripping "<pkg>-" and the suffix
#   url:<url>|<regex>   the same against another listing
#   github:<owner/repo>|<tag prefix>   latest GitHub release tag minus prefix
#   tuhs:<module/path>[|<local>]  a file or folder (trailing /) on the TUHS
#                       rsync server, compared by an rsync dry run with <local>
#                       (relative to the package folder) or, without <local>,
#                       with the /data/tuhs mirror copy the folder came from
#   none                no upstream; reported as a NOTE
declare -A RULE=(
    [bash]='gnu:bash-[0-9]+\.[0-9]+(\.[0-9]+)?\.tar\.gz"'
    [binutils]='gnu:binutils-[0-9]+\.[0-9]+(\.[0-9]+)?\.tar\.xz"'
    [bison]='gnu:bison-[0-9]+\.[0-9]+(\.[0-9]+)?\.tar\.xz"'
    [emacs]='gnu:emacs-[0-9]+\.[0-9]+(\.[0-9]+)?\.tar\.xz"'
    [gawk]='gnu:gawk-[0-9]+\.[0-9]+(\.[0-9]+)?\.tar\.xz"'
    [gcc]='gnu:gcc-[0-9]+\.[0-9]+\.[0-9]+/"'
    [gdb]='gnu:gdb-[0-9]+\.[0-9]+(\.[0-9]+)?\.tar\.xz"'
    [glibc]='gnu:glibc-[0-9]+\.[0-9]+(\.[0-9]+)?\.tar\.xz"'
    [make]='gnu:make-[0-9]+\.[0-9]+(\.[0-9]+)?\.tar\.gz"'
    [ncurses]='gnu:ncurses-[0-9]+\.[0-9]+\.tar\.gz"'
    [byacc]='url:https://invisible-island.net/archives/byacc/|byacc-[0-9]{8}\.tgz"'
    [flex]='github:westes/flex|v'
    [wsl-kernel]='github:microsoft/WSL2-Linux-Kernel|linux-msft-wsl-'
    # /data/source/v7 is Henry Spencer's V7 tar, unpacked (verified identical
    # 2026-12-21; static since 1996).
    [v7]='tuhs:UA_Distributions/Research/Henry_Spencer_v7/v7.tar.gz'
    # /data/source/4.3bsd holds the TUHS 4.3BSD folder's 17 files (tape images,
    # tarballs, listings) plus each tarball unpacked into a subfolder.
    [4.3bsd]='tuhs:UA_Distributions/UCB/4BSD/4.3BSD/|.'
)
# Local tarball name prefix, where it isn't "<pkg>-".
declare -A LOCAL_PREFIX=([wsl-kernel]='linux-msft-wsl-')

# Installed copies to check, beyond the one on PATH (globs allowed; override
# for testing). gcc: /opt builds and Linuxbrew; ld: the system one, which
# Linuxbrew's ld shadows on PATH.
GCC_BINS=${GCC_BINS:-"gcc /opt/gcc-*/bin/gcc /home/linuxbrew/.linuxbrew/bin/gcc-[0-9]*"}
LD_BINS=${LD_BINS:-"ld /usr/bin/ld"}

if [[ ! -d $SRC ]]; then
    echo "skipped: $SRC not available"
    exit 0
fi

newest() { sort -uV | tail -n 1; }
fetch() { curl -fsSL --max-time 30 "$1"; }
rc=0
err() { echo "ERROR: $*" >&2; rc=1; }

# Newest version among <listing> entries matching <regex>, with "<pkg>-" and
# the archive suffix stripped.
from_listing() {  # pkg url regex
    local listing
    listing=$(fetch "$2") || { err "$1: cannot fetch $2"; return 1; }
    grep -oE "$3" <<< "$listing" |
        sed -E "s/^$1-//; s/(\/|\.tar\.[a-z]+|\.tgz)\"$//" | newest
}

from_github() {  # pkg owner/repo tag-prefix
    local json tag
    json=$(fetch "https://api.github.com/repos/$2/releases/latest") ||
        { err "$1: cannot fetch the latest $2 release"; return 1; }
    tag=$(python3 -c 'import json,sys; print(json.load(sys.stdin).get("tag_name",""))' <<< "$json")
    echo "${tag#"$3"}"
}

# TUHS module path -> path in the /data/tuhs mirror (wiki layout: UA_Root is
# the top, the other UA_* modules are subfolders).
tuhs_local_path() {
    local mod=${1%%/*} rest=${1#*/}
    case $mod in
        UA_Root) echo "$TUHS_MIRROR/$rest" ;;
        UA_*)    echo "$TUHS_MIRROR/${mod#UA_}/$rest" ;;
        *)       return 1 ;;
    esac
}

# Compare a TUHS file or folder (folder: trailing /) with a local copy using an
# rsync dry run (-n: nothing is written). The local copy is <local> if given
# (relative to /data/source/<pkg>, "." = the folder itself), else the matching
# path in the /data/tuhs mirror. Subfolders are ignored, so unpacked trees next
# to the tarballs don't count.
check_tuhs() {  # pkg module/path [local]
    local local_path out n
    if [[ -n ${3:-} ]]; then
        local_path="$SRC/$1/$3"
        [[ $2 == */ ]] && local_path="${local_path%/}/"
    else
        local_path=$(tuhs_local_path "$2") || { err "$1: unknown TUHS module in $2"; return; }
    fi
    if [[ ! -e $local_path ]]; then
        echo "NEW: $1: www.tuhs.org::$2 has no local copy at $local_path"; return
    fi
    out=$(timeout 120 rsync -ani --delete --no-motd --exclude='*/' \
          "www.tuhs.org::$2" "$local_path" 2>&1) ||
        { err "$1: cannot compare www.tuhs.org::$2 (${out##*$'\n'})"; return; }
    out=$(grep -E '^(>f|\*deleting|cL|cS)' <<< "$out")
    if [[ -z $out ]]; then
        echo "$1 is current (TUHS ${2%/})"
    else
        n=$(wc -l <<< "$out")
        echo "NEW: $1: $n file(s) differ from www.tuhs.org::$2: $(awk '{print $NF}' <<< "$out" | head -n 5 | tr '\n' ' ')"
    fi
}

# Newest version among the tarballs kept in /data/source/<pkg>.
local_version() {  # pkg
    local prefix=${LOCAL_PREFIX[$1]:-$1-}
    find "$SRC/$1" -maxdepth 1 -type f -name "${prefix}[0-9]*" \
        \( -name '*.tar.*' -o -name '*.tgz' \) ! -name '*.sig' ! -name '*.asc' \
        -printf '%f\n' 2>/dev/null |
        sed -E "s/^$prefix//; s/\.(tar\.[a-z]+|tgz)$//" | newest
}

# Every version kept in /data/source/<pkg>, one per line.
local_versions() {  # pkg
    local prefix=${LOCAL_PREFIX[$1]:-$1-}
    find "$SRC/$1" -maxdepth 1 -type f -name "${prefix}[0-9]*" \
        \( -name '*.tar.*' -o -name '*.tgz' \) ! -name '*.sig' ! -name '*.asc' \
        -printf '%f\n' 2>/dev/null |
        sed -E "s/^$prefix//; s/\.(tar\.[a-z]+|tgz)$//" | sort -uV
}

# The leading numeric version, without a distro suffix
# (6.18.58.1-microsoft-standard-WSL2 -> 6.18.58.1). A build date stays on
# (2.47.20260726); check_installed splits it off and checks it.
release_part() { grep -oE '^[0-9]+(\.[0-9]+)*' | head -n 1; }

# The build date a kept release reports in its version, read from the kept
# tarball itself (not an unpacked tree, which could come from another archive):
# binutils releases print BFD_VERSION_DATE (2.47 -> 2.47.20260726), ncurses
# prints NCURSES_PATCH (6.6 -> 6.6.20251230). Empty if unknown.
kept_build_date() {  # pkg version
    local archive member pattern
    case $1 in
        binutils) member=bfd/version.h; pattern='s/^#define BFD_VERSION_DATE ([0-9]+).*/\1/p' ;;
        ncurses)  member=dist.mk;       pattern='s/^NCURSES_PATCH *= *([0-9]+).*/\1/p' ;;
        *)        return 0 ;;
    esac
    archive=$(find "$SRC/$1" -maxdepth 1 -type f -name "$1-$2.tar.*" ! -name '*.sig' ! -name '*.asc' |
              sort | head -n 1)
    [[ -n $archive ]] || return 0
    tar -xOf "$archive" --occurrence=1 "$1-$2/$member" 2>/dev/null | sed -nE "$pattern" | head -n 1
}

# Trailing ".0" components don't change a version: 2.46 == 2.46.0.
same_version() { [[ $(sed -E 's/(\.0)+$//' <<< "$1") == $(sed -E 's/(\.0)+$//' <<< "$2") ]]; }

# "<version> <where>" lines for the copies of <pkg> installed or running here.
installed_versions() {  # pkg
    local b v
    case $1 in
        glibc)    command -v ldd >/dev/null && v=$(ldd --version 2>/dev/null | head -n 1 | awk '{print $NF}') &&
                      echo "$v ldd" ;;
        gcc)      for b in $GCC_BINS; do
                      [[ -x $b || $b != */* ]] || continue
                      v=$("$b" -dumpfullversion 2>/dev/null) && echo "$v $(command -v "$b")"
                  done ;;
        binutils) for b in $LD_BINS; do
                      v=$("$b" --version 2>/dev/null | head -n 1 | awk '{print $NF}' | release_part) &&
                          [[ -n $v ]] && echo "$v $(command -v "$b")"
                  done ;;
        gdb|make|bison|flex)
                  command -v "$1" >/dev/null &&
                      v=$("$1" --version 2>/dev/null | head -n 1 | awk '{print $NF}' | release_part) &&
                      [[ -n $v ]] && echo "$v $(command -v "$1")" ;;
        gawk)     command -v gawk >/dev/null &&
                      v=$(gawk --version 2>/dev/null | head -n 1 | awk '{print $3}' | release_part) &&
                      echo "$v $(command -v gawk)" ;;
        ncurses)  command -v infocmp >/dev/null &&
                      v=$(infocmp -V 2>/dev/null | awk '{print $2}' | release_part) && echo "$v infocmp -V" ;;
        emacs)    command -v emacs >/dev/null &&
                      v=$(emacs --version 2>/dev/null | head -n 1 | awk '{print $NF}') &&
                      echo "$v $(command -v emacs)" ;;
        bash)     command -v bash >/dev/null &&
                      v=$(bash -c 'echo "${BASH_VERSINFO[0]}.${BASH_VERSINFO[1]}"') &&
                      echo "$v $(command -v bash)" ;;
        byacc)    command -v byacc >/dev/null &&
                      v=$(byacc -V 2>&1 | awk '{print $NF}') && echo "$v $(command -v byacc)" ;;
        wsl-kernel) v=$(uname -r) && [[ $v == *microsoft* ]] &&
                      echo "$(release_part <<< "$v") uname -r" ;;
    esac
    return 0
}

check_installed() {  # pkg
    local kept v where k found base date kdate
    kept=$(local_versions "$1")
    while read -r v where; do
        [[ -z $v ]] && continue
        # A trailing component of 4+ digits is a build date (2.47.20260726). It
        # only counts as kept if the kept release reports that same date, so a
        # real snapshot build is never taken for the release it follows.
        base=$(sed -E 's/(\.[0-9]{4,})+$//' <<< "$v")
        date=${v#"$base"}; date=${date#.}
        found=
        while read -r k; do
            if [[ -z $k ]] || ! same_version "$base" "$k"; then continue; fi
            if [[ -z $date ]]; then
                found=1; break
            fi
            kdate=$(kept_build_date "$1" "$k")
            if [[ $kdate == "$date" ]]; then
                found=1; break
            fi
            found="date"; kdate=${kdate:-unknown}
        done <<< "$kept"
        if [[ $found == 1 ]]; then
            checked+=("$1 $v")
        elif [[ $found == date ]]; then
            echo "MISSING: $1 $v ($where) is a dated build; the kept $1 $k reports date $kdate, not $date"
        else
            echo "MISSING: $1 $v ($where) has no tarball in $SRC/$1"
        fi
    done < <(installed_versions "$1" | sort -u)
    # bash: the installed patch level must be kept too.
    if [[ $1 == bash ]] && command -v bash >/dev/null; then
        local series patch have
        read -r series patch < <(bash -c 'echo "${BASH_VERSINFO[0]}.${BASH_VERSINFO[1]} ${BASH_VERSINFO[2]}"')
        have=$(find "$SRC/bash/bash-$series-patches" -maxdepth 1 -name "bash${series//./}-[0-9][0-9][0-9]" \
               -printf '%f\n' 2>/dev/null | sed "s/^bash${series//./}-//" | newest)
        if (( patch > 0 )) && { [[ -z $have ]] || (( patch > 10#$have )); }; then
            echo "MISSING: bash $series patch $(printf '%03d' "$patch") (installed) not in $SRC/bash/bash-$series-patches"
        fi
    fi
}

report() {  # pkg latest have
    if [[ -z $3 ]]; then
        echo "NEW: $1 $2 (none kept in $SRC/$1)"
    elif [[ $(printf '%s\n%s\n' "$3" "$2" | newest) != "$3" ]]; then
        echo "NEW: $1 $2 (have $3)"
    else
        echo "$1 $3 is current"
    fi
}

# bash: official patches for the newest series kept (bash-X.Y-patches/bashXY-NNN).
bash_patches() {  # series
    local series=$1 nodot=${1//./} listing up have
    listing=$(fetch "$GNU/bash/bash-$series-patches/") ||
        { err "bash: cannot fetch $GNU/bash/bash-$series-patches/"; return; }
    up=$(grep -oE "\"bash$nodot-[0-9]{3}\"" <<< "$listing" | tr -d '"' | sed "s/^bash$nodot-//" | newest)
    have=$(find "$SRC/bash/bash-$series-patches" -maxdepth 1 -name "bash$nodot-[0-9][0-9][0-9]" \
           -printf '%f\n' 2>/dev/null | sed "s/^bash$nodot-//" | newest)
    [[ -z $up ]] && return
    if [[ -z $have ]] || (( 10#$up > 10#$have )); then
        echo "NEW: bash $series patch $up (have ${have:-none})"
    else
        echo "bash $series patches current (through $have)"
    fi
}

for dir in "$SRC"/*/; do
    pkg=$(basename "$dir")
    rule=${RULE[$pkg]:-}
    case $rule in
        # These run in $(...), so err() inside can't set rc here: do it on failure.
        gnu:*)    latest=$(from_listing "$pkg" "$GNU/$pkg/" "${rule#gnu:}") || { rc=1; continue; } ;;
        url:*)    spec=${rule#url:}
                  latest=$(from_listing "$pkg" "${spec%%|*}" "${spec#*|}") || { rc=1; continue; } ;;
        github:*) spec=${rule#github:}
                  latest=$(from_github "$pkg" "${spec%%|*}" "${spec#*|}") || { rc=1; continue; } ;;
        tuhs:*)   spec=${rule#tuhs:}
                  if [[ $spec == *'|'* ]]; then check_tuhs "$pkg" "${spec%%|*}" "${spec#*|}"
                  else check_tuhs "$pkg" "$spec"; fi
                  continue ;;
        none)     echo "NOTE: $pkg: no upstream to check"; continue ;;
        *)        echo "NOTE: $pkg: no release rule in $(basename "$0"); not checked"; continue ;;
    esac
    if [[ -z $latest ]]; then
        err "$pkg: no upstream version found"; continue
    fi
    have=$(local_version "$pkg")
    report "$pkg" "$latest" "$have"
    if [[ $pkg == bash && -n $have ]]; then
        bash_patches "$have"
    fi
done

# Installed/running versions must be kept too.
checked=()
for dir in "$SRC"/*/; do
    check_installed "$(basename "$dir")"
done
if (( ${#checked[@]} )); then
    printf '%s\n' "${checked[@]}" | sort -u | paste -sd, - | sed 's/,/, /g; s/^/installed versions kept: /'
fi
exit $rc
