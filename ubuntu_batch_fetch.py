#!/usr/bin/env python3
"""Batch-download pending torrents for the Ubuntu family: plain Ubuntu Desktop
and Live Server, plus the LTS-only flavors (Kubuntu, Xubuntu, Lubuntu, Ubuntu
Studio, Ubuntu Budgie).

Companion to torrent_freshness.py. Runs its Ubuntu-family checks and, for every
UPDATE result, downloads the new .torrent straight into the torrent directory —
so a release wave (several flavors bumping to a new LTS within days of each
other) can be cleared in one pass instead of one paste-and-fetch per line.

Each download URL is reconstructed the same way torrent_freshness.py itself
builds these checks (base URL + series/codename + the exact filename pattern
it matches upstream) — NOT from CheckResult.source, which is only a display
label ("Official" / "FOSS Torrents"), not a real URL.

Does not verify the downloaded ISO's checksum — that happens once the torrent
client finishes the payload, via torrent_verify.py.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

import torrent_freshness as tf

FLAVOR_SLUGS = {
    "Kubuntu": "kubuntu",
    "Xubuntu": "xubuntu",
    "Lubuntu": "lubuntu",
    "Ubuntu Studio": "ubuntustudio",
    "Ubuntu Budgie": "ubuntu-budgie",
}

PLAIN_DESKTOP_RE = re.compile(r"^Ubuntu (\d+\.\d+) Desktop$")
PLAIN_SERVER_RE = re.compile(r"^Ubuntu (\d+\.\d+) Live Server$")
FLAVOR_RE = re.compile(
    r"^(" + "|".join(re.escape(label) for label in FLAVOR_SLUGS) + r") (\d+\.\d+) Desktop$"
)


def resolve_download(result: tf.CheckResult) -> tuple[str, str] | None:
    """Return (url, filename) for an UPDATE result's torrent, reconstructed the
    same way torrent_freshness.py's own check builder does it. None if this
    isn't a known Ubuntu-family check shape (defensive; run_checks is already
    filtered to the Ubuntu family before this is called)."""
    version = result.upstream
    if version is None:
        return None

    if m := PLAIN_DESKTOP_RE.match(result.name):
        series = m.group(1)
        filename = f"ubuntu-{version}-desktop-amd64.iso.torrent"
        return f"{tf.UBUNTU_RELEASES_BASE}/{series}/{filename}", filename

    if m := PLAIN_SERVER_RE.match(result.name):
        series = m.group(1)
        filename = f"ubuntu-{version}-live-server-amd64.iso.torrent"
        return f"{tf.UBUNTU_RELEASES_BASE}/{series}/{filename}", filename

    if m := FLAVOR_RE.match(result.name):
        label = m.group(1)
        slug = FLAVOR_SLUGS[label]
        filename = f"{slug}-{version}-desktop-amd64.iso.torrent"
        codename = tf.ubuntu_latest_supported_lts_codename()
        if codename is None:
            return None
        return f"{tf.UBUNTU_TORRENT_BASE}/{slug}/releases/{codename}/release/desktop/{filename}", filename

    return None


def download_torrent(url: str, dest: Path) -> None:
    headers = tf.request_headers_for_url(url)
    response = tf.http_session().get(url, timeout=30, headers=headers)
    response.raise_for_status()
    dest.write_bytes(response.content)


def fetch_pending_updates(torrent_dir: Path, *, dry_run: bool = False) -> int:
    results = tf.run_checks(torrent_dir, only_filters={"ubuntu"}, show_progress=False)
    updates = [r for r in results if r.status == "UPDATE"]

    if not updates:
        print("No Ubuntu-family updates pending.")
        return 0

    exit_code = 0
    for result in updates:
        resolved = resolve_download(result)
        if resolved is None:
            print(f"SKIP    | {result.name} | don't know how to fetch this check's torrent")
            exit_code = 1
            continue
        url, filename = resolved

        dest = torrent_dir / filename
        if dest.exists():
            print(f"EXIST   | {result.name} | {filename}")
            continue

        if dry_run:
            print(f"WOULD   | {result.name} | {filename}")
            continue

        try:
            download_torrent(url, dest)
        except Exception as e:
            print(f"ERROR   | {result.name} | {filename} | {e}")
            exit_code = 1
            continue
        print(f"FETCHED | {result.name} | {filename} -> {dest}")

    return exit_code


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--torrent-dir", default=str(tf.TORRENT_DIR),
        help=f"Torrent directory to scan and download into (default: {tf.TORRENT_DIR})",
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Show what would be downloaded without writing any files",
    )
    args = parser.parse_args()
    return fetch_pending_updates(Path(args.torrent_dir).expanduser(), dry_run=args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
