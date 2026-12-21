#!/usr/bin/env python3
"""Audit qBittorrent torrents for no/negligible upload (no swarm demand).

Reads qBittorrent's per-torrent `.fastresume` files (`total_uploaded`,
`total_downloaded`, `added_time`) and reports torrents that, after seeding long
enough to matter (default: 30 days), show low demand by either measure:
  - share ratio below `--min-ratio` (default 0.1) — size-aware, so it's fair to
    both a 4 GB ISO and a 350 MB one (ratio = uploaded / max(downloaded, payload
    size), so torrents filled by direct download + force recheck, which record
    ~0 downloaded, are still measured); or
  - uploaded at most `--min-upload` (default 0 = off) — an absolute trickle floor.

Intended as a monthly hygiene check — "is anything sitting at 0.0 ratio?" — so
dead-weight torrents (no one pulling) can be pruned. A freshly-added torrent
legitimately reads 0 bytes uploaded, so the age threshold is what separates "give
it time" from "nobody wants it."

Two sources, same report (`--source`, default auto):
  - api:   qBittorrent's Web API (live numbers). Needs the Web UI enabled and a
           login in ~/.config/qbittorrent-audit/credentials (outside the repo).
           Only logs in, lists torrents and logs out; it never changes anything.
  - files: the on-disk `.fastresume` + `.torrent` pairs in BT_backup, reusing the
           bencode decoder from torrent_payload_audit so truncated/odd files are
           reported, not crashed on.
  auto uses the API when a login is configured and it answers, else the files.

Caveat for the files source: counts come from qBittorrent's last `.fastresume`
flush (written on completion, add/pause/state-change, exit, and a periodic timer
~60min), NOT live state. A recently-active torrent can read low/zero there while
the running client shows real upload. Irrelevant to the 30-day stale check (old
torrents have flushed many times); only fresh/active ones lag. The API has no lag.
"""

from __future__ import annotations

import argparse
import configparser
import glob
import os
import re
import socket
import stat
import struct
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import torrent_payload_audit as tpa

# qBittorrent's per-torrent resume data lives under the Windows user's profile,
# reachable from WSL. The Windows username varies, so it's found by globbing
# (only when the files are actually needed). Override with --backup-dir on other
# machines/layouts, or when several Windows accounts run qBittorrent.
BACKUP_DIR_GLOB = "/mnt/c/Users/*/AppData/Local/qBittorrent/BT_backup"


def find_backup_dirs(pattern: str = BACKUP_DIR_GLOB) -> list[str]:
    """Every existing BT_backup directory matching `pattern`, sorted."""
    return sorted(p for p in glob.glob(pattern) if os.path.isdir(p))
# BT_backup is on a Windows drive, reached from WSL through its 9P file share,
# where every open costs a few ms; reading the 2 files per torrent one at a
# time took ~1.6s for 116 torrents vs ~0.18s with 8 threads (2026-12-04).
# More threads than 8 measured no faster.
READ_WORKERS = 8
DEFAULT_MIN_AGE_DAYS = 30.0

# qBittorrent Web API. The login lives outside the repo; the file holds:
#   [webui]
#   username = ...
#   password = ...
#   url = http://host:8080      (optional; default: the Windows host, see
#                                 default_webui_host below)
DEFAULT_CREDENTIALS = os.path.expanduser("~/.config/qbittorrent-audit/credentials")
DEFAULT_WEBUI_PORT = 8080
API_TIMEOUT_SECONDS = 5.0

# Size-suffix multipliers (bytes). *iB = binary (1024^n); *B = decimal (1000^n);
# bare letter (K/M/G/T) = binary; "" (no suffix) = MiB, for back-compat with the
# original `--min-upload <number-of-MiB>` form.
_SIZE_UNITS = {
    "": 1024 ** 2, "b": 1,
    "k": 1024, "ki": 1024, "kib": 1024, "kb": 1000,
    "m": 1024 ** 2, "mi": 1024 ** 2, "mib": 1024 ** 2, "mb": 1000 ** 2,
    "g": 1024 ** 3, "gi": 1024 ** 3, "gib": 1024 ** 3, "gb": 1000 ** 3,
    "t": 1024 ** 4, "ti": 1024 ** 4, "tib": 1024 ** 4, "tb": 1000 ** 4,
}


