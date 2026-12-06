#!/usr/bin/env python3
"""Probe whether projects we get torrents for via FOSS Torrents now publish their own.

The freshness checker resolves a handful of distros (Alpine, Bazzite, Clonezilla,
KaOS, Pop!_OS, SystemRescue, TrueNAS, Rescuezilla, Zorin) from third-party FOSS
Torrents pages. If a project later starts linking a torrent from its own download
page or mirror listing, that would be a better source (project-run, no
aggregator lag or stalled webseeds) and the checker should switch to it. Nothing
in the checker notices that on its own, so this is the periodic review.

For each project it fetches the project's own download page(s) and static mirror
listing(s) and looks for `<a href>` targets that are `.torrent` files or `magnet:`
links, ignoring links that point at FOSS Torrents itself.

Intended as a monthly check. Read-only: it only issues GET requests and never
writes files. Always exits 0 unless `--fail-on-found` is given.

Caveat: this reads static HTML only. A link injected by JavaScript is invisible
to it, so a small page is reported as THIN (it may load its links dynamically)
and a "NONE" is "none found", not proof that none exist.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import urljoin, urlparse

import requests

REQUEST_TIMEOUT_SECONDS = 20
USER_AGENT = "Mozilla/5.0 (torrent-official-probe/1.0)"
# A page smaller than this is probably a shell that loads its links with
# JavaScript, so a missing torrent link there is weak evidence.
THIN_PAGE_BYTES = 12_000
# Aggregators don't count as "official" — that is the source we already use.
IGNORED_LINK_HOSTS = ("fosstorrents.com",)

# Project -> its own pages worth checking (download page, static mirror listing).
# SourceForge is deliberately absent: it is a last-resort source here and
# commonly blocks automated requests.
PROJECTS: dict[str, tuple[str, ...]] = {
    "Alpine": (
        "https://alpinelinux.org/downloads/",
        "https://dl-cdn.alpinelinux.org/alpine/latest-stable/releases/x86_64/",
    ),
    "Bazzite": (
        "https://bazzite.gg/",
        "https://download.bazzite.gg/",
        "https://docs.bazzite.gg/General/Installation_Guide/",
    ),
    "Clonezilla": (
        "https://clonezilla.org/downloads.php",
    ),
    "KaOS": (
        "https://kaosx.us/download/",
    ),
    "Pop!_OS": (
        "https://system76.com/pop/download/",
        "https://pop.system76.com/",
    ),
    "Rescuezilla": (
        "https://rescuezilla.com/download",
    ),
    "SystemRescue": (
        "https://www.system-rescue.org/Download/",
    ),
    "TrueNAS": (
        "https://www.truenas.com/download-truenas-community-edition/",
        "https://download.truenas.com/",
    ),
    "Zorin OS": (
        "https://zorin.com/os/download/",
    ),
}

_HREF_RE = re.compile(r"""href\s*=\s*["']([^"']+)["']""", re.IGNORECASE)


@dataclass
class PageResult:
    url: str
    links: list[str] = field(default_factory=list)
    size: int = 0
    error: Optional[str] = None

    @property
    def thin(self) -> bool:
        return self.error is None and self.size < THIN_PAGE_BYTES


@dataclass
class ProjectResult:
    name: str
    pages: list[PageResult]

    @property
    def links(self) -> list[tuple[str, str]]:
        """(page url, torrent/magnet link) pairs, de-duplicated, in page order."""
        seen: set[str] = set()
        out: list[tuple[str, str]] = []
        for page in self.pages:
            for link in page.links:
                if link not in seen:
                    seen.add(link)
                    out.append((page.url, link))
        return out

    @property
    def status(self) -> str:
        if self.links:
            return "FOUND"
        if self.pages and all(p.error for p in self.pages):
            return "ERROR"
        return "NONE"


def torrent_links(html: str, base_url: str) -> list[str]:
    """Absolute `.torrent` / `magnet:` link targets in `html`, skipping ignored hosts."""
    out: list[str] = []
    for href in _HREF_RE.findall(html):
        href = href.strip().replace("&amp;", "&")
        if href.lower().startswith("magnet:"):
            link = href
        else:
            absolute = urljoin(base_url, href)
            parsed = urlparse(absolute)
            if parsed.scheme not in ("http", "https"):
                continue
            if ".torrent" not in parsed.path.lower():
                continue
            if any(parsed.hostname == h or (parsed.hostname or "").endswith("." + h)
                   for h in IGNORED_LINK_HOSTS):
                continue
            link = absolute
        if link not in out:
            out.append(link)
    return out


def fetch_page(url: str) -> str:
    r = requests.get(url, timeout=REQUEST_TIMEOUT_SECONDS, headers={"User-Agent": USER_AGENT})
    r.raise_for_status()
    return r.text


def probe_page(url: str, fetch: Callable[[str], str] = fetch_page) -> PageResult:
    try:
        html = fetch(url)
    except Exception as e:
        return PageResult(url=url, error=f"{type(e).__name__}: {e}")
    return PageResult(url=url, links=torrent_links(html, url), size=len(html))


def probe_project(name: str, urls: tuple[str, ...],
                  fetch: Callable[[str], str] = fetch_page) -> ProjectResult:
    return ProjectResult(name=name, pages=[probe_page(u, fetch) for u in urls])


def probe_all(projects: dict[str, tuple[str, ...]],
              fetch: Callable[[str], str] = fetch_page) -> list[ProjectResult]:
    with ThreadPoolExecutor(max_workers=min(8, max(1, len(projects)))) as ex:
        futures = [ex.submit(probe_project, n, u, fetch) for n, u in projects.items()]
        return [f.result() for f in futures]


def select_projects(filters: list[str]) -> dict[str, tuple[str, ...]]:
    if not filters:
        return dict(PROJECTS)
    wanted = [f.lower() for f in filters]
    return {n: u for n, u in PROJECTS.items() if any(w in n.lower() for w in wanted)}


def format_report(results: list[ProjectResult]) -> list[str]:
    lines: list[str] = []
    for res in results:
        checked = len(res.pages)
        if res.status == "FOUND":
            lines.append(f"FOUND  | {res.name}")
            for page_url, link in res.links:
                lines.append(f"           {link}  (on {page_url})")
        elif res.status == "ERROR":
            lines.append(f"ERROR  | {res.name} | all {checked} page(s) failed")
        else:
            lines.append(f"NONE   | {res.name} | {checked} page(s) checked")
        for page in res.pages:
            if page.error:
                lines.append(f"           ! {page.url}: {page.error}")
            elif page.thin and res.status != "FOUND":
                lines.append(
                    f"           ~ thin page ({page.size} bytes, may load links with "
                    f"JavaScript): {page.url}"
                )
    found = sum(1 for r in results if r.status == "FOUND")
    errors = sum(1 for r in results if r.status == "ERROR")
    total = len(results)
    if found:
        lines.append(f"FOUND | {found} of {total} project(s) now link an official torrent")
    else:
        extra = f" ({errors} could not be checked)" if errors else ""
        lines.append(f"OK | {total} project(s) | no official torrent links found{extra}")
    return lines


def run_self_test() -> int:
    test_file = Path(__file__).resolve().with_name("test_torrent_official_probe.py")
    if not test_file.exists():
        print(f"error: test file not found: {test_file}", file=sys.stderr)
        return 2
    cmd = [sys.executable, "-m", "unittest", test_file.name]
    return subprocess.run(cmd, cwd=test_file.parent).returncode


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Check whether FOSS Torrents-sourced projects now publish official torrents."
    )
    parser.add_argument(
        "filters", nargs="*",
        help="Only probe projects whose name contains any of these substrings (e.g. 'alpine zorin').",
    )
    parser.add_argument("--self-test", action="store_true",
                        help="Run the local unittest suite and exit.")
    parser.add_argument("--fail-on-found", action="store_true",
                        help="Exit 1 if any project now links an official torrent.")
    args = parser.parse_args()

    if args.self_test:
        return run_self_test()

    projects = select_projects(args.filters)
    if not projects:
        print(f"error: no project matches {args.filters!r} (known: {', '.join(PROJECTS)})",
              file=sys.stderr)
        return 2
    results = probe_all(projects)
    for line in format_report(results):
        print(line)
    if args.fail_on_found and any(r.status == "FOUND" for r in results):
        return 1
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