def parse_size(text: str) -> int:
    """Parse a size like '50MiB', '500KB', '2G', '1024B', or a bare number (MiB)
    into a byte count. Case-insensitive. iB/B suffixes select binary/decimal."""
    m = re.fullmatch(r"\s*([0-9]*\.?[0-9]+)\s*([a-zA-Z]*)\s*", text)
    if not m:
        raise argparse.ArgumentTypeError(f"invalid size: {text!r}")
    unit = m.group(2).lower()
    if unit not in _SIZE_UNITS:
        raise argparse.ArgumentTypeError(
            f"unknown size unit {m.group(2)!r} in {text!r} "
            f"(use B, KiB/MiB/GiB/TiB, or KB/MB/GB/TB)"
        )
    return int(float(m.group(1)) * _SIZE_UNITS[unit])


def human_size(num_bytes: int) -> str:
    """Format a byte count compactly, e.g. 0 bytes / 700.0 KiB / 2.1 MiB / 1.5 GiB."""
    if num_bytes <= 0:
        return "0 bytes"
    for unit, div in (("GiB", 1024 ** 3), ("MiB", 1024 ** 2), ("KiB", 1024)):
        if num_bytes >= div:
            return f"{num_bytes / div:.1f} {unit}"
    return f"{num_bytes} B"


def read_optional(path: str) -> bytes | None:
    """File contents, or None if it is missing or unreadable."""
    try:
        return Path(path).read_bytes()
    except OSError:
        return None


def paired_torrent_path(fastresume_path: str) -> str:
    return fastresume_path[: -len(".fastresume")] + ".torrent"


def read_pair(fastresume_path: str) -> tuple[bytes | None, bytes | None]:
    """(.fastresume bytes, paired .torrent bytes); None for either one that can't
    be read. Run in a thread pool: the cost is per-file latency, not CPU."""
    resume = read_optional(fastresume_path)
    if resume is None:
        return None, None
    return resume, read_optional(paired_torrent_path(fastresume_path))


_UNREAD = object()


def torrent_info_for(fastresume_path: str, meta: dict,
                     torrent_bytes: "bytes | None | object" = _UNREAD) -> tuple[str, int]:
    """Return (display name, payload size in bytes) for a torrent.

    Both come from the paired `.torrent`'s info dict (authoritative): name, plus
    `length` (single-file) or the sum of `files` lengths (multi-file). Falls back
    to qBt-name / file stem for the name and 0 for an unknown size (e.g. no paired
    `.torrent`). One bdecode per torrent, reusing the payload-audit decoder.
    torrent_bytes: the paired `.torrent`'s contents if already read (None = no
    readable paired file); omitted, the file is read here.
    """
    name: str | None = None
    size = 0
    if torrent_bytes is _UNREAD:
        torrent_bytes = read_optional(paired_torrent_path(fastresume_path))
    if torrent_bytes is not None:
        try:
            tmeta, _ = tpa.bdecode(torrent_bytes)
            info = tmeta.get(b"info") if isinstance(tmeta, dict) else None
        except (ValueError, OSError, IndexError, KeyError, TypeError):
            info = None
        if isinstance(info, dict):
            raw_name = info.get(b"name")
            if isinstance(raw_name, bytes):
                name = raw_name.decode("utf-8", "replace")
            if isinstance(info.get(b"length"), int):
                size = info[b"length"]
            elif isinstance(info.get(b"files"), list):
                size = sum(
                    f[b"length"] for f in info[b"files"]
                    if isinstance(f, dict) and isinstance(f.get(b"length"), int)
                )
    if not name:
        q = meta.get(b"qBt-name")
        name = q.decode("utf-8", "replace") if isinstance(q, bytes) and q else Path(fastresume_path).stem
    return name, size


def upload_ratio(uploaded: int, downloaded: int, size: int = 0) -> float:
    """Share ratio: uploaded / max(downloaded, payload size).

    Dividing by the larger of the two keeps normal torrents at uploaded/downloaded
    (downloaded ~= size, or more after re-downloads) while still measuring a torrent
    whose payload was filled outside BitTorrent (direct download + force recheck):
    qBittorrent records ~0 downloaded for those, which would otherwise make any
    upload an infinite ratio that is never flagged. With neither a download count
    nor a known size: 0 up -> 0.0, some up -> inf (can't judge; never flag)."""
    denominator = max(downloaded, size)
    if denominator > 0:
        return uploaded / denominator
    return 0.0 if uploaded == 0 else float("inf")


def judge(candidates: list, now: float, name: str, uploaded: int, downloaded: int,
          added: int, size: int, min_age_days: float, min_upload_bytes: int,
          min_ratio: float) -> None:
    """Append (age_days, name, uploaded, ratio, size) to candidates if the torrent
    is past min_age_days and low-demand by either measure. Shared by both sources
    so they apply exactly the same rules."""
    age_days = (now - added) / 86400 if added else 0.0
    ratio = upload_ratio(uploaded, downloaded, size)
    low_demand = ratio < min_ratio or uploaded <= min_upload_bytes
    if low_demand and age_days >= min_age_days:
        candidates.append((age_days, name, uploaded, ratio, size))


class ApiError(Exception):
    """The Web API could not be used (unreachable, refused, bad login, bad data)."""


def windows_host_ip(route_file: str = "/proc/net/route") -> str | None:
    """The default gateway, which under WSL2 NAT networking is the Windows host.
    It can change between reboots, so it is looked up on every run."""
    try:
        with open(route_file) as f:
            next(f)  # header
            for line in f:
                fields = line.split()
                if len(fields) > 2 and fields[1] == "00000000":
                    return socket.inet_ntoa(struct.pack("<L", int(fields[2], 16)))
    except (OSError, ValueError, StopIteration):
        pass
    return None


def wsl_networking_mode() -> str | None:
    """WSL's networking mode ('nat', 'mirrored', ...) from `wslinfo`, or None
    when it can't be asked (not WSL, or a WSL too old to have wslinfo)."""
    try:
        cp = subprocess.run(["wslinfo", "--networking-mode"], capture_output=True,
                            text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    mode = cp.stdout.strip().lower()
    return mode if cp.returncode == 0 and mode else None


def default_webui_host() -> str | None:
    """Where Windows' qBittorrent is reached from WSL. In mirrored networking
    WSL shares Windows' loopback and the default gateway is the LAN router, so
    use 127.0.0.1. Otherwise (NAT, the default) Windows is the default gateway."""
    if wsl_networking_mode() == "mirrored":
        return "127.0.0.1"
    return windows_host_ip()


def load_credentials(path: str) -> dict | None:
    """{'username', 'password', 'url'} from the credentials file, or None if the
    file doesn't exist. Raises ApiError if it exists but is incomplete."""
    if not os.path.exists(path):
        return None
    mode = os.stat(path).st_mode
    if mode & (stat.S_IRWXG | stat.S_IRWXO):
        print(f"WARNING: {path} is readable by other users; run: chmod 600 {path}",
              file=sys.stderr)
    cp = configparser.ConfigParser(interpolation=None)
    try:
        cp.read(path)
    except configparser.Error as e:
        raise ApiError(f"cannot parse {path}: {e}") from e
    if not cp.has_section("webui"):
        raise ApiError(f"{path} has no [webui] section")
    sec = cp["webui"]
    if not sec.get("username") or not sec.get("password"):
        raise ApiError(f"{path} needs both username and password under [webui]")
    url = sec.get("url")
    if not url:
        host = default_webui_host()
        if host is None:
            raise ApiError("no url in credentials and no Windows host found")
        url = f"http://{host}:{DEFAULT_WEBUI_PORT}"
    return {"username": sec["username"], "password": sec["password"],
            "url": url.rstrip("/")}


def fetch_api_torrents(creds: dict, timeout: float = API_TIMEOUT_SECONDS) -> list:
    """Log in, list all torrents, log out. Read-only apart from the session itself."""
    import requests  # only needed for the API source

    base = creds["url"]
    with requests.Session() as s:
        try:
            r = s.post(f"{base}/api/v2/auth/login", timeout=timeout,
                       data={"username": creds["username"], "password": creds["password"]})
        except requests.RequestException as e:
            raise ApiError(f"cannot reach {base}: {e.__class__.__name__}") from e
        if r.status_code == 403:
            raise ApiError(f"{base} refused the login (403: too many failed logins "
                           "bans the address for a while)")
        # Success differs by version: qBittorrent 4.x answers 200 "Ok." and sets a
        # `SID` cookie; 5.x (seen on 5.3.1) answers 204 with no body and sets
        # `QBT_SID_<port>`. A bad login is 200 "Fails." (4.x) or a 4xx. So: any 2xx
        # that isn't "Fails." and that set a session cookie.
        if not (200 <= r.status_code < 300 and r.text.strip() != "Fails." and len(s.cookies)):
            raise ApiError(f"login to {base} failed (HTTP {r.status_code}: "
                           f"{r.text.strip()[:40]!r}); check the username/password")
        try:
            r = s.get(f"{base}/api/v2/torrents/info", timeout=timeout)
            if r.status_code != 200:
                raise ApiError(f"torrent list from {base} failed (HTTP {r.status_code})")
            try:
                data = r.json()
            except ValueError as e:
                raise ApiError(f"torrent list from {base} was not JSON") from e
            if not isinstance(data, list):
                raise ApiError(f"torrent list from {base} was not a list")
            return data
        except requests.RequestException as e:
            raise ApiError(f"torrent list from {base} failed: {e.__class__.__name__}") from e
        finally:
            try:
                s.post(f"{base}/api/v2/auth/logout", timeout=timeout)
            except requests.RequestException:
                pass


def scan_api(torrents: list, min_age_days: float, min_upload_bytes: int = 0,
             min_ratio: float = 0.0, now: float | None = None):
    """scan()'s counterpart for Web API data: the same (candidates, total, errors).

    Uses each torrent's all-time `uploaded`/`downloaded` (the same counters the
    .fastresume files store), `added_on`, and `total_size` (the whole torrent,
    matching the .torrent's info sizes; `size` alone counts only selected files).
    """
    now = time.time() if now is None else now
    candidates: list[tuple[float, str, int, float, int]] = []
    errors = 0
    for t in torrents:
        if not isinstance(t, dict):
            errors += 1
            continue
        uploaded, downloaded, added = t.get("uploaded"), t.get("downloaded"), t.get("added_on")
        size = t.get("total_size", t.get("size"))
        name = t.get("name")
        if not all(isinstance(v, int) and not isinstance(v, bool)
                   for v in (uploaded, downloaded, added, size)) or not isinstance(name, str):
            errors += 1
            continue
        judge(candidates, now, name, uploaded, downloaded, added, max(size, 0),
              min_age_days, min_upload_bytes, min_ratio)
    candidates.sort(reverse=True)
    return candidates, len(torrents), errors


def scan(backup_dir: str, min_age_days: float, min_upload_bytes: int = 0,
         min_ratio: float = 0.0, now: float | None = None):
    """Return (candidates, total, errors).

    candidate = (age_days, name, uploaded_bytes, ratio, size_bytes) for each
    torrent past min_age_days that is low-demand by *either* measure: share ratio
    below min_ratio (size-aware — served little relative to its size), OR uploaded
    at most min_upload_bytes (absolute trickle floor). min_ratio defaults to 0.0
    here (ratio check off) so direct callers opt in; the CLI defaults it on.
    Sorted oldest-first (most overdue first).
    """
    now = time.time() if now is None else now
    files = sorted(glob.glob(os.path.join(backup_dir, "*.fastresume")))
    # Read every file pair concurrently (I/O-bound), then decode and judge them in
    # order on this thread, so results and error counts match a sequential scan.
    with ThreadPoolExecutor(max_workers=READ_WORKERS) as pool:
        contents = list(pool.map(read_pair, files))
    candidates: list[tuple[float, str, int, float, int]] = []
    errors = 0
    for fr, (resume_bytes, torrent_bytes) in zip(files, contents):
        if resume_bytes is None:
            errors += 1
            continue
        try:
            meta, _ = tpa.bdecode(resume_bytes)
        except (ValueError, OSError, IndexError, KeyError, TypeError):
            # ValueError/OSError are the expected cases (bad bencode, unreadable
            # file); the rest mirror torrent_payload_audit.parse_torrent's
            # defensive catch for exotic/corrupt resume structures — these state
            # files are written by qBittorrent, not us, so fail soft and count it.
            errors += 1
            continue
        if not isinstance(meta, dict):
            errors += 1
            continue
        uploaded = meta.get(b"total_uploaded", 0)
        downloaded = meta.get(b"total_downloaded", 0)
        added = meta.get(b"added_time", 0)
        if not all(isinstance(v, int) for v in (uploaded, downloaded, added)):
            errors += 1
            continue
        # Size is needed for every torrent (not just flagged ones) because the
        # ratio falls back to it when the download counter is ~0.
        name, size = torrent_info_for(fr, meta, torrent_bytes)
        judge(candidates, now, name, uploaded, downloaded, added, size,
              min_age_days, min_upload_bytes, min_ratio)
    candidates.sort(reverse=True)
    return candidates, len(files), errors


def run_self_test() -> int:
    test_file = Path(__file__).with_name("test_torrent_seed_audit.py")
    if not test_file.exists():
        print(f"ERROR: test file not found: {test_file}")
        return 1
    cmd = [sys.executable, "-m", "unittest", test_file.name]
    completed = subprocess.run(cmd, cwd=str(test_file.parent))
    return int(completed.returncode)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Report qBittorrent torrents with low or negligible upload demand."
    )
    parser.add_argument(
        "--self-test",
        action="store_true",
        help="Run the local unittest suite and exit.",
    )
    parser.add_argument(
        "--source", choices=("auto", "api", "files"), default="auto",
        help="Where to read the numbers: 'api' = qBittorrent's Web API (live), "
             "'files' = the BT_backup .fastresume files (can lag ~1h), 'auto' "
             "(default) = the API if a login is configured and it answers, else files.",
    )
    parser.add_argument(
        "--credentials", default=DEFAULT_CREDENTIALS,
        help=f"Web API login file (default: {DEFAULT_CREDENTIALS})",
    )
    parser.add_argument(
        "--backup-dir", default=None,
        help=f"qBittorrent BT_backup directory (default: auto-detected as {BACKUP_DIR_GLOB})",
    )
    parser.add_argument(
        "--min-age-days", type=float, default=DEFAULT_MIN_AGE_DAYS,
        help=f"Only flag torrents added at least this many days ago (default: {DEFAULT_MIN_AGE_DAYS:g})",
    )
    parser.add_argument(
        "--min-ratio", type=float, default=0.1, metavar="RATIO",
        help="Flag torrents whose share ratio (uploaded/downloaded) is below this "
             "(default: 0.1). Size-aware: catches torrents that served little "
             "relative to their size, regardless of how big they are. Set 0 to "
             "disable and rely only on --min-upload.",
    )
    parser.add_argument(
        "--min-upload", type=parse_size, default=0, metavar="SIZE",
        help="Also flag torrents that have uploaded at most this much, in absolute "
             "terms (default: 0 = only literally-zero-upload torrents). Accepts a "
             "bare number (MiB) or a suffixed size: --min-upload 10MiB, 500KB, 2G. "
             "Combined with --min-ratio as OR.",
    )
    parser.add_argument(
        "--all", action="store_true",
        help="List every matching torrent regardless of age (recent ones tagged).",
    )
    args = parser.parse_args()

    if args.self_test:
        return run_self_test()

    min_age = 0.0 if args.all else args.min_age_days
    min_upload_bytes = args.min_upload  # already bytes (parse_size)

    result = None
    if args.source in ("auto", "api"):
        try:
            creds = load_credentials(args.credentials)
            if creds is None:
                raise ApiError(f"no login file at {args.credentials}")
            torrents = fetch_api_torrents(creds)
            result = scan_api(torrents, min_age, min_upload_bytes, args.min_ratio)
            print(f"source: qBittorrent Web API at {creds['url']} (live)", file=sys.stderr)
        except ApiError as e:
            if args.source == "api":
                print(f"ERROR: Web API: {e}", file=sys.stderr)
                return 1
            print(f"note: Web API not used ({e}); reading BT_backup files instead",
                  file=sys.stderr)
    if result is None:
        if args.backup_dir is None:
            found = find_backup_dirs(BACKUP_DIR_GLOB)
            if not found:
                print(f"ERROR: no qBittorrent BT_backup found at {BACKUP_DIR_GLOB}; "
                      "pass --backup-dir", file=sys.stderr)
                return 1
            if len(found) > 1:
                print(f"ERROR: several qBittorrent BT_backup dirs found ({', '.join(found)}); "
                      "pick one with --backup-dir", file=sys.stderr)
                return 1
            args.backup_dir = found[0]
        if not os.path.isdir(args.backup_dir):
            print(f"ERROR: backup dir not found: {args.backup_dir}", file=sys.stderr)
            return 1
        result = scan(args.backup_dir, min_age, min_upload_bytes, args.min_ratio)
        print("source: BT_backup files (counts can lag up to ~1h)", file=sys.stderr)
    candidates, total, errors = result

    # Describe the demand bar in the header.
    parts = []
    if args.min_ratio > 0:
        parts.append(f"ratio < {args.min_ratio:g}")
    if min_upload_bytes > 0:
        parts.append(f"<= {human_size(min_upload_bytes)} up")
    bar = " or ".join(parts) if parts else "0 bytes uploaded"

    if not candidates:
        print(f"OK | {total} torrents | none below [{bar}] past {args.min_age_days:g}d")
    else:
        print(f"{len(candidates)} of {total} torrents below [{bar}] (>= {min_age:g}d):")
        rows = []
        for age_days, name, uploaded, ratio, size in candidates:
            # In --all mode the list includes torrents below the age threshold; tag
            # those as still within the grace period (low demand, but not yet old
            # enough to count against them). In normal mode every listed torrent is
            # already past the threshold, so nothing is tagged.
            tag = "  (within grace)" if (args.all and age_days < args.min_age_days) else ""
            rstr = "n/a" if ratio == float("inf") else f"{ratio:.3f}"
            rows.append((rstr, human_size(uploaded), human_size(size),
                         f"{age_days:.1f}d", f"{name}{tag}"))
        # Each column is as wide as its widest entry in this report, no wider
        # (a ratio can reach 10.000 with a high --min-ratio or --min-upload).
        wr, wu, ws, wa = (max(len(r[i]) for r in rows) for i in range(4))
        for rstr, up, sz, age, label in rows:
            print(f"  ratio {rstr:>{wr}} | {up:>{wu}} up / {sz:>{ws}} | {age:>{wa}} | {label}")
    if errors:
        print(f"({errors} torrent(s) could not be read)", file=sys.stderr)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
