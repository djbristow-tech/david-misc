#!/usr/bin/env python3
"""
Read-only torrent freshness checker.

- Scans a local directory for .torrent filenames.
- Detects locally cached Linux distro versions.
- Fetches official upstream listings and compares.
- Prints updates if available.

Exit codes:
  0: all up to date (or unknown where upstream is unavailable)
  2: updates available or support expiring soon
  1: error (network/parse/etc)
"""

from __future__ import annotations

import atexit
import argparse
import calendar
import hashlib
import html as html_lib
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from contextvars import ContextVar, Token, copy_context
from collections import OrderedDict
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from functools import lru_cache, wraps
from pathlib import Path
from typing import Any, Callable, Optional, Tuple, TypeVar, Union
from urllib.parse import quote, unquote, urljoin, urlparse

import requests
from requests.adapters import HTTPAdapter

from torrent_payload_audit import bdecode


TORRENT_DIR = Path("/mnt/d/Downloads/Torrents")

ARCH_RELEASES_URL = "https://geo.mirror.pkgbuild.com/iso/latest/"
ALMALINUX_ISOS_URL = "https://mirrors.almalinux.org/isos.html"
ALMALINUX_REPO_BASE_URL = "https://repo.almalinux.org/almalinux/"
ANTIX_TORRENT_FILES_URL = "https://antixlinux.com/torrent-files/"
ANTIX_SOURCEFORGE_FINAL_URL = "https://sourceforge.net/projects/antix-linux/files/Final/"
MXREPO_TORRENTS_URL = "https://l2.mxrepo.com/torrents/"
# l2.mxrepo.com is a single-IP host (recovered 2026-05-29, l3/l4 still dead) that
# can *stall* under concurrent suite load, not just fail fast.  A stall on the
# default timeout collapses suite parallelism to 1.0x (~12s wall).  Cap the probe
# so a stall fails fast to the antixlinux.com fallback.  retries=0 + 3s = 3s worst case.
MXREPO_PROBE_TIMEOUT = 3
CLONEZILLA_STABLE_URL = "https://clonezilla.org/downloads.php"
# Clonezilla torrents live on FossTorrents under /softwares/ (not /distributions/);
# clonezilla.org and SourceForge dropped .torrent files. The check compares against
# the latest version that actually HAS a torrent here, and uses CLONEZILLA_STABLE_URL
# only to annotate when the official release leads the torrent provider.
FOSSTORRENTS_CLONEZILLA_URL = "https://fosstorrents.com/softwares/clonezilla/"
# Slackware ships no official torrents (slackware.com tops out at 14.2); the
# community torrents live on the Slackware UK seedbox root page. The /torrents/
# dir itself 403s, but the root page lists each slackware64-X.Y-install-dvd link.
SLACKWARE_SEEDBOX_URL = "https://seedbox.slackware.uk/"
# Single-host source with no known alternate; it stalls outright at times
# (2026-10-14: 36s time-to-first-byte via curl; 8s timeout + 2s backoff + 4s
# retry = 14.2s check). Releases are years apart, so a bounded wait with a
# stale-cache fallback loses nothing: a stall serves the last listing instead.
SLACKWARE_TIMEOUT_SECONDS = 5
DEBIAN_DVD_TORRENTS_URL = "https://cdimage.debian.org/debian-cd/current/amd64/bt-dvd/"
DEBIAN_NETINST_TORRENTS_URL = "https://cdimage.debian.org/debian-cd/current/amd64/bt-cd/"
DEBIAN_ARM64_DVD_TORRENTS_URL = "https://cdimage.debian.org/debian-cd/current/arm64/bt-dvd/"
DEBIAN_ARM64_NETINST_TORRENTS_URL = "https://cdimage.debian.org/debian-cd/current/arm64/bt-cd/"
DEBIAN_NETINST_TORRENTS_MIRROR_URL = "https://mirrors.edge.kernel.org/debian-cd/current/amd64/bt-cd/"
# cdimage.debian.org (CNAME'd to a single mirror, not DNS-round-robined) has shown
# recurring multi-second slow-but-successful spikes (see torrent_freshness project
# memory 2026-07-25) that a plain error-only fallback never catches, since a slow
# 200 never raises. A short timeout on the primary attempt only turns that into a
# fallback-triggering failure without changing kernel.org's own already-established
# error-only-fallback role.
DEBIAN_PRIMARY_TIMEOUT_SECONDS = 3
ENDEAVOUR_RELEASE_URL = "https://mirror.moson.org/endeavouros/iso/"
FEDORA_TORRENTS_URL = "https://torrent.fedoraproject.org/torrents.json"
# Fallback when torrent.fedoraproject.org is unreachable: the main site serves a
# per-release page listing the same *.torrent names.
FEDORA_RELEASE_PAGE_URL = "https://fedoraproject.org/torrents/{major}/"
KALI_TORRENTS_URL = "https://cdimage.kali.org/current/"
# KDE moved neon's images/desktop/ to images/desk/ (and neon-user-desktop-* to
# neon-user-desk-*) by 2026-10-16; the old path now 404s.
KDE_NEON_USER_CURRENT_URL = "https://files.kde.org/neon/images/desk/user/current/"
# Princeton/AARNet tried before kernel.org: mirrors.edge.kernel.org shows
# recurring multi-second latency spikes (see feedback_kernel_org_mirror_variance
# memory) that don't raise an error, so a same-priority resolver never falls
# through to the faster mirrors on a slow-but-successful response — only on
# order does the practical priority change.
LINUXMINT_STABLE_MIRRORS = (
    "https://mirror.math.princeton.edu/pub/linuxmint/stable/",
    "https://mirror.aarnet.edu.au/pub/linuxmint/stable/",
    "https://mirrors.edge.kernel.org/linuxmint/stable/",
)
# Princeton's Mint/LMDE mirror can stall outright (2026-10-14: three consecutive
# 8s read timeouts, 28.8s wall — two prewarm attempts plus the worker's own).
# Like DEBIAN_PRIMARY_TIMEOUT_SECONDS, a short timeout on the first mirror only
# turns a stall into a fast fall-through to AARNet.
LINUXMINT_PRIMARY_TIMEOUT_SECONDS = 3
# Same stall pattern on Princeton's Mageia iso/ (2026-10-14 11:26: 8s timeout +
# 2s backoff + 8s retry in the prewarm, 18.5s prewarm phase).
MAGEIA_PRIMARY_TIMEOUT_SECONDS = 3
# A requests timeout: seconds, or a (connect, read) pair. Part of the fetch_text
# cache / failure-memo key, so callers sharing a result must pass the same value.
HttpTimeout = Union[int, float, Tuple[float, float]]
# releases.ubuntu.com can stall on every series page at once (2026-10-22: three
# 8.2s ReadTimeouts in wave 2 held a 10.4s run; earlier that day 24s/9s/8s on
# 26.04 alone). The mirrors.edge.kernel.org fallback in ubuntu_release_page_text
# answers the same listing, so a short timeout turns a stall into a fast fall-
# through. A bare 3s is applied to the connect and to each read wait, so a
# stalled request still ran 4-8s (slow connect + 3s read, per resolved address);
# healthy connects take ~0.03s, so the connect leg is capped at 1.5s. The
# prewarm uses the same resolver, so its timeout (part of the fetch_text cache
# key) matches the workers' and they share the result.
UBUNTU_RELEASES_TIMEOUT: HttpTimeout = (1.5, 3)
LMDE_MIRRORS = (
    "https://mirror.math.princeton.edu/pub/linuxmint/debian/",
    "https://mirror.aarnet.edu.au/pub/linuxmint/debian/",
    "https://mirrors.edge.kernel.org/linuxmint/debian/",
)
LIBREOFFICE_STABLE_BASE = "https://download.documentfoundation.org/libreoffice/stable/"
LIBREOFFICE_STABLE_MIRROR_BASE = "https://ftp.osuosl.org/pub/tdf/libreoffice/stable/"
MAGEIA_ISO_ROOT_URL = "https://mirrors.kernel.org/mageia/iso/"
MAGEIA_ISO_PRINCETON_URL = "https://mirror.math.princeton.edu/pub/mageia/iso/"
# Princeton tried first — see the kernel.org latency note above LINUXMINT_STABLE_MIRRORS.
MAGEIA_ISO_MIRRORS = (
    MAGEIA_ISO_PRINCETON_URL,
    MAGEIA_ISO_ROOT_URL,
)
MAGEIA_MAJOR_PROBE_BATCH_SIZE = 2
CACHYOS_DOWNLOAD_URL = "https://cachyos.org/download/"
MANJARO_PRODUCTS_X86_URL = "https://manjaro.org/products/download/x86/"
MANJARO_PRODUCTS_X86_PAYLOAD_URL = "https://manjaro.org/products/download/x86/_payload.json"
MODARCHIVE_TRACKER_URL = "http://tracker.modarchive.org/"
MODARCHIVE_TEXTFILES_URL = "http://modarchive.textfiles.com/"
MX_TORRENT_FILES_URL = "https://mxlinux.org/torrent-files/"
MX_BLOG_URL = "https://mxlinux.org/mx-linux-blog/"
MX_SOURCEFORGE_URL = "https://sourceforge.net/projects/mx-linux/files/Final/Xfce/"
MX_SOURCEFORGE_RSS_URL = "https://sourceforge.net/projects/mx-linux/rss?path=/Final"
RESCUEZILLA_DOWNLOAD_URL = "https://rescuezilla.com/download"
ROCKY_TORRENTS_BASE_URL = "https://download.rockylinux.org/pub/rocky/"
RASPIOS_ARM64_LATEST_URL = "https://downloads.raspberrypi.com/raspios_arm64_latest"
RASPIOS_FULL_ARM64_LATEST_URL = "https://downloads.raspberrypi.com/raspios_full_arm64_latest"
RASPIOS_LITE_ARM64_LATEST_URL = "https://downloads.raspberrypi.com/raspios_lite_arm64_latest"
UBUNTU_RELEASES_BASE = "https://releases.ubuntu.com"
UBUNTU_CDIMAGE_BASE = "https://cdimage.ubuntu.com"
UBUNTU_TORRENT_BASE = "https://torrent.ubuntu.com"
UBUNTU_RELEASES_MIRROR_BASE = "https://mirrors.edge.kernel.org/ubuntu-releases"
UBUNTU_META_RELEASE_URL = "https://changelogs.ubuntu.com/meta-release"
UBUNTU_META_RELEASE_LTS_URL = "https://changelogs.ubuntu.com/meta-release-lts"
# Canonical sometimes never adds a released interim to meta-release (26.10
# "stonking", released 2026-10-15, was only ever in this feed, marked
# Supported: 1), so released entries from the development feed count too.
UBUNTU_META_RELEASE_DEVEL_URL = "https://changelogs.ubuntu.com/meta-release-development"
# Synthetic check: WARNs when releases.ubuntu.com has final torrents for a series
# that no meta-release feed lists as released (the 26.10 miss would have shown
# up on release day instead of 7 weeks later).
UBUNTU_FEED_CHECK_NAME = "Ubuntu Release Feeds"
POPOS_OFFICIAL_ISO_URL = "https://iso.pop-os.org/"
FREEBSD_ISO_ROOT_URL = "https://download.freebsd.org/releases/ISO-IMAGES/"
FREEBSD_RELEASES_URL = "https://www.freebsd.org/releases/"
FREEBSD_AMD64_ISO_ROOT_URL = "https://download.freebsd.org/releases/amd64/amd64/ISO-IMAGES/"
FOSSTORRENTS_POPOS_URL = "https://fosstorrents.com/distributions/pop-os/"
FOSSTORRENTS_RESCUEZILLA_URL = "https://fosstorrents.com/softwares/rescuezilla/"
FOSSTORRENTS_ZORIN_URL = "https://fosstorrents.com/distributions/zorin-os/"
FOSSTORRENTS_KAOS_URL = "https://fosstorrents.com/distributions/kaos/"
FOSSTORRENTS_BAZZITE_URL = "https://fosstorrents.com/distributions/bazzite/"
FOSSTORRENTS_ALPINE_URL = "https://fosstorrents.com/distributions/alpine-linux/"
FOSSTORRENTS_SYSTEMRESCUE_URL = "https://fosstorrents.com/softwares/system-rescue/"
FOSSTORRENTS_TRUENAS_URL = "https://fosstorrents.com/distributions/truenas/"
# FossTorrents serves every .torrent from here by filename (404 once replaced).
FOSSTORRENTS_DOWNLOAD_URL = "https://fosstorrents.com/files/download.php?file="
FOSSTORRENTS_POPOS_FEED_CANDIDATES = (
    "https://fosstorrents.com/distributions/pop-os/feed/",
    "https://fosstorrents.com/distributions/pop-os/rss/",
)
NETBSD_ISO_ROOT_URL = "https://cdn.netbsd.org/pub/NetBSD/iso/"
NETBSD_ISO_MIRRORS = (
    "https://mirrors.mit.edu/NetBSD/iso/",
    NETBSD_ISO_ROOT_URL,
    "https://ftp.nluug.nl/pub/NetBSD/iso/",
)
# Short timeout for the CDN probe so a dead host fails fast and we
# fall through to the next mirror.  retries=0 + 5s timeout = 5s worst case.
NETBSD_CDN_PROBE_TIMEOUT = 5
PARROT_ISO_ROOT_URL = "https://deb.parrot.sh/parrot/iso/"
PARROT_DOWNLOAD_URL = "https://parrotsec.org/download/"
PROXMOX_DOWNLOADS_URL = "https://www.proxmox.com/en/downloads"
# The shared downloads page's "Latest Releases" section shows only one card per
# product, picked by most-recently-updated ISO. Since Proxmox VE now ships an
# arm64 build alongside amd64, a newer arm64 release bumps the amd64 entry out
# of that shared page entirely. This VE-specific category page lists every ISO
# variant (all past majors plus both current arches), so the amd64 regex still
# finds its match even when arm64 is more recently updated.
PROXMOX_VE_ISO_URL = "https://www.proxmox.com/en/downloads/proxmox-virtual-environment/iso"
NINEFRONT_ISO_URL = "https://9front.org/iso/"
NIXOS_TORRENTS_LATEST_URL = "https://github.com/AnimMouse/NixOS-ISO-Torrents/releases/latest"
NIXOS_TORRENTS_ATOM_URL = "https://github.com/AnimMouse/NixOS-ISO-Torrents/releases.atom"
# Official qubes-os.org tried first — see the kernel.org latency note above LINUXMINT_STABLE_MIRRORS.
QUBES_ISO_URLS = (
    "https://ftp.qubes-os.org/iso/",
    "https://mirrors.edge.kernel.org/qubes/iso/",
)
# Haiku's official CDN can't list directories, so the latest beta is discovered
# from a mirror's Apache index. OSU OSL (Oregon) is ~3x faster than AARNet
# (Australia) from the US east coast (~0.2-0.4s vs ~0.72s per request, measured
# 2026-11-29); AARNet stays as the fallback. Like DEBIAN_PRIMARY_TIMEOUT_SECONDS,
# the primary gets a short timeout so a stall falls through instead of setting
# the run's wall time.
HAIKU_MIRRORS = (
    "https://ftp.osuosl.org/pub/haiku/",
    "https://mirror.aarnet.edu.au/pub/haiku/",
)
HAIKU_PRIMARY_TIMEOUT_SECONDS = 3
HAIKU_CDN_BASE = "https://haiku-release.cdn.haiku-os.org/"
SOLUS_TORRENTS_URL = "https://downloads.getsol.us/torrents/"
SOLUS_DOWNLOAD_URL = "https://getsol.us/download/"
LIFECYCLE_DEBIAN_URL = "https://endoflife.date/api/debian.json"
LIFECYCLE_FEDORA_URL = "https://endoflife.date/api/fedora.json"
LIFECYCLE_ROCKY_URL = "https://endoflife.date/api/rocky-linux.json"
LIFECYCLE_NIXOS_URL = "https://endoflife.date/api/nixos.json"
LIFECYCLE_FREEBSD_URL = "https://endoflife.date/api/freebsd.json"
LIFECYCLE_PROXMOX_VE_URL = "https://endoflife.date/api/proxmox-ve.json"
LIFECYCLE_PROXMOX_BS_URL = "https://endoflife.date/api/proxmox-backup-server.json"
LIFECYCLE_PROXMOX_MG_URL = "https://endoflife.date/api/proxmox-mail-gateway.json"
LIFECYCLE_ALPINE_URL = "https://endoflife.date/api/alpine-linux.json"
LIFECYCLE_MAGEIA_URL = "https://endoflife.date/api/mageia.json"
LIFECYCLE_LINUXMINT_URL = "https://endoflife.date/api/linuxmint.json"
LIFECYCLE_MXLINUX_URL = "https://endoflife.date/api/mxlinux.json"
LIFECYCLE_ANTIX_URL = "https://endoflife.date/api/antix.json"
LIFECYCLE_NETBSD_URL = "https://endoflife.date/api/netbsd.json"
DEFAULT_HTTP_TIMEOUT = 8
HTTP_TIMEOUT_RETRIES = 1
HTTP_TIMEOUT_BACKOFF_SECONDS = 2.0
RETRYABLE_HTTP_STATUS = {429, 500, 502, 503, 504}
RESCUEZILLA_CACHE_FILE = Path(__file__).with_name(".torrent_freshness_cache.json")
RUN_LOG_FILE = Path(__file__).with_name(".torrent_freshness_runs.jsonl")
CACHE_SCHEMA_VERSION = 1
RESCUEZILLA_CACHE_MAX_AGE_SECONDS = 6 * 60 * 60
UBUNTU_META_CACHE_MAX_AGE_SECONDS = 6 * 60 * 60
UBUNTU_META_FETCH_ATTEMPTS = 3
HTTP_DIR_LISTING_CACHE_MAX_AGE_SECONDS = 30 * 60
LIFECYCLE_CACHE_MAX_AGE_SECONDS = 7 * 24 * 60 * 60
ACTIVITY_CACHE_PRUNE_DAYS = 180
EXPIRING_SOON_DAYS = 90
UNCHANGED_INFO_DAYS = 180
HTTP_TEXT_CACHE_MAX_ENTRIES = 256
HTTP_TEXT_CACHE: OrderedDict[tuple[str, HttpTimeout], str] = OrderedDict()
HTTP_TEXT_CACHE_LOCK = threading.Lock()
HTTP_TEXT_INFLIGHT: dict[tuple[str, HttpTimeout], threading.Event] = {}
# Network failures are remembered per (url, timeout) for the rest of the run so
# a second caller (e.g. the Desktop and Live Server checks after a failed
# prewarm of the same releases.ubuntu.com page) re-raises at once instead of
# paying another full timeout, one after another. Value:
# (monotonic expiry, exception class, message).
HTTP_TEXT_FAILED_TTL_SECONDS = 120
HTTP_TEXT_FAILED: dict[tuple[str, HttpTimeout], tuple[float, type[Exception], str]] = {}
# Per-host quarantine: after N network failures within WINDOW seconds, skip the
# host for DURATION seconds. A successful response (any HTTP status) clears the
# failure counter. Timeout/ConnectionError/SSLError count — 4xx/5xx mean the
# host is reachable. State is process-local; rebuilt on each invocation.
HOST_QUARANTINE_THRESHOLD = 3
HOST_QUARANTINE_WINDOW_SECONDS = 300
HOST_QUARANTINE_DURATION_SECONDS = 30 * 60
HOST_HEALTH: dict[str, "HostHealth"] = {}
HOST_HEALTH_LOCK = threading.Lock()
FETCH_TRACE_LOCAL = threading.local()
# Stale-cache fallbacks (fetch_text_cached(stale_on_error=True) returning an
# expired listing after a live failure) recorded for the check currently being
# run on this thread, as (url, age_seconds or None).
STALE_TRACE_LOCAL = threading.local()
_CACHE_LOCK = threading.RLock()
_SINGLEFLIGHT_LOCK = threading.Lock()
_SINGLEFLIGHT_INFLIGHT: dict[str, SingleflightCall] = {}
REGEX_CACHE_MAXSIZE = 512
RHEL_LIKE_EOL_UTC_BY_MAJOR: dict[int, datetime] = {
    8: datetime(2029, 5, 31, 23, 59, 59, tzinfo=timezone.utc),
    9: datetime(2032, 5, 31, 23, 59, 59, tzinfo=timezone.utc),
    10: datetime(2035, 5, 31, 23, 59, 59, tzinfo=timezone.utc),
}
DEBIAN_RELEASE_UTC_BY_MAJOR_FALLBACK: dict[int, datetime] = {
    10: datetime(2019, 7, 6, tzinfo=timezone.utc),
    11: datetime(2021, 8, 14, tzinfo=timezone.utc),
    12: datetime(2023, 6, 10, tzinfo=timezone.utc),
    13: datetime(2025, 8, 9, tzinfo=timezone.utc),
}
FEDORA_RELEASE_UTC_BY_MAJOR_FALLBACK: dict[int, datetime] = {
    40: datetime(2024, 4, 23, tzinfo=timezone.utc),
    41: datetime(2024, 10, 29, tzinfo=timezone.utc),
    42: datetime(2025, 4, 15, tzinfo=timezone.utc),
    43: datetime(2025, 10, 28, tzinfo=timezone.utc),
    44: datetime(2026, 4, 28, tzinfo=timezone.utc),
    45: datetime(2026, 11, 3, tzinfo=timezone.utc),
}
# Distros whose endoflife.date feed carries an explicit `eol` date per release
# cycle (so no "release + N months" guess like Fedora/Debian). Each entry is
# (check-name prefix, regex extracting the cycle from a local/upstream version,
# feed URL, offline fallback of cycle -> EOL). An `eol` of false in the feed
# (Proxmox's current major) means no end date is published: no expiry shown.
NIXOS_EOL_UTC_BY_CYCLE_FALLBACK: dict[str, datetime] = {
    "25.11": datetime(2026, 6, 30, tzinfo=timezone.utc),
    "26.05": datetime(2026, 12, 31, tzinfo=timezone.utc),
}
FREEBSD_EOL_UTC_BY_CYCLE_FALLBACK: dict[str, datetime] = {
    "14.4": datetime(2026, 12, 31, tzinfo=timezone.utc),
    "14.5": datetime(2027, 6, 30, tzinfo=timezone.utc),
    "15.0": datetime(2026, 9, 30, tzinfo=timezone.utc),
    "15.1": datetime(2027, 3, 31, tzinfo=timezone.utc),
}
PROXMOX_VE_EOL_UTC_BY_CYCLE_FALLBACK: dict[str, datetime] = {
    "8": datetime(2026, 8, 31, tzinfo=timezone.utc),
}
PROXMOX_BS_EOL_UTC_BY_CYCLE_FALLBACK: dict[str, datetime] = {
    "3": datetime(2026, 8, 31, tzinfo=timezone.utc),
}
# Current cycles only (no backfill of older ones). NetBSD and Proxmox Mail Gateway
# have no current cycle with a published end date, so their fallbacks are empty.
PROXMOX_MG_EOL_UTC_BY_CYCLE_FALLBACK: dict[str, datetime] = {}
ALPINE_EOL_UTC_BY_CYCLE_FALLBACK: dict[str, datetime] = {
    "3.23": datetime(2027, 11, 1, tzinfo=timezone.utc),
    "3.24": datetime(2028, 6, 1, tzinfo=timezone.utc),
}
MAGEIA_EOL_UTC_BY_CYCLE_FALLBACK: dict[str, datetime] = {
    "10": datetime(2028, 3, 31, tzinfo=timezone.utc),
}
LINUXMINT_EOL_UTC_BY_CYCLE_FALLBACK: dict[str, datetime] = {
    "22.3": datetime(2029, 4, 30, tzinfo=timezone.utc),
    "27": datetime(2031, 4, 30, tzinfo=timezone.utc),
}
MXLINUX_EOL_UTC_BY_CYCLE_FALLBACK: dict[str, datetime] = {
    "25": datetime(2030, 6, 30, tzinfo=timezone.utc),
}
ANTIX_EOL_UTC_BY_CYCLE_FALLBACK: dict[str, datetime] = {
    "26": datetime(2030, 7, 30, tzinfo=timezone.utc),
}
NETBSD_EOL_UTC_BY_CYCLE_FALLBACK: dict[str, datetime] = {}
LIFECYCLE_EOL_SOURCES: tuple[tuple[str, str, str, dict[str, datetime]], ...] = (
    ("nixos", r"^(\d+\.\d+)", LIFECYCLE_NIXOS_URL, NIXOS_EOL_UTC_BY_CYCLE_FALLBACK),
    ("freebsd", r"^(\d+\.\d+)", LIFECYCLE_FREEBSD_URL, FREEBSD_EOL_UTC_BY_CYCLE_FALLBACK),
    ("proxmox ve", r"^(\d+)", LIFECYCLE_PROXMOX_VE_URL, PROXMOX_VE_EOL_UTC_BY_CYCLE_FALLBACK),
    ("proxmox backup server", r"^(\d+)", LIFECYCLE_PROXMOX_BS_URL, PROXMOX_BS_EOL_UTC_BY_CYCLE_FALLBACK),
    ("proxmox mail gateway", r"^(\d+)", LIFECYCLE_PROXMOX_MG_URL, PROXMOX_MG_EOL_UTC_BY_CYCLE_FALLBACK),
    ("alpine", r"^(\d+\.\d+)", LIFECYCLE_ALPINE_URL, ALPINE_EOL_UTC_BY_CYCLE_FALLBACK),
    ("mageia", r"^(\d+)", LIFECYCLE_MAGEIA_URL, MAGEIA_EOL_UTC_BY_CYCLE_FALLBACK),
    ("linux mint", r"^(\d+(?:\.\d+)?)", LIFECYCLE_LINUXMINT_URL, LINUXMINT_EOL_UTC_BY_CYCLE_FALLBACK),
    ("mx linux", r"^(\d+)", LIFECYCLE_MXLINUX_URL, MXLINUX_EOL_UTC_BY_CYCLE_FALLBACK),
    ("antix", r"^(\d+)", LIFECYCLE_ANTIX_URL, ANTIX_EOL_UTC_BY_CYCLE_FALLBACK),
    ("netbsd", r"^(\d+)", LIFECYCLE_NETBSD_URL, NETBSD_EOL_UTC_BY_CYCLE_FALLBACK),
)
# Local .torrent filename -> (check name, group 1 = version) for removal candidates
# of the LIFECYCLE_EOL_SOURCES distros. FreeBSD supports the previous major
# alongside the current one, so an older release is kept until its own EOL date.
# The same retain-until-EOL policy applies to every entry here (and to NetBSD).
LIFECYCLE_FEED_FILENAME_PATTERNS: tuple[tuple[str, str], ...] = (
    (r"^alpine-standard-(\d+\.\d+)\.\d+-x86_64\.iso\.torrent$", "Alpine Standard x86_64"),
    (r"^Mageia-(\d+)-x86_64\.torrent$", "Mageia x86_64"),
    (r"^linuxmint-(\d+(?:\.\d+)?)-(?:cinnamon|mate|xfce)-64bit\.iso\.torrent$", "Linux Mint"),
    (r"^MX-(\d+\.\d+)_[A-Za-z0-9_]+_x64\.iso\.torrent$", "MX Linux"),
    (r"^antiX-(\d+\.\d+(?:\.\d+)?)_x64-full\.iso\.torrent$", "antiX Full x64"),
    (r"^NetBSD-(\d+\.\d+(?:\.\d+)?)-(?:amd64|x86_64)[A-Za-z0-9._-]*\.(?:iso|img|img\.gz)(?:\.xz)?\.torrent$", "NetBSD amd64 ISO"),
    (r"^proxmox-mail-gateway_(\d+\.\d+)-\d+(?:\.iso)?\.torrent$", "Proxmox Mail Gateway"),
    (r"^nixos-graphical-(\d+\.\d+\.\d+)\.[0-9a-f]+-x86_64-linux\.iso\.torrent$", "NixOS Graphical x86_64"),
    (r"^FreeBSD-(\d+\.\d+)-RELEASE-amd64-(?:dvd1|disc1)\.iso(?:\.xz)?\.torrent$", "FreeBSD amd64 RELEASE"),
    (r"^proxmox-ve_(\d+\.\d+)-\d+\.iso\.torrent$", "Proxmox VE"),
    (r"^proxmox-backup-server_(\d+\.\d+)-\d+\.iso\.torrent$", "Proxmox Backup Server"),
)
STALE_MAX_AGE_DAYS_BY_CHECK_PREFIX: dict[str, int] = {
    "Arch Linux ISO": 180,
    "EndeavourOS ISO": 270,
    "Manjaro ": 270,
}
ACTIVITY_STALE_DAYS_DEFAULT = 270
ACTIVITY_STALE_DAYS_BY_CHECK_PREFIX: dict[str, int] = {
    "Arch Linux ISO": 120,
    "EndeavourOS ISO": 180,
    "Manjaro ": 180,
    "Fedora ": 180,
    "Rocky Linux ": 540,
    "AlmaLinux ": 540,
    "Rescuezilla ": 365,
    "Clonezilla ": 365,
}


@dataclass(frozen=True)
class RuntimeConfig:
    http_timeout_seconds: int = DEFAULT_HTTP_TIMEOUT
    debug_rescuezilla: bool = False
    debug_foss: bool = False
    activity_stale_days_override: Optional[int] = None
    http_workers: int = 32


RUNTIME_CONFIG: ContextVar[RuntimeConfig] = ContextVar("runtime_config", default=RuntimeConfig())
T = TypeVar("T")


@dataclass(frozen=True)
class CheckResult:
    name: str
    source: str
    local: Optional[str]
    upstream: Optional[str]
    status: str  # "OK", "UPDATE", "IDENTICAL", "WARN", "WAITING", "UNKNOWN", "ERROR"
    expires: Optional[str] = None
    detail: str = ""


@dataclass(frozen=True)
class CheckSpec:
    name: str
    local_get: Callable[[list[str]], Optional[str]]
    upstream_get: Callable[[], Optional[str]]
    key_func: Callable[[str], Tuple[int, ...]]


@dataclass(frozen=True)
class RemovalCandidate:
    filename: str
    reason: str


@dataclass(frozen=True)
class CheckTiming:
    name: str
    status: str
    seconds: float


@dataclass(frozen=True)
class FetchTiming:
    url: str
    seconds: float
    count: int


@dataclass(frozen=True)
class FailedFetch:
    url: str
    seconds: float
    error: str


@dataclass
class SingleflightCall:
    event: threading.Event
    waiters: int = 0
    result: object = None
    error: Optional[BaseException] = None


@dataclass(frozen=True)
class RunTimingSummary:
    total_seconds: float
    checks: list[CheckTiming]
    fetch_calls: int
    cache_hits: int
    disk_cache_hits: int
    inflight_waits: int
    live_fetches: int
    live_fetch_seconds: float
    fetches: list[FetchTiming]
    workers: int = 0
    python_cache_hits: int = 0
    phases: list[tuple[str, float]] = field(default_factory=list)
    run_at: Optional[datetime] = None
    fetch_retries: int = 0
    retried_fetches: list[FetchTiming] = field(default_factory=list)
    failed_fetches: list[FailedFetch] = field(default_factory=list)


class TimingCollector:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.fetch_calls = 0
        self.cache_hits = 0
        self.disk_cache_hits = 0
        self.inflight_waits = 0
        self.live_fetches = 0
        self.live_fetch_seconds = 0.0
        self.python_cache_hits = 0
        self.live_fetch_by_url: dict[str, FetchTiming] = {}
        self.fetch_retries = 0
        self.retry_fetch_by_url: dict[str, FetchTiming] = {}
        self.failed_fetches: list[FailedFetch] = []
        self.prewarm_wave1_seconds: Optional[float] = None
        self.prewarm_wave2_seconds: Optional[float] = None

    def record_fetch_call(self) -> None:
        with self._lock:
            self.fetch_calls += 1

    def record_cache_hit(self) -> None:
        with self._lock:
            self.cache_hits += 1

    def record_disk_cache_hit(self) -> None:
        with self._lock:
            self.disk_cache_hits += 1

    def record_inflight_wait(self) -> None:
        with self._lock:
            self.inflight_waits += 1

    def record_python_cache_hit(self) -> None:
        with self._lock:
            self.python_cache_hits += 1

    def record_live_fetch(self, url: str, seconds: float) -> None:
        with self._lock:
            self.live_fetches += 1
            self.live_fetch_seconds += seconds
            current = self.live_fetch_by_url.get(url)
            if current is None:
                self.live_fetch_by_url[url] = FetchTiming(url=url, seconds=seconds, count=1)
            else:
                self.live_fetch_by_url[url] = FetchTiming(
                    url=url,
                    seconds=current.seconds + seconds,
                    count=current.count + 1,
                )

    def record_fetch_retry(self, url: str, seconds: float) -> None:
        with self._lock:
            self.fetch_retries += 1
            current = self.retry_fetch_by_url.get(url)
            if current is None:
                self.retry_fetch_by_url[url] = FetchTiming(url=url, seconds=seconds, count=1)
            else:
                self.retry_fetch_by_url[url] = FetchTiming(
                    url=url,
                    seconds=current.seconds + seconds,
                    count=current.count + 1,
                )

    def record_failed_fetch(self, url: str, seconds: float, error: str) -> None:
        """A fetch that exhausted its attempts on a network error (seconds is the
        final attempt only). Distinct from RETRY rows: with retries=0 a stalled
        primary mirror that falls through to a fallback leaves no other trace."""
        with self._lock:
            self.failed_fetches.append(FailedFetch(url=url, seconds=seconds, error=error))

    def record_prewarm_wave(self, wave: int, seconds: float) -> None:
        with self._lock:
            if wave == 1:
                self.prewarm_wave1_seconds = seconds
            elif wave == 2:
                self.prewarm_wave2_seconds = seconds


# Stored as a ContextVar (not threading.local) so that contextvars.copy_context()
# propagates the active collector into ThreadPoolExecutor workers — see submit_ctx().
TIMING_COLLECTOR: ContextVar[Optional["TimingCollector"]] = ContextVar("timing_collector", default=None)


def counted_lru_cache(maxsize: int = 128, typed: bool = False):
    def decorator(func):
        cached = lru_cache(maxsize=maxsize, typed=typed)(func)
        lock = threading.Lock()

        @wraps(func)
        def wrapper(*args, **kwargs):
            with lock:
                hits_before = cached.cache_info().hits
                result = cached(*args, **kwargs)
                hit = cached.cache_info().hits > hits_before
            if hit:
                collector = TIMING_COLLECTOR.get()
                if collector is not None:
                    collector.record_python_cache_hit()
            return result

        wrapper.cache_clear = cached.cache_clear
        wrapper.cache_info = cached.cache_info
        return wrapper

    return decorator


def cache_load() -> dict:
    try:
        if RESCUEZILLA_CACHE_FILE.exists():
            parsed = json.loads(RESCUEZILLA_CACHE_FILE.read_text(encoding="utf-8"))
            if (
                isinstance(parsed, dict)
                and parsed.get("version") == CACHE_SCHEMA_VERSION
                and isinstance(parsed.get("data"), dict)
            ):
                return parsed["data"]
            if isinstance(parsed, dict) and all(isinstance(k, str) for k in parsed):
                # Backward-compatible fallback for pre-versioned cache files.
                return parsed
    except Exception:
        pass
    return {}


def cache_save(data: dict) -> None:
    try:
        payload = json.dumps(
            {"version": CACHE_SCHEMA_VERSION, "data": data},
            indent=2,
            sort_keys=True,
        )
        tmp_path = RESCUEZILLA_CACHE_FILE.with_name(f"{RESCUEZILLA_CACHE_FILE.name}.tmp")
        tmp_path.write_text(payload, encoding="utf-8")
        tmp_path.replace(RESCUEZILLA_CACHE_FILE)
    except Exception:
        pass


def http_text_cache_keys(url: str) -> tuple[str, str]:
    url_hash = hashlib.sha256(url.encode()).hexdigest()[:24]
    return (
        f"http_dir_listing.{url_hash}.text",
        f"http_dir_listing.{url_hash}.ts",
    )


def lifecycle_cache_keys() -> set[str]:
    keys: set[str] = set()
    for url in (
        LIFECYCLE_DEBIAN_URL,
        LIFECYCLE_FEDORA_URL,
        LIFECYCLE_ROCKY_URL,
        *(source[2] for source in LIFECYCLE_EOL_SOURCES),
    ):
        keys.update(http_text_cache_keys(url))
    return keys


def stale_fallback_cache_text_keys() -> set[str]:
    # Keep only the body, not the timestamp, so --refresh still attempts a live
    # fetch first and uses this solely when stale_on_error=True.
    return {http_text_cache_keys(FEDORA_TORRENTS_URL)[0]}


def cache_refresh_preserving_lifecycle() -> None:
    """Clear the cache while retaining slow-changing lifecycle API entries and
    stale-only fallback bodies for flaky upstream metadata."""
    global _CACHE_DATA, _CACHE_DIRTY
    keep = lifecycle_cache_keys()
    keep.update(stale_fallback_cache_text_keys())
    preserved = {
        key: value
        for key, value in cache_load().items()
        if key in keep and isinstance(value, str)
    }
    if preserved:
        cache_save(preserved)
    else:
        try:
            RESCUEZILLA_CACHE_FILE.unlink()
        except FileNotFoundError:
            pass
    with _CACHE_LOCK:
        _CACHE_DATA = dict(preserved)
        _CACHE_DIRTY = False


_CACHE_DATA: Optional[dict] = None
_CACHE_DIRTY = False


def cache_data() -> dict:
    global _CACHE_DATA
    with _CACHE_LOCK:
        if _CACHE_DATA is None:
            _CACHE_DATA = cache_load()
        return _CACHE_DATA


def cache_get(key: str) -> Optional[str]:
    with _CACHE_LOCK:
        val = cache_data().get(key)
    return val if isinstance(val, str) else None


def cache_set(key: str, value: str) -> None:
    global _CACHE_DIRTY
    with _CACHE_LOCK:
        data = cache_data()
        if data.get(key) == value:
            return
        data[key] = value
        _CACHE_DIRTY = True


def _prune_stale_activity_entries(data: dict) -> int:
    """Remove activity entries not seen in ACTIVITY_CACHE_PRUNE_DAYS days.

    Returns the number of base entries removed.
    """
    cutoff = int(time.time()) - ACTIVITY_CACHE_PRUNE_DAYS * 86400
    stale: list[str] = []
    for key, val in data.items():
        if not (key.startswith("activity.") and key.endswith(".seen_ts")):
            continue
        try:
            if int(val) < cutoff:
                stale.append(key[: -len(".seen_ts")])
        except (ValueError, TypeError):
            pass
    for base in stale:
        for suffix in (".value", ".changed_ts", ".seen_ts"):
            data.pop(f"{base}{suffix}", None)
    return len(stale)


def cache_flush() -> None:
    global _CACHE_DIRTY
    with _CACHE_LOCK:
        data = cache_data()
        if _prune_stale_activity_entries(data):
            _CACHE_DIRTY = True
        if not _CACHE_DIRTY:
            return
        cache_save(data)
        _CACHE_DIRTY = False


atexit.register(cache_flush)


@lru_cache(maxsize=1)
def http_session() -> requests.Session:
    s = requests.Session()
    s.headers.update({"User-Agent": "torrent-freshness-check/1.0"})
    # Default pool_connections=10 is too small for the 25+ distinct hosts we hit.
    # When the LRU pool evicts a host, the next request to that host pays a full
    # TCP + TLS handshake (~100-200ms).  pool_maxsize matches max worker threads
    # so reusable connections aren't discarded under high concurrency.
    # HTTP/2 was tested for this workload and removed: many independent HTTP/1.1
    # connections were faster than multiplexing through an extra client dependency.
    adapter = HTTPAdapter(pool_connections=50, pool_maxsize=50)
    s.mount("https://", adapter)
    s.mount("http://", adapter)
    return s


def rz_debug(msg: str) -> None:
    if runtime_config().debug_rescuezilla:
        print(f"[rescuezilla-debug] {msg}", file=sys.stderr, flush=True)


def foss_debug(msg: str) -> None:
    if runtime_config().debug_foss:
        print(f"[foss-debug] {msg}", file=sys.stderr, flush=True)


def rz_warn(msg: str) -> None:
    print(f"[rescuezilla-warn] {msg}", file=sys.stderr, flush=True)


def source_urls_for_spec(spec: CheckSpec) -> list[str]:
    raw = getattr(spec.upstream_get, "__source_url__", None)
    urls: list[str] = []
    if isinstance(raw, (list, tuple, set)):
        for u in raw:
            s = str(u).strip()
            if s:
                urls.append(s)
    elif isinstance(raw, str):
        for part in raw.split(";"):
            s = part.strip()
            if s:
                urls.append(s)
    return urls


def source_label_for_spec(spec: CheckSpec) -> str:
    return source_label_for_urls(source_urls_for_spec(spec))


def source_label_for_urls(urls: list[str]) -> str:
    source_urls = [u.lower() for u in urls]
    if not source_urls:
        return "-"
    has_foss = any("fosstorrents.com" in u for u in source_urls)
    has_official = any("fosstorrents.com" not in u for u in source_urls)
    if has_official:
        return "Official"
    if has_foss:
        return "FOSS Torrents"
    return "-"


def source_urls_for_label(urls: list[str], label: str) -> list[str]:
    def is_foss(url: str) -> bool:
        return "fosstorrents.com" in url.lower()

    if label == "FOSS Torrents":
        return [u for u in urls if is_foss(u)]
    if label == "Official":
        return [u for u in urls if not is_foss(u)]
    return urls


def source_short(label: str) -> str:
    mapping = {
        "Official": "OFF",
        "FOSS Torrents": "FOSS",
        "-": "-",
    }
    return mapping.get(label, label)


class UpstreamUnavailable(Exception):
    """Raised when a distro has no scrapeable official source in this environment."""


def runtime_config() -> RuntimeConfig:
    return RUNTIME_CONFIG.get()


def timing_collector() -> Optional[TimingCollector]:
    return TIMING_COLLECTOR.get()


def submit_ctx(executor: ThreadPoolExecutor, fn: Callable[..., Any], *args: Any):
    """Submit fn to executor, preserving the caller's contextvars (RuntimeConfig
    and the timing collector) in the worker thread.

    ThreadPoolExecutor does NOT propagate ContextVars to its workers, so without
    this a spawned task reads the default RuntimeConfig (ignoring --timeout and
    debug flags) and a null collector (so its fetches go uncounted). copy_context()
    is evaluated here on the *submitting* thread, snapshotting its current context;
    each task gets a fresh copy so concurrent ctx.run() calls don't collide.
    """
    return executor.submit(copy_context().run, fn, *args)


@contextmanager
def configured_runtime(config: RuntimeConfig):
    token: Token = RUNTIME_CONFIG.set(config)
    try:
        yield
    finally:
        RUNTIME_CONFIG.reset(token)


@contextmanager
def configured_timing(collector: Optional[TimingCollector]):
    token: Token = TIMING_COLLECTOR.set(collector)
    try:
        yield
    finally:
        TIMING_COLLECTOR.reset(token)


def singleflight(key: str, fn: Callable[[], T]) -> T:
    """Run shared work once per process and broadcast the result to waiters."""
    with _SINGLEFLIGHT_LOCK:
        call = _SINGLEFLIGHT_INFLIGHT.get(key)
        if call is None:
            call = SingleflightCall(event=threading.Event(), waiters=1)
            _SINGLEFLIGHT_INFLIGHT[key] = call
            should_run = True
        else:
            call.waiters += 1
            should_run = False
    if not should_run:
        call.event.wait()
        try:
            if call.error is not None:
                raise call.error
            return call.result  # type: ignore[return-value]
        finally:
            with _SINGLEFLIGHT_LOCK:
                call.waiters -= 1
                if call.waiters == 0:
                    _SINGLEFLIGHT_INFLIGHT.pop(key, None)
    try:
        result = fn()
        with _SINGLEFLIGHT_LOCK:
            call.result = result
        return result
    except BaseException as exc:
        with _SINGLEFLIGHT_LOCK:
            call.error = exc
        raise
    finally:
        call.event.set()
        with _SINGLEFLIGHT_LOCK:
            call.waiters -= 1
            if call.waiters == 0:
                _SINGLEFLIGHT_INFLIGHT.pop(key, None)


@contextmanager
def trace_fetches() -> list[str]:
    trace: list[str] = []
    stack = getattr(FETCH_TRACE_LOCAL, "stack", None)
    if stack is None:
        stack = []
        FETCH_TRACE_LOCAL.stack = stack
    stack.append(trace)
    try:
        yield trace
    finally:
        stack.pop()


@contextmanager
def trace_stale_cache_uses() -> list[tuple[str, Optional[int]]]:
    trace: list[tuple[str, Optional[int]]] = []
    stack = getattr(STALE_TRACE_LOCAL, "stack", None)
    if stack is None:
        stack = []
        STALE_TRACE_LOCAL.stack = stack
    stack.append(trace)
    try:
        yield trace
    finally:
        stack.pop()


def _record_stale_cache_use(url: str, cached_ts_raw: Optional[str], now_ts: int) -> None:
    stack = getattr(STALE_TRACE_LOCAL, "stack", None)
    if not stack:
        return
    try:
        age: Optional[int] = max(0, now_ts - int(cached_ts_raw)) if cached_ts_raw else None
    except (ValueError, TypeError):
        age = None
    stack[-1].append((url, age))


def format_cache_age(seconds: Optional[int]) -> str:
    if seconds is None:
        return "age unknown"
    if seconds < 3600:
        return f"{seconds // 60}m old"
    if seconds < 86400:
        return f"{seconds // 3600}h old"
    return f"{seconds // 86400}d old"


def apply_stale_cache_warning(
    result: CheckResult, stale_uses: list[tuple[str, Optional[int]]]
) -> CheckResult:
    """Mark a result whose upstream listing came from an expired cache entry.

    An OK computed from a stale listing is "matches the last listing we managed
    to fetch", not "verified against current upstream", so OK becomes WARN.
    Other statuses keep their status and just gain the note.
    """
    if not stale_uses:
        return result
    ages = [age for _, age in stale_uses if age is not None]
    age_text = format_cache_age(max(ages) if ages else None)
    urls = ", ".join(dict.fromkeys(url for url, _ in stale_uses))
    note = (
        f"upstream listing served from stale cache ({age_text}: {urls}) after live fetch failed; "
        "not verified against current upstream"
    )
    return replace_result_status_detail(
        result,
        status="WARN" if result.status == "OK" else None,
        detail=append_detail(result.detail, note),
    )


def list_torrent_filenames(torrent_dir: Path) -> list[str]:
    if not torrent_dir.exists():
        raise FileNotFoundError(f"Torrent directory does not exist: {torrent_dir}")
    return [p.name for p in torrent_dir.glob("*.torrent")]


def run_self_test() -> int:
    test_file = Path(__file__).with_name("test_torrent_freshness.py")
    if not test_file.exists():
        print(f"ERROR: test file not found: {test_file}")
        return 1
    cmd = [sys.executable, "-m", "unittest", test_file.name]
    completed = subprocess.run(cmd, cwd=str(test_file.parent))
    return int(completed.returncode)


def list_checks_command(
    torrent_dir: Path,
    only_filters: Optional[set[str]] = None,
) -> int:
    try:
        filenames = list_torrent_filenames(torrent_dir) if torrent_dir.exists() else []
        checks = [
            c for c in make_checks(filenames, resolve_ubuntu_series=False, only_filters=only_filters)
            if check_selected(c.name, only_filters)
        ]
    except Exception as e:
        print(f"ERROR: {e}")
        return 1

    if not checks:
        print("No checks selected")
        return 1

    for spec in checks:
        print(spec.name)
    return 0


def format_timing_summary(
    summary: RunTimingSummary,
    top_n: int = 10,
    show_all: bool = False,
    show_phases: bool = False,
) -> list[str]:
    lines = [
        (
            "TIMINGS | "
            + (f"at={summary.run_at.strftime('%Y-%m-%d %H:%M:%S')} | " if summary.run_at else "")
            + f"total={summary.total_seconds:.3f}s | "
            f"jobs={summary.workers} | "
            f"checks={len(summary.checks)} | "
            f"fetches={summary.fetch_calls} | "
            f"disk={summary.disk_cache_hits} | "
            f"mem={summary.cache_hits} | "
            f"py_cache={summary.python_cache_hits} | "
            f"inflight={summary.inflight_waits} | "
            f"live={summary.live_fetches} | "
            f"live_t={summary.live_fetch_seconds:.2f}s"
            + (
                f" | retries={summary.fetch_retries}"
                if summary.fetch_retries > 0
                else ""
            )
            + (
                f" | par={summary.live_fetch_seconds / summary.total_seconds:.1f}x"
                if summary.total_seconds > 0 and summary.live_fetch_seconds > summary.total_seconds
                else ""
            )
        )
    ]
    if show_phases or show_all:
        for phase_name, phase_seconds in summary.phases:
            lines.append(f"PHASE  | {phase_seconds:6.3f}s | {phase_name}")
    ordered_checks = sorted(summary.checks, key=lambda item: item.seconds, reverse=True)
    visible_checks = ordered_checks if show_all else ordered_checks[:max(0, top_n)]
    for timing in visible_checks:
        lines.append(f"TIMING | {timing.seconds:6.2f}s | {timing.status:9} | {timing.name}")
    if summary.retried_fetches:
        ordered_retries = sorted(summary.retried_fetches, key=lambda item: item.seconds, reverse=True)
        for retry in ordered_retries:
            tag = " [prewarm]" if is_prewarm_url(retry.url) else ""
            lines.append(f"RETRY  | {retry.seconds:6.2f}s | x{retry.count:<2}     | {retry.url}{tag}")
    for failed in sorted(summary.failed_fetches, key=lambda item: item.seconds, reverse=True):
        tag = " [prewarm]" if is_prewarm_url(failed.url) else ""
        lines.append(f"FAIL   | {failed.seconds:6.2f}s | {failed.error} | {failed.url}{tag}")
    ordered_fetches = sorted(summary.fetches, key=lambda item: item.seconds, reverse=True)
    visible_fetches = ordered_fetches if show_all else ordered_fetches[:max(0, min(10, top_n))]
    for fetch in visible_fetches:
        tag = " [prewarm]" if is_prewarm_url(fetch.url) else ""
        lines.append(f"FETCH  | {fetch.seconds:6.2f}s | x{fetch.count:<2}     | {fetch.url}{tag}")
    return lines


def request_headers_for_url(url: str) -> Optional[dict[str, str]]:
    host = urlparse(url).netloc.lower()
    if host.endswith("mxlinux.org"):
        return {
            "User-Agent": (
                "Mozilla/5.0 (X11; Linux x86_64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/134.0.0.0 Safari/537.36"
            ),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
            "Referer": "https://mxlinux.org/",
        }
    return None


@dataclass
class HostHealth:
    failures: list[float]
    quarantined_until: float = 0.0


def _host_of(url: str) -> str:
    return urlparse(url).netloc.lower()


def host_is_quarantined(url: str, now: Optional[float] = None) -> bool:
    host = _host_of(url)
    if not host:
        return False
    ts = time.time() if now is None else now
    with HOST_HEALTH_LOCK:
        state = HOST_HEALTH.get(host)
        if state is None:
            return False
        return state.quarantined_until > ts


def record_host_failure(url: str, now: Optional[float] = None) -> bool:
    """Record a network failure for url's host. Returns True if this trip
    quarantined the host."""
    host = _host_of(url)
    if not host:
        return False
    ts = time.time() if now is None else now
    cutoff = ts - HOST_QUARANTINE_WINDOW_SECONDS
    with HOST_HEALTH_LOCK:
        state = HOST_HEALTH.get(host)
        if state is None:
            state = HostHealth(failures=[])
            HOST_HEALTH[host] = state
        state.failures = [t for t in state.failures if t > cutoff]
        state.failures.append(ts)
        if state.quarantined_until > ts:
            return False
        if len(state.failures) >= HOST_QUARANTINE_THRESHOLD:
            state.quarantined_until = ts + HOST_QUARANTINE_DURATION_SECONDS
            return True
        return False


def record_host_success(url: str) -> None:
    host = _host_of(url)
    if not host:
        return
    with HOST_HEALTH_LOCK:
        state = HOST_HEALTH.get(host)
        if state is None:
            return
        state.failures.clear()


def reset_host_health() -> None:
    """Test helper: drop all quarantine state."""
    with HOST_HEALTH_LOCK:
        HOST_HEALTH.clear()


def _seed_http_text_cache(cache_key: tuple[str, HttpTimeout], text: str) -> None:
    """Insert text into the in-memory HTTP_TEXT_CACHE under cache_key, with the
    same LRU eviction a live fetch uses. Lets a disk-cache hit also satisfy later
    plain fetch_text() consumers of the same URL without a network round-trip."""
    with HTTP_TEXT_CACHE_LOCK:
        if cache_key in HTTP_TEXT_CACHE:
            HTTP_TEXT_CACHE.move_to_end(cache_key)
        elif len(HTTP_TEXT_CACHE) >= HTTP_TEXT_CACHE_MAX_ENTRIES:
            HTTP_TEXT_CACHE.popitem(last=False)
        HTTP_TEXT_CACHE[cache_key] = text


def _remember_failed_fetch(cache_key: tuple[str, HttpTimeout], exc_type: type[Exception], message: str) -> None:
    with HTTP_TEXT_CACHE_LOCK:
        HTTP_TEXT_FAILED[cache_key] = (time.monotonic() + HTTP_TEXT_FAILED_TTL_SECONDS, exc_type, message)


def fetch_text(url: str, timeout: Optional[HttpTimeout] = None, retries: Optional[int] = None) -> str:
    used_timeout = runtime_config().http_timeout_seconds if timeout is None else timeout
    used_retries = HTTP_TIMEOUT_RETRIES if retries is None else retries
    # Cache key includes timeout so that calls with different timeouts do not
    # share cached results.  Headers are derived solely from the URL hostname
    # (request_headers_for_url) and add no independent state, so they are
    # intentionally excluded from the key.
    cache_key = (url, used_timeout)
    trace_stack = getattr(FETCH_TRACE_LOCAL, "stack", [])
    collector = timing_collector()
    if collector is not None:
        collector.record_fetch_call()
    fetch_event: Optional[threading.Event] = None
    while True:
        should_fetch = False
        with HTTP_TEXT_CACHE_LOCK:
            cached = HTTP_TEXT_CACHE.get(cache_key)
            failed = HTTP_TEXT_FAILED.get(cache_key)
            if failed is not None and failed[0] <= time.monotonic():
                HTTP_TEXT_FAILED.pop(cache_key, None)
                failed = None
            if cached is not None:
                HTTP_TEXT_CACHE.move_to_end(cache_key)
                fetch_event = None
            elif failed is not None:
                fetch_event = None
            else:
                fetch_event = HTTP_TEXT_INFLIGHT.get(cache_key)
                if fetch_event is None:
                    fetch_event = threading.Event()
                    HTTP_TEXT_INFLIGHT[cache_key] = fetch_event
                    should_fetch = True
        if cached is not None:
            if collector is not None:
                collector.record_cache_hit()
            if trace_stack:
                trace_stack[-1].append(url)
            return cached
        if failed is not None:
            if collector is not None:
                collector.record_cache_hit()
            raise failed[1](failed[2])
        if should_fetch:
            break
        assert fetch_event is not None
        if collector is not None:
            collector.record_inflight_wait()
        if os.environ.get("TF_INFLIGHT_DEBUG"):
            print(f"[inflight-wait] {url}", file=sys.stderr, flush=True)
        fetch_event.wait()

    is_foss_url = "fosstorrents.com" in url.lower()
    request_headers = request_headers_for_url(url)

    try:
        if host_is_quarantined(url):
            raise UpstreamUnavailable(f"Host quarantined after repeated failures: {url}")
        for attempt in range(used_retries + 1):
            try:
                fetch_started = time.perf_counter()
                r = http_session().get(url, timeout=used_timeout, headers=request_headers)
                if collector is not None:
                    collector.record_live_fetch(url, time.perf_counter() - fetch_started)
                record_host_success(url)
                if r.status_code in RETRYABLE_HTTP_STATUS:
                    if attempt < used_retries:
                        time.sleep(HTTP_TIMEOUT_BACKOFF_SECONDS * (attempt + 1))
                        continue
                    if is_foss_url:
                        raise UpstreamUnavailable(f"Upstream unavailable (HTTP {r.status_code}): {url}")
                    raise RuntimeError(f"Failed to fetch {url}: upstream returned HTTP {r.status_code} after retries")
                if r.status_code in {404, 410}:
                    raise UpstreamUnavailable(f"Upstream unavailable ({r.status_code}): {url}")
                if r.status_code in {401, 403}:
                    raise UpstreamUnavailable(f"Access blocked ({r.status_code}): {url}")
                if 400 <= r.status_code < 500:
                    raise RuntimeError(f"Client error ({r.status_code}) for {url}")
                r.raise_for_status()
                _seed_http_text_cache(cache_key, r.text)
                if trace_stack:
                    trace_stack[-1].append(url)
                return r.text
            except requests.exceptions.SSLError as e:
                record_host_failure(url)
                if collector is not None:
                    collector.record_failed_fetch(url, time.perf_counter() - fetch_started, type(e).__name__)
                _remember_failed_fetch(
                    cache_key, UpstreamUnavailable, f"TLS certificate verification failed: {url} ({e})"
                )
                raise UpstreamUnavailable(f"TLS certificate verification failed: {url} ({e})") from e
            except (requests.Timeout, requests.ConnectionError, requests.exceptions.ChunkedEncodingError) as e:
                if attempt < used_retries:
                    time.sleep(HTTP_TIMEOUT_BACKOFF_SECONDS * (attempt + 1))
                    if collector is not None:
                        collector.record_fetch_retry(url, time.perf_counter() - fetch_started)
                    continue
                record_host_failure(url)
                if collector is not None:
                    collector.record_failed_fetch(url, time.perf_counter() - fetch_started, type(e).__name__)
                if is_foss_url:
                    _remember_failed_fetch(
                        cache_key, UpstreamUnavailable, f"Upstream unavailable (network): {url}"
                    )
                    raise UpstreamUnavailable(f"Upstream unavailable (network): {url}") from e
                _remember_failed_fetch(cache_key, RuntimeError, f"Failed to fetch {url}: {e}")
                raise RuntimeError(f"Failed to fetch {url}: {e}") from e
            except requests.RequestException as e:
                raise RuntimeError(f"Failed to fetch {url}: {e}") from e
        raise RuntimeError(f"Failed to fetch {url}: unknown error")
    finally:
        if fetch_event is not None:
            with HTTP_TEXT_CACHE_LOCK:
                current = HTTP_TEXT_INFLIGHT.get(cache_key)
                if current is fetch_event:
                    HTTP_TEXT_INFLIGHT.pop(cache_key, None)
            fetch_event.set()


def fetch_redirect_location(url: str, timeout: Optional[int] = None) -> Optional[str]:
    used_timeout = runtime_config().http_timeout_seconds if timeout is None else timeout
    collector = timing_collector()
    if collector is not None:
        collector.record_fetch_call()
    request_headers = request_headers_for_url(url)
    if host_is_quarantined(url):
        raise UpstreamUnavailable(f"Host quarantined after repeated failures: {url}")
    fetch_started = time.perf_counter()
    try:
        r = http_session().head(url, timeout=used_timeout, headers=request_headers, allow_redirects=False)
    except requests.exceptions.SSLError as e:
        record_host_failure(url)
        raise UpstreamUnavailable(f"TLS certificate verification failed: {url} ({e})") from e
    except (requests.Timeout, requests.ConnectionError) as e:
        record_host_failure(url)
        raise RuntimeError(f"Failed to fetch {url}: {e}") from e
    except requests.RequestException as e:
        raise RuntimeError(f"Failed to fetch {url}: {e}") from e
    record_host_success(url)
    if collector is not None:
        collector.record_live_fetch(url, time.perf_counter() - fetch_started)
    if r.status_code in {404, 410}:
        raise UpstreamUnavailable(f"Upstream unavailable ({r.status_code}): {url}")
    if r.status_code in {401, 403}:
        raise UpstreamUnavailable(f"Access blocked ({r.status_code}): {url}")
    if r.status_code in RETRYABLE_HTTP_STATUS or r.status_code >= 500:
        raise RuntimeError(f"Failed to fetch {url}: upstream returned HTTP {r.status_code}")
    if r.is_redirect or r.status_code in {301, 302, 303, 307, 308}:
        return r.headers.get("Location")
    return None


def fetch_redirect_location_cached(
    url: str,
    max_age_seconds: int = HTTP_DIR_LISTING_CACHE_MAX_AGE_SECONDS,
    timeout: Optional[int] = None,
    stale_on_error: bool = False,
) -> Optional[str]:
    """fetch_redirect_location() with the same short on-disk cache used for listings."""
    url_hash = hashlib.sha256(url.encode()).hexdigest()[:24]
    val_key = f"http_redirect.{url_hash}.location"
    ts_key = f"http_redirect.{url_hash}.ts"

    now_ts = int(time.time())
    cached_location = cache_get(val_key)
    cached_ts_raw = cache_get(ts_key)
    if cached_location and cached_ts_raw:
        try:
            age = now_ts - int(cached_ts_raw)
            if 0 <= age <= max_age_seconds:
                collector = timing_collector()
                if collector is not None:
                    collector.record_disk_cache_hit()
                return cached_location
        except (ValueError, TypeError):
            pass

    try:
        location = fetch_redirect_location(url, timeout=timeout)
    except Exception:
        if stale_on_error and cached_location:
            return cached_location
        raise
    if location:
        cache_set(val_key, location)
        cache_set(ts_key, str(now_ts))
    return location


def fetch_text_cached(
    url: str,
    max_age_seconds: int = HTTP_DIR_LISTING_CACHE_MAX_AGE_SECONDS,
    timeout: Optional[HttpTimeout] = None,
    retries: Optional[int] = None,
    stale_on_error: bool = False,
) -> str:
    """fetch_text() with an on-disk cache layer.

    Used for slowly-changing upstream pages and APIs. A cache hit skips network
    latency entirely on warm runs.

    If stale_on_error=True, an expired cache entry is returned when the live
    fetch fails instead of propagating the exception.
    """
    val_key, ts_key = http_text_cache_keys(url)

    now_ts = int(time.time())
    cached_text = cache_get(val_key)
    cached_ts_raw = cache_get(ts_key)
    if cached_text and cached_ts_raw:
        try:
            age = now_ts - int(cached_ts_raw)
            if 0 <= age <= max_age_seconds:
                collector = timing_collector()
                if collector is not None:
                    collector.record_disk_cache_hit()
                # Seed the in-memory cache so a later plain fetch_text(url) for the
                # same URL is also served without a network call (the disk layer
                # alone doesn't cover plain-fetch consumers). Fresh hits only —
                # never the stale_on_error fallback below, which would poison the
                # plain cache with stale data and mask a live failure for the run.
                used_timeout = runtime_config().http_timeout_seconds if timeout is None else timeout
                _seed_http_text_cache((url, used_timeout), cached_text)
                return cached_text
        except (ValueError, TypeError):
            pass

    try:
        text = fetch_text(url, timeout=timeout, retries=retries)
    except Exception:
        if stale_on_error and cached_text:
            _record_stale_cache_use(url, cached_ts_raw, now_ts)
            return cached_text
        raise
    cache_set(val_key, text)
    cache_set(ts_key, str(now_ts))
    return text


PREWARM_SHARED_URLS: tuple[str, ...] = (
    UBUNTU_META_RELEASE_URL,
    UBUNTU_META_RELEASE_LTS_URL,
    UBUNTU_META_RELEASE_DEVEL_URL,
    FOSSTORRENTS_POPOS_URL,
    FOSSTORRENTS_RESCUEZILLA_URL,
    RESCUEZILLA_DOWNLOAD_URL,   # First fetch inside rescuezilla_upstream_entries; warming here lets the parallel interim resolution skip it.
    # High-fanout single pages where N edition/variant checks share one fetch.
    # Without this they queue behind the first caller via HTTP inflight, parking
    # the rest of the worker pool. Identified empirically by counting fetch_text
    # inflight-wait events per URL across a run.
    FEDORA_TORRENTS_URL,        # 6 Fedora editions/arches
    PROXMOX_DOWNLOADS_URL,      # 4 Proxmox products (VE, Backup Server, PMG, PDM)
    SOLUS_DOWNLOAD_URL,         # 4 Solus editions
    MANJARO_PRODUCTS_X86_PAYLOAD_URL,  # 3 Manjaro editions
    MX_SOURCEFORGE_RSS_URL,     # 4 MX Linux variants
    # Parent/root URLs that appear on a single check's serial fetch chain.
    # Prewarming them removes the first hop from the per-check critical path —
    # 1 caller, not multi-fanout, but they sit on slow tails.
    LIBREOFFICE_STABLE_MIRROR_BASE,   # LibreOffice: base → version dir
    LINUXMINT_STABLE_MIRRORS[0],      # Linux Mint editions: stable/ → series/
    LMDE_MIRRORS[0],                  # LMDE: single fetch, but un-prewarmed it paid a stalled Princeton's full timeout alone in the worker phase (2026-10-16: 3.3s of an 8.1s wall)
    FREEBSD_RELEASES_URL,             # FreeBSD: releases/ → per-version ISO dir; releases/ is the official gate, not staged ISO roots
    MAGEIA_ISO_MIRRORS[0],            # Mageia: iso/ root → per-major fan-out (saves the step-1 fetch on a chain whose step 2 is itself an internal ThreadPoolExecutor)
)


def is_prewarm_url(url: str) -> bool:
    """True for a URL fetched by prewarm_shared_upstream() (either wave)."""
    return url in PREWARM_SHARED_URLS or url.startswith(UBUNTU_RELEASES_BASE + "/")

def prewarm_shared_upstream() -> None:
    """Pre-fetch high-fanout shared URLs in parallel before per-check dispatch.

    Multiple checks transitively need the same upstream pages — Ubuntu's two
    meta-release feeds drive ~10 Ubuntu/flavor checks, FOSS Torrents Pop!_OS and
    Rescuezilla pages each drive 2-4 variant checks. Without this, the first
    per-check worker to reach one of those URLs serializes the rest behind an
    LRU lock or an HTTP_TEXT_INFLIGHT wait, costing worker parallelism for the
    duration of the underlying fetch.

    A second wave prewarms Ubuntu per-series mirror pages (Desktop + Live Server
    share one fetch per series), which can only be enumerated after meta-release
    is in cache from the first wave.

    Best-effort: failures are swallowed so any real downstream check still gets
    to surface its own error.
    """
    if not PREWARM_SHARED_URLS:
        return

    collector = timing_collector()

    def warm(url: str) -> None:
        try:
            if url == LINUXMINT_STABLE_MIRRORS[0]:
                # Warm via the real resolver (short primary timeout, AARNet
                # fallback, result memoized) so a stalled Princeton costs the
                # prewarm ~3s once instead of a full 8s+retry that the workers
                # then repay.
                linuxmint_upstream_editions()
                return
            if url == MAGEIA_ISO_MIRRORS[0]:
                mageia_upstream()
                return
            if url == LMDE_MIRRORS[0]:
                lmde_upstream_latest()
                return
            # Use the disk-cache-aware path so a warm on-disk cache short-circuits
            # the prewarm network call (fetch_text_cached still populates the
            # in-memory cache that plain-fetch_text consumers share).
            # retries=0: a failed prewarm is swallowed and the real consumer
            # fetches again, so an in-prewarm retry (timeout + backoff + timeout)
            # only stretches wave 1 — it is bounded by one timeout this way.
            fetch_text_cached(url, retries=0)
        except Exception:
            pass

    # Each wave is timed on its own (not just the combined phase mark the
    # caller takes) so a slow run can tell whether the fixed-URL fan-out
    # (wave 1, fully parallel — bounded by its single slowest fetch) or the
    # per-series Ubuntu pages (wave 2, which first waits on
    # ubuntu_supported_series() resolving from wave 1's cache) is responsible.
    prewarm_jobs = [(warm, url) for url in PREWARM_SHARED_URLS]
    wave1_start = time.perf_counter()
    with ThreadPoolExecutor(max_workers=len(prewarm_jobs)) as ex:
        for fut in [submit_ctx(ex, fn, url) for fn, url in prewarm_jobs]:
            fut.result()
    if collector is not None:
        collector.record_prewarm_wave(1, time.perf_counter() - wave1_start)

    # Second wave: Ubuntu per-series release pages. Each supported series has a
    # Desktop + Live Server check pair that both fetch the same release page;
    # without this the second of each pair inflight-waits on the first.
    try:
        series = ubuntu_supported_series()
    except Exception:
        return
    if not series:
        return

    def warm_series(s: str) -> None:
        # Through the real resolver (short primary timeout, mirror fallback) so
        # the workers' later call hits the same cache/failure-memo keys.
        try:
            ubuntu_release_page_text(s)
        except Exception:
            pass

    wave2_start = time.perf_counter()
    with ThreadPoolExecutor(max_workers=len(series)) as ex:
        for fut in [submit_ctx(ex, warm_series, s) for s in series]:
            fut.result()
    if collector is not None:
        collector.record_prewarm_wave(2, time.perf_counter() - wave2_start)


def parse_iso_date(value: str) -> Optional[datetime]:
    try:
        return datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except Exception:
        return None


# endoflife.date feeds that could not be fetched live this run: url -> age in
# seconds of the cached copy used instead (None = no cache, fallback table used).
LIFECYCLE_FEED_ISSUES: dict[str, Optional[int]] = {}
LIFECYCLE_FEED_ISSUES_LOCK = threading.Lock()


def _note_lifecycle_feed_issue(url: str, age: Optional[int]) -> None:
    with LIFECYCLE_FEED_ISSUES_LOCK:
        LIFECYCLE_FEED_ISSUES[url] = age


def lifecycle_feed_issue_note() -> Optional[str]:
    """One-line run note when an endoflife.date feed was unreachable, else None."""
    with LIFECYCLE_FEED_ISSUES_LOCK:
        issues = dict(LIFECYCLE_FEED_ISSUES)
    if not issues:
        return None
    ages = [age for age in issues.values() if age is not None]
    fallback = [url for url, age in issues.items() if age is None]
    parts = []
    if ages:
        parts.append(f"{len(ages)} using cached copies up to {format_cache_age(max(ages))}")
    if fallback:
        slugs = sorted(urlparse(u).path.rsplit("/", 1)[-1].removesuffix(".json") for u in fallback)
        parts.append(f"{len(fallback)} using built-in fallback tables ({', '.join(slugs)})")
    return (
        "NOTE: endoflife.date unreachable; expiry dates and removal candidates may be out of date "
        f"({'; '.join(parts)})"
    )


def lifecycle_api_text(url: str) -> str:
    with trace_stale_cache_uses() as stale_uses:
        try:
            text = fetch_text_cached(
                url,
                max_age_seconds=LIFECYCLE_CACHE_MAX_AGE_SECONDS,
                retries=0,
                stale_on_error=True,
            )
        except Exception:
            _note_lifecycle_feed_issue(url, None)
            raise
    if stale_uses:
        ages = [age for _, age in stale_uses if age is not None]
        _note_lifecycle_feed_issue(url, max(ages) if ages else None)
        # Keep the per-check stale-cache WARN working for any enclosing trace.
        outer = getattr(STALE_TRACE_LOCAL, "stack", None)
        if outer:
            outer[-1].extend(stale_uses)
    return text


@counted_lru_cache(maxsize=2)
def lifecycle_release_dates_from_api(url: str) -> dict[int, datetime]:
    out: dict[int, datetime] = {}
    raw = lifecycle_api_text(url)
    parsed = json.loads(raw)
    if not isinstance(parsed, list):
        return out
    for item in parsed:
        if not isinstance(item, dict):
            continue
        cycle = str(item.get("cycle", "")).strip()
        release = str(item.get("releaseDate", "")).strip()
        if not cycle or not release:
            continue
        m = re.match(r"^(\d+)", cycle)
        if not m:
            continue
        major = int(m.group(1))
        dt = parse_iso_date(release)
        if dt is None:
            continue
        if major not in out or dt > out[major]:
            out[major] = dt
    return out


def lifecycle_eol_by_cycle(url: str, fallback: dict[str, datetime]) -> dict[str, Optional[datetime]]:
    """cycle -> EOL date from an endoflife.date feed (None when none is published)."""
    try:
        parsed = json.loads(lifecycle_api_text(url))
    except Exception:
        return dict(fallback)
    out: dict[str, Optional[datetime]] = {}
    if isinstance(parsed, list):
        for item in parsed:
            if not isinstance(item, dict):
                continue
            cycle = str(item.get("cycle", "")).strip()
            eol = item.get("eol")
            if cycle:
                out[cycle] = parse_iso_date(eol) if isinstance(eol, str) else None
    return out or dict(fallback)


def lifecycle_feed_support_end_date(
    name: str, local: Optional[str], upstream: Optional[str]
) -> Optional[datetime]:
    name_l = name.lower()
    for prefix, cycle_re, url, fallback in LIFECYCLE_EOL_SOURCES:
        if not name_l.startswith(prefix):
            continue
        for value in (local, upstream):
            m = re.match(cycle_re, value or "")
            if m:
                eols = lifecycle_eol_by_cycle(url, fallback)
                cycle = m.group(1)
                # Some feeds list the first release of a major as just "22".
                return eols.get(cycle, eols.get(cycle.split(".")[0]))
        return None
    return None


def debian_release_dates() -> dict[int, datetime]:
    try:
        parsed = lifecycle_release_dates_from_api(LIFECYCLE_DEBIAN_URL)
        # The feed can lag a new release; the table fills in what it lacks.
        return {**DEBIAN_RELEASE_UTC_BY_MAJOR_FALLBACK, **parsed}
    except Exception:
        return DEBIAN_RELEASE_UTC_BY_MAJOR_FALLBACK


@counted_lru_cache(maxsize=1)
def debian_current_version() -> Optional[str]:
    def resolve() -> Optional[str]:
        pattern = r"debian-(\d+\.\d+\.\d+)-amd64-netinst\.iso\.torrent"
        # Official cdimage.debian.org tried first — see the kernel.org latency
        # note above LINUXMINT_STABLE_MIRRORS. Primary gets a short timeout since
        # it's known to occasionally be slow-but-successful (never raises on its
        # own, so an error-only fallback alone never catches it) — see
        # DEBIAN_PRIMARY_TIMEOUT_SECONDS above.
        for url, stale, timeout in (
            (DEBIAN_NETINST_TORRENTS_URL, False, DEBIAN_PRIMARY_TIMEOUT_SECONDS),
            (DEBIAN_NETINST_TORRENTS_MIRROR_URL, True, None),
        ):
            try:
                text = fetch_text_cached(url, retries=0, stale_on_error=stale, timeout=timeout)
                result = latest_value_from_text(text, pattern, numeric_key)
                if result:
                    return result
            except Exception:
                continue
        return None
    return singleflight("debian_current_version", resolve)


def fedora_release_dates() -> dict[int, datetime]:
    try:
        parsed = lifecycle_release_dates_from_api(LIFECYCLE_FEDORA_URL)
        # The feed can lag a new release (F45 was absent on day one); the table fills in what it lacks.
        return {**FEDORA_RELEASE_UTC_BY_MAJOR_FALLBACK, **parsed}
    except Exception:
        return FEDORA_RELEASE_UTC_BY_MAJOR_FALLBACK


@counted_lru_cache(maxsize=1)
def rocky_eol_by_major() -> dict[int, datetime]:
    try:
        raw = lifecycle_api_text(LIFECYCLE_ROCKY_URL)
        parsed = json.loads(raw)
        if not isinstance(parsed, list):
            return RHEL_LIKE_EOL_UTC_BY_MAJOR
        out: dict[int, datetime] = {}
        for item in parsed:
            if not isinstance(item, dict):
                continue
            cycle = str(item.get("cycle", "")).strip()
            eol_val = item.get("eol", "")
            if not cycle or not eol_val or eol_val is False or str(eol_val).lower() == "false":
                continue
            m = re.match(r"^(\d+)", cycle)
            if not m:
                continue
            major = int(m.group(1))
            dt = parse_iso_date(str(eol_val).strip())
            if dt is None:
                continue
            out[major] = dt
        return out or RHEL_LIKE_EOL_UTC_BY_MAJOR
    except Exception:
        return RHEL_LIKE_EOL_UTC_BY_MAJOR


def numeric_key(v: str) -> Tuple[int, ...]:
    nums = tuple(int(n) for n in re.findall(r"\d+", v))
    return nums if nums else (-1,)


def date_key(v: str) -> Tuple[int, ...]:
    parts = v.split(".")
    if all(p.isdigit() for p in parts):
        return tuple(int(p) for p in parts)
    return numeric_key(v)


def manjaro_key(v: str) -> Tuple[int, ...]:
    # Prefer Manjaro build date (YYMMDD), then kernel number.
    m = re.search(r"-(\d{6})-linux(\d+)", v)
    if m:
        return (int(m.group(1)), int(m.group(2)))
    return numeric_key(v)


def popos_key(v: str) -> Tuple[int, ...]:
    m = re.search(r"^(\d+)\.(\d+)_amd64_(?:intel|generic|nvidia)_(\d+)$", v)
    if m:
        return (int(m.group(1)), int(m.group(2)), int(m.group(3)))
    return numeric_key(v)


def popos_release_from_build(v: Optional[str]) -> Optional[str]:
    if not v:
        return None
    m = re.match(r"^(\d+\.\d+)_amd64_(?:intel|generic|nvidia)_\d+$", v, re.I)
    return m.group(1) if m else None


def int_key(v: str) -> Tuple[int, ...]:
    return (int(v),)


def tagged_upstream(url: Any, getter: Callable[[], Optional[str]]) -> Callable[[], Optional[str]]:
    def wrapped() -> Optional[str]:
        return getter()

    setattr(wrapped, "__source_url__", url)
    return wrapped


def regex_check(
    name: str,
    local_pattern: str,
    source_url: str,
    upstream_pattern: str,
    key_func: Callable[[str], Tuple[int, ...]] = numeric_key,
    use_disk_cache: bool = False,
    stale_on_error: bool = False,
    timeout: Optional[int] = None,
    retries: Optional[int] = None,
) -> CheckSpec:
    return CheckSpec(
        name,
        lambda fns, pat=local_pattern, key=key_func: latest_local_match(fns, pat, key),
        tagged_upstream(
            source_url,
            lambda url=source_url, pat=upstream_pattern, key=key_func, cached=use_disk_cache, stale=stale_on_error, to=timeout, rt=retries: latest_upstream_match(
                url, pat, key, cached, timeout=to, retries=rt, stale_on_error=stale
            ),
        ),
        key_func,
    )


@lru_cache(maxsize=REGEX_CACHE_MAXSIZE)
def compiled_regex(pattern: str, flags: int = 0) -> re.Pattern[str]:
    return re.compile(pattern, flags)


def latest_value_from_text(
    text: str,
    pattern: str,
    key_func: Callable[[str], Tuple[int, ...]] = numeric_key,
    flags: int = 0,
) -> Optional[str]:
    pat = compiled_regex(pattern, flags)
    best: Optional[str] = None
    best_key: Optional[Tuple[int, ...]] = None
    for match in pat.finditer(text):
        groups = match.groups()
        value = groups[0] if groups else match.group(0)
        value_key = key_func(value)
        if best_key is None or value_key > best_key:
            best = value
            best_key = value_key
    return best


def latest_local_match(
    filenames: list[str], pattern: str, key_func: Callable[[str], Tuple[int, ...]] = numeric_key
) -> Optional[str]:
    pat = compiled_regex(pattern)
    best: Optional[str] = None
    best_key: Optional[Tuple[int, ...]] = None
    for fn in filenames:
        m = pat.match(fn)
        if m:
            value = m.group(1)
            value_key = key_func(value)
            if best_key is None or value_key > best_key:
                best = value
                best_key = value_key
    return best


def rescuezilla_local_for_codename(
    filenames: list[str], codename: Optional[str]
) -> Optional[str]:
    if codename:
        pattern = (
            rf"^rescuezilla-([A-Za-z0-9._\-]+-64bit\.{re.escape(codename.lower())})"
            r"\.iso\.torrent$"
        )
        match = latest_local_match(filenames, pattern, rescuezilla_key)
        if match is not None:
            return match
    return latest_local_match(
        filenames,
        r"^rescuezilla-([A-Za-z0-9._\-]+-64bit\.[a-z0-9]+)\.iso\.torrent$",
        rescuezilla_key,
    )


def latest_upstream_match(
    url: str, pattern: str, key_func: Callable[[str], Tuple[int, ...]] = numeric_key,
    use_disk_cache: bool = False,
    timeout: Optional[int] = None,
    retries: Optional[int] = None,
    stale_on_error: bool = False,
) -> Optional[str]:
    if use_disk_cache:
        try:
            text = fetch_text_cached(url, timeout=timeout, retries=retries, stale_on_error=stale_on_error)
        except UpstreamUnavailable:
            raise
        except RuntimeError as e:
            if stale_on_error:
                raise UpstreamUnavailable(f"Upstream unavailable: {url} ({e})") from e
            raise
    else:
        text = fetch_text(url, timeout=timeout, retries=retries)
    return latest_value_from_text(text, pattern, key_func)


_FEDORA_PAGE_LOCK = threading.Lock()
_FEDORA_PAGE_MEMO: dict[int, Optional[str]] = {}


def fedora_release_page(major: int) -> Optional[str]:
    """Release-page text, or None if unavailable. Memoized per process, failures
    included, so the six Fedora checks share one probe instead of each re-fetching
    (and re-retrying) a not-yet-published major's 404."""
    with _FEDORA_PAGE_LOCK:
        if major not in _FEDORA_PAGE_MEMO:
            try:
                _FEDORA_PAGE_MEMO[major] = fetch_text_cached(
                    FEDORA_RELEASE_PAGE_URL.format(major=major), retries=0
                )
            except Exception:
                _FEDORA_PAGE_MEMO[major] = None
        return _FEDORA_PAGE_MEMO[major]


def fedora_upstream_with_page_fallback(
    pattern: str, key_func: Callable[[str], Tuple[int, ...]] = numeric_key
) -> Optional[str]:
    """Fedora torrents.json first; on failure probe fedoraproject.org/torrents/<N>/.

    Order: live torrents.json -> release pages (newest candidate first; a not-yet-
    released major 404s and is skipped) -> stale torrents.json cache as last resort.
    """
    try:
        return latest_upstream_match(FEDORA_TORRENTS_URL, pattern, key_func, True, stale_on_error=False)
    except (UpstreamUnavailable, RuntimeError):
        pass
    top = max(fedora_release_dates())
    for major in range(top + 1, top - 2, -1):
        text = fedora_release_page(major)
        if text is None:
            continue
        value = latest_value_from_text(text, pattern, key_func)
        if value:
            return value
    return latest_upstream_match(FEDORA_TORRENTS_URL, pattern, key_func, True, stale_on_error=True)


def nixos_upstream_release() -> Optional[str]:
    location: Optional[str] = None
    try:
        location = fetch_redirect_location_cached(NIXOS_TORRENTS_LATEST_URL)
    except Exception:
        pass
    if location:
        match = re.search(
            r"/releases/tag/v(\d+\.\d+\.\d+\.[0-9a-f]+)(?:$|[?#])",
            location,
        )
        if match:
            return match.group(1)

    return latest_upstream_match(
        NIXOS_TORRENTS_ATOM_URL,
        r"Repository/\d+/v(\d+\.\d+\.\d+\.[0-9a-f]+)",
        numeric_key,
        use_disk_cache=True,
    )


def normalized_page_text(raw_html: str) -> str:
    text = raw_html
    text = re.sub(r"(?is)<script[^>]*>.*?</script>", " ", text)
    text = re.sub(r"(?is)<style[^>]*>.*?</style>", " ", text)
    text = re.sub(r"(?i)<br\s*/?>", "\n", text)
    text = re.sub(r"(?i)</(?:h[1-6]|p|div|li|tr|section|article|td|th)>", "\n", text)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html_lib.unescape(unquote(text))
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    text = re.sub(r"\n+", "\n", text)
    return text.strip()


def foss_feed_text(candidates: tuple[str, ...]) -> Optional[str]:
    for url in candidates:
        try:
            text = unquote(fetch_text(url))
            foss_debug(f"feed fetch ok: {url}")
            return text
        except (RuntimeError, UpstreamUnavailable):
            foss_debug(f"feed fetch failed: {url}")
            continue
    foss_debug("no feed candidate worked")
    return None


def check_selected(name: str, only_filters: Optional[set[str]]) -> bool:
    if not only_filters:
        return True

    name_l = name.lower()
    aliases: dict[str, tuple[str, ...]] = {
        "arch": ("arch linux",),
        "alma": ("almalinux",),
        "almalinux": ("almalinux",),
        "antix": ("antix",),
        "clonezilla": ("clonezilla",),
        "debian": ("debian",),
        "endeavour": ("endeavour",),
        "endeavouros": ("endeavour",),
        "fedora": ("fedora",),
        "haiku": ("haiku",),
        "kali": ("kali",),
        "mint": ("linux mint",),
        "mageia": ("mageia",),
        "manjaro": ("manjaro",),
        "modarchive": ("modarchive",),
        "mx": ("mx linux",),
        "netbsd": ("netbsd",),
        "solus": ("solus",),
        "pop": ("pop!_os", "pop-os", "pop os"),
        "popos": ("pop!_os", "pop-os", "pop os"),
        "pop-os": ("pop!_os", "pop-os", "pop os"),
        "pop os": ("pop!_os", "pop-os", "pop os"),
        "generic": ("pop!_os generic", "pop-os generic", "pop os generic"),
        "raspi": ("raspberry pi os", "raspios"),
        "raspios": ("raspberry pi os", "raspios"),
        "raspberry": ("raspberry pi os", "raspios"),
        "qubes": ("qubes os",),
        "rescuezilla": ("rescuezilla",),
        "rocky": ("rocky linux",),
        "ubuntu": ("ubuntu",),
    }

    for filt in only_filters:
        # Aliases match as plain substrings (some are multi-word, e.g. "arch linux").
        for alias in aliases.get(filt, ()):
            if alias in name_l:
                return True
        # Raw fallback matches the filter as a whole word, not a bare substring, so
        # e.g. "arch" matches "Arch Linux ISO" but not "aarch64" or "modarchive".
        if re.search(rf"\b{re.escape(filt)}\b", name_l):
            return True
    return False


def parse_only_filters(raw: Optional[str]) -> Optional[set[str]]:
    if raw is None:
        return None
    filters = {part.strip().lower() for part in raw.split(",") if part.strip()}
    return filters or None


def rocky_major_from_check_name(name: str) -> Optional[int]:
    m = re.search(r"Rocky Linux (\d+)\b", name, re.I)
    return int(m.group(1)) if m else None


def rocky_dvd_suffix(major: int) -> str:
    # Regex fragment. Rocky 9 uses ...-dvd.torrent and Rocky 8 ...-dvd1.torrent.
    # Rocky 10.0-10.2 were ...-dvd1.torrent too; 10.3 (2026-11) renamed it to
    # ...-dvd.torrent (payload ISO is still dvd1), so all but 9 accept both.
    return "dvd" if major == 9 else "dvd1?"


def rocky_check_name(major: int) -> str:
    return f"Rocky Linux {major} x86_64 {'DVD' if major == 9 else 'DVD1'}"


def rocky_major_versions_to_check(
    local_filenames: list[str],
    now: Optional[datetime] = None,
    allow_network: bool = True,
) -> list[int]:
    if now is None:
        now = datetime.now(timezone.utc)
    pat = re.compile(r"^Rocky-(\d+)\.\d+-x86_64-dvd\d*\.torrent$", re.I)
    local_majors = {int(m.group(1)) for fn in local_filenames if (m := pat.match(fn))}
    # allow_network=False (e.g. --list-checks) uses the static EOL fallback instead
    # of fetching endoflife.date, so check enumeration stays truly local/offline.
    eol_by_major = rocky_eol_by_major() if allow_network else RHEL_LIKE_EOL_UTC_BY_MAJOR
    supported = {major for major, eol in eol_by_major.items() if now < eol}
    latest_supported = {max(supported)} if supported else set()
    return sorted(local_majors | latest_supported)


def version_major(value: Optional[str]) -> Optional[int]:
    if not value:
        return None
    m = re.match(r"^(\d+)", value)
    return int(m.group(1)) if m else None


def distro_major_from_local_upstream(local: Optional[str], upstream: Optional[str]) -> Optional[int]:
    return version_major(local) or version_major(upstream)


def ubuntu_series_from_check_name(name: str) -> Optional[str]:
    m = re.match(r"^Ubuntu (\d+\.\d+)\b", name, re.I)
    return m.group(1) if m else None


@counted_lru_cache(maxsize=1)
def ubuntu_codename_to_series() -> dict[str, str]:
    mapping: dict[str, str] = {}
    texts = list(ubuntu_meta_release_texts())
    for rel in [r for t in texts for r in parse_ubuntu_meta_release(t)]:
        version = parse_ubuntu_version_prefix(rel.get("Version", ""))
        dist_field = rel.get("Dist", "").strip().lower()
        dist_match = re.match(r"([a-z][a-z0-9-]*)", dist_field)
        dist = dist_match.group(1) if dist_match else ""
        if not version or not dist:
            continue
        major, minor = [int(p) for p in version.split(".")[:2]]
        mapping[dist] = f"{major}.{minor:02d}"
    return mapping


def ubuntu_series_for_codename(codename: str) -> Optional[str]:
    codename_l = codename.strip().lower()
    if not codename_l:
        return None
    try:
        return ubuntu_codename_to_series().get(codename_l)
    except Exception:
        return None


def popos_series_from_value(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    m = re.match(r"^(\d+\.\d+)_amd64_(?:intel|generic|nvidia)_\d+$", value, re.I)
    if not m:
        return None
    major, minor = [int(p) for p in m.group(1).split(".")[:2]]
    return f"{major}.{minor:02d}"


def rescuezilla_codename_from_value(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    m = re.search(r"-64bit\.([a-z0-9]+)$", value, re.I)
    return m.group(1).lower() if m else None


def rescuezilla_base_detail(name: str, local: Optional[str], upstream: Optional[str]) -> Optional[str]:
    """For Rescuezilla checks, translate the Ubuntu-base codename in the value
    (e.g. `...64bit.resolute`) into its version, so the row reads "Ubuntu 26.04 base"
    rather than leaving you to recall what "resolute" maps to. Uses the dynamic
    meta-release codename->series map; returns None if it can't resolve."""
    if "rescuezilla" not in name.lower():
        return None
    codename = rescuezilla_codename_from_value(local) or rescuezilla_codename_from_value(upstream)
    if not codename:
        return None
    series = ubuntu_series_for_codename(codename)
    return f"Ubuntu {series} base" if series else None


def debian_eol_detail(name: str, local: Optional[str], upstream: Optional[str], now: datetime) -> Optional[str]:
    if "debian" not in name.lower():
        return None
    major = distro_major_from_local_upstream(local, upstream)
    if major is None:
        return None
    release = debian_release_dates().get(major)
    if release is None:
        return None
    eol = add_months(release, 60)
    if now <= eol:
        return None
    return f"Debian {major} support window ended on {eol.strftime('%Y-%m-%d')}; upstream removal is expected"


def fedora_eol_detail(name: str, local: Optional[str], upstream: Optional[str], now: datetime) -> Optional[str]:
    if "fedora " not in name.lower():
        return None
    major = distro_major_from_local_upstream(local, upstream)
    if major is None:
        return None
    release = fedora_release_dates().get(major)
    if release is None:
        return None
    # Fedora policy is roughly 13 months (until ~1 month after N+2 release).
    eol = add_months(release, 13)
    if now <= eol:
        return None
    return f"Fedora {major} support window ended on {eol.strftime('%Y-%m-%d')}; upstream removal is expected"


def clonezilla_official_version() -> Optional[str]:
    """Latest official Clonezilla stable version from clonezilla.org.

    May lead the torrent provider (FossTorrents), so it's used only to annotate a
    pending release — not as the UPDATE comparison target.

    Uses a 6-hour cache TTL (vs the standard 30-minute listing TTL) because Clonezilla
    releases are infrequent and this is annotation-only.  retries=0 + timeout=3 caps
    the worst-case cold-cache penalty at 3s instead of 18s.
    """
    text = fetch_text_cached(
        CLONEZILLA_STABLE_URL,
        max_age_seconds=RESCUEZILLA_CACHE_MAX_AGE_SECONDS,
        timeout=3,
        retries=0,
        stale_on_error=True,
    )
    return latest_value_from_text(
        text,
        r"<b>stable</b>\s*-\s*<font[^>]*>([\d.]+-\d+)</font>",
        numeric_key,
    )


def clonezilla_pending_detail(name: str, upstream: Optional[str]) -> Optional[str]:
    """For the Clonezilla check: note when the official release leads the torrent.

    `upstream` here is the latest version that actually has a torrent (FossTorrents).
    If clonezilla.org's official stable is newer, the new release exists upstream but
    isn't downloadable as a torrent yet — surface that without firing a false UPDATE.
    """
    if name != "Clonezilla Live amd64" or not upstream:
        return None
    try:
        official = clonezilla_official_version()
    except (RuntimeError, UpstreamUnavailable):
        return None
    if official and numeric_key(official) > numeric_key(upstream):
        return f"official {official} released; torrent provider still at {upstream} (pending)"
    return None


def distro_eol_detail_if_unsupported(
    name: str,
    local: Optional[str] = None,
    upstream: Optional[str] = None,
    now: Optional[datetime] = None,
) -> Optional[str]:
    check_now = now or datetime.now(timezone.utc)

    debian_detail = debian_eol_detail(name, local, upstream, check_now)
    if debian_detail:
        return debian_detail

    fedora_detail = fedora_eol_detail(name, local, upstream, check_now)
    if fedora_detail:
        return fedora_detail

    distro = ""
    major: Optional[int] = None
    eol_by_major: Optional[dict[int, datetime]] = None

    rocky_major = rocky_major_from_check_name(name)
    if rocky_major is not None:
        distro = "Rocky Linux"
        major = rocky_major
        eol_by_major = rocky_eol_by_major()
    elif "almalinux" in name.lower():
        distro = "AlmaLinux"
        major = version_major(local) or version_major(upstream)
        eol_by_major = RHEL_LIKE_EOL_UTC_BY_MAJOR

    if major is None or eol_by_major is None:
        series = ubuntu_series_from_check_name(name)
        if series:
            eol = ubuntu_standard_support_end_date(series)
            if eol and check_now > eol:
                return (
                    f"Ubuntu {series} standard support ended on {eol.strftime('%Y-%m-%d')}; "
                    "upstream removal is expected"
                )
        generic_eol = distro_support_end_date(name, local=local, upstream=upstream)
        if generic_eol and check_now > generic_eol:
            if "rescuezilla" in name.lower():
                label = "Rescuezilla"
            elif "pop!_os" in name.lower() or "pop-os" in name.lower() or "pop os" in name.lower():
                label = "Pop!_OS"
            else:
                label = name
            return f"{label} support window ended on {generic_eol.strftime('%Y-%m-%d')}; upstream removal is expected"
        return None
    eol = eol_by_major.get(major)
    if eol is None:
        return None
    if check_now <= eol:
        return None
    eol_text = eol.strftime("%Y-%m-%d")
    return f"{distro} {major} reached end of support on {eol_text}; upstream removal is expected"


def distro_support_end_date(
    name: str,
    local: Optional[str] = None,
    upstream: Optional[str] = None,
) -> Optional[datetime]:
    name_l = name.lower()
    if "debian" in name_l:
        major = distro_major_from_local_upstream(local, upstream)
        if major is None:
            return None
        release = debian_release_dates().get(major)
        return add_months(release, 60) if release else None

    if "fedora " in name_l:
        major = distro_major_from_local_upstream(local, upstream)
        if major is None:
            return None
        release = fedora_release_dates().get(major)
        return add_months(release, 13) if release else None

    rocky_major = rocky_major_from_check_name(name)
    if rocky_major is not None:
        return rocky_eol_by_major().get(rocky_major)

    if "almalinux" in name_l:
        major = version_major(local) or version_major(upstream)
        return RHEL_LIKE_EOL_UTC_BY_MAJOR.get(major) if major is not None else None

    series = ubuntu_series_from_check_name(name)
    if series:
        return ubuntu_standard_support_end_date(series)

    if "pop!_os" in name_l or "pop-os" in name_l or "pop os" in name_l:
        series = popos_series_from_value(local) or popos_series_from_value(upstream)
        return ubuntu_standard_support_end_date(series) if series else None

    if "rescuezilla" in name_l:
        codename = rescuezilla_codename_from_value(local) or rescuezilla_codename_from_value(upstream)
        if not codename:
            try:
                codename = (
                    ubuntu_latest_supported_interim_codename()
                    if "interim" in name_l
                    else ubuntu_latest_supported_lts_codename()
                )
            except Exception:
                codename = None
        series = ubuntu_series_for_codename(codename or "")
        return ubuntu_standard_support_end_date(series) if series else None

    return lifecycle_feed_support_end_date(name, local, upstream)


def format_expires(name: str, local: Optional[str], upstream: Optional[str]) -> Optional[str]:
    dt = distro_support_end_date(name, local=local, upstream=upstream)
    return dt.strftime("%Y-%m-%d") if dt else None


def stale_max_age_days_for_check(name: str) -> Optional[int]:
    for prefix, days in STALE_MAX_AGE_DAYS_BY_CHECK_PREFIX.items():
        if name.startswith(prefix):
            return days
    return None


def activity_stale_days_for_check(name: str) -> int:
    override = runtime_config().activity_stale_days_override
    if override is not None:
        return override
    for prefix, days in ACTIVITY_STALE_DAYS_BY_CHECK_PREFIX.items():
        if name.startswith(prefix):
            return days
    return ACTIVITY_STALE_DAYS_DEFAULT


def activity_cache_key(name: str) -> str:
    digest = hashlib.sha1(name.encode("utf-8")).hexdigest()
    return f"activity.{digest}"


def upstream_activity_detail(name: str, upstream: Optional[str], now: Optional[datetime] = None) -> Optional[str]:
    if not upstream:
        return None
    stale_days = activity_stale_days_for_check(name)
    if stale_days <= 0:
        return None
    check_now = now or datetime.now(timezone.utc)
    now_ts = int(check_now.timestamp())
    base = activity_cache_key(name)
    value_key = f"{base}.value"
    changed_key = f"{base}.changed_ts"
    seen_key = f"{base}.seen_ts"

    last_value = cache_get(value_key)
    changed_raw = cache_get(changed_key)
    if last_value != upstream:
        cache_set(value_key, upstream)
        cache_set(changed_key, str(now_ts))
        cache_set(seen_key, str(now_ts))
        return None

    cache_set(seen_key, str(now_ts))
    if not changed_raw:
        cache_set(changed_key, str(now_ts))
        return None

    try:
        changed_ts = int(changed_raw)
    except Exception:
        cache_set(changed_key, str(now_ts))
        return None

    age_days = max(0, (now_ts - changed_ts) // 86400)
    if age_days <= stale_days:
        return None
    return (
        f"No upstream change detected for ~{age_days} days (threshold {stale_days}); "
        "may be unmaintained or source layout changed"
    )


def parse_dotted_date(value: str) -> Optional[datetime]:
    try:
        return datetime.strptime(value, "%Y.%m.%d").replace(tzinfo=timezone.utc)
    except Exception:
        return None


def release_date_for_check_value(name: str, value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    if name.startswith("Arch Linux ISO") or name.startswith("EndeavourOS ISO"):
        return parse_dotted_date(value)
    if name.startswith("Manjaro "):
        m = re.search(r"-(\d{6})-linux\d+$", value)
        if not m:
            return None
        try:
            return datetime.strptime(m.group(1), "%y%m%d").replace(tzinfo=timezone.utc)
        except Exception:
            return None
    if name.startswith("Solus "):
        return parse_iso_date(value)
    if name.startswith("Raspberry Pi OS "):
        return parse_iso_date(value)
    if name.startswith("KDE neon "):
        m = re.match(r"^(\d{8})-\d{4}$", value)
        if not m:
            return None
        try:
            return datetime.strptime(m.group(1), "%Y%m%d").replace(tzinfo=timezone.utc)
        except Exception:
            return None
    return None


def release_age_detail(name: str, upstream: Optional[str], now: Optional[datetime] = None) -> Optional[str]:
    release_dt = release_date_for_check_value(name, upstream)
    if release_dt is None:
        return None
    check_now = now or datetime.now(timezone.utc)
    age_days = max(0, int((check_now - release_dt).total_seconds() // 86400))
    return f"released: {release_dt.strftime('%Y-%m-%d')} ({age_days} days old)"


def unchanged_info_detail(name: str, upstream: Optional[str], now: Optional[datetime] = None) -> Optional[str]:
    release_dt = release_date_for_check_value(name, upstream)
    if release_dt is None:
        return None
    check_now = now or datetime.now(timezone.utc)
    age_days = max(0, int((check_now - release_dt).total_seconds() // 86400))
    if age_days < UNCHANGED_INFO_DAYS:
        return None
    return f"INFO: no upstream refresh detected for ~{age_days} days"


def expiring_soon_detail(expires: Optional[str], now: Optional[datetime] = None) -> Optional[str]:
    if not expires or expires == "-":
        return None
    dt = parse_iso_date(expires)
    if dt is None:
        return None
    check_now = now or datetime.now(timezone.utc)
    days_left = int((dt - check_now).total_seconds() // 86400)
    if days_left < 0 or days_left >= EXPIRING_SOON_DAYS:
        return None
    return f"Support expires in {days_left} days"


def stale_detail_if_unmaintained(
    name: str,
    local: Optional[str],
    upstream: Optional[str],
    status: str,
    now: Optional[datetime] = None,
) -> Optional[str]:
    if status not in {"OK", "UNKNOWN"}:
        return None
    if not upstream:
        return None
    max_age_days = stale_max_age_days_for_check(name)
    if max_age_days is None:
        return None
    release_dt = release_date_for_check_value(name, upstream)
    if release_dt is None:
        return None
    check_now = now or datetime.now(timezone.utc)
    age_days = int((check_now - release_dt).total_seconds() // 86400)
    if age_days <= max_age_days:
        return None
    return (
        f"No upstream refresh detected for ~{age_days} days "
        f"(threshold {max_age_days}); project may be unmaintained"
    )


def ubuntu_series_from_local(filenames: list[str]) -> list[str]:
    series: set[str] = set()
    pat = re.compile(r"^ubuntu-(\d{2}\.\d{2})(?:\.\d+)?-(?:desktop|live-server)-amd64\.iso\.torrent$", re.I)
    for fn in filenames:
        m = pat.match(fn)
        if m:
            series.add(m.group(1))
    return sorted(series, key=date_key)


def ubuntu_flavor_latest_lts_series_from_local(filenames: list[str]) -> Optional[str]:
    pat = re.compile(
        r"^(?:kubuntu|xubuntu|lubuntu|ubuntustudio|ubuntu-budgie)-(\d{2}\.\d{2})(?:\.\d+)?-desktop-amd64\.iso\.torrent$",
        re.I,
    )
    lts: set[str] = set()
    for fn in filenames:
        m = pat.match(fn)
        if not m:
            continue
        s = m.group(1)
        major, minor = s.split(".")
        if int(minor) == 4 and int(major) % 2 == 0:
            lts.add(s)
    return max(lts, key=date_key) if lts else None


def parse_ubuntu_meta_release(text: str) -> list[dict[str, str]]:
    releases: list[dict[str, str]] = []
    block: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            if block:
                releases.append(block)
                block = {}
            continue
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        block[key.strip()] = value.strip()
    if block:
        releases.append(block)
    return releases


def parse_ubuntu_version_prefix(version_text: str) -> Optional[str]:
    m = re.search(r"(\d+\.\d+(?:\.\d+)?)", version_text)
    return m.group(1) if m else None


def parse_http_datetime(value: str) -> Optional[datetime]:
    try:
        dt = parsedate_to_datetime(value)
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None


@counted_lru_cache(maxsize=1)
def ubuntu_release_dates_from_meta() -> dict[str, datetime]:
    out: dict[str, datetime] = {}
    try:
        texts = list(ubuntu_meta_release_texts())
    except Exception:
        return out
    for rel in [r for t in texts for r in parse_ubuntu_meta_release(t)]:
        version = parse_ubuntu_version_prefix(rel.get("Version", ""))
        if version is None:
            continue
        major, minor = [int(p) for p in version.split(".")[:2]]
        series = f"{major}.{minor:02d}"
        date_raw = rel.get("Date", "").strip()
        release_dt = parse_http_datetime(date_raw)
        if release_dt is None:
            continue
        release_dt = release_dt.astimezone(timezone.utc)
        # Keep earliest date if duplicates exist across feeds.
        if series not in out or release_dt < out[series]:
            out[series] = release_dt
    return out


def add_months(dt: datetime, months: int) -> datetime:
    year = dt.year + (dt.month - 1 + months) // 12
    month = (dt.month - 1 + months) % 12 + 1
    last_day = calendar.monthrange(year, month)[1]
    day = min(dt.day, last_day)
    return dt.replace(year=year, month=month, day=day)


def ubuntu_release_date_for_series(series: str) -> Optional[datetime]:
    exact = ubuntu_release_dates_from_meta().get(series)
    if exact is not None:
        return exact
    m = re.fullmatch(r"(\d+)\.(\d{2})", series)
    if not m:
        return None
    major = int(m.group(1))
    month = int(m.group(2))
    if month < 1 or month > 12:
        return None
    year = major + 2000 if major < 100 else major
    return datetime(year, month, 1, tzinfo=timezone.utc)


def ubuntu_standard_support_end_date(series: str) -> Optional[datetime]:
    release_date = ubuntu_release_date_for_series(series)
    if release_date is None:
        return None
    major, minor = [int(p) for p in series.split(".")]
    is_lts_series = (minor == 4 and major % 2 == 0)
    support_months = 60 if is_lts_series else 9
    return add_months(release_date, support_months)


def ubuntu_is_standard_supported(series: str, now: datetime) -> bool:
    eol = ubuntu_standard_support_end_date(series)
    release_date = ubuntu_release_date_for_series(series)
    if eol is None or release_date is None:
        return False
    if release_date > now:
        return False
    return now < eol


def ubuntu_supported_blocks_only(text: str) -> str:
    """Keep only Supported: 1 entries of a meta-release feed (drops the
    development series listed in meta-release-development before it ships)."""
    blocks = [b for b in parse_ubuntu_meta_release(text)
              if b.get("Supported", "").strip() == "1"]
    return "\n\n".join("\n".join(f"{k}: {v}" for k, v in b.items()) for b in blocks)


def ubuntu_meta_release_texts() -> tuple[str, str, str]:
    """meta-release, meta-release-lts, and the released (Supported: 1) entries of
    meta-release-development. The first two are required; the development feed is
    only a backstop, so if it can't be fetched (and isn't cached) it is skipped
    with a warning instead of aborting the run."""
    urls = (UBUNTU_META_RELEASE_URL, UBUNTU_META_RELEASE_LTS_URL, UBUNTU_META_RELEASE_DEVEL_URL)
    keys = (
        "ubuntu.meta_release.text",
        "ubuntu.meta_release_lts.text",
        "ubuntu.meta_release_devel.text",
    )
    ts_keys = (
        "ubuntu.meta_release.text.ts",
        "ubuntu.meta_release_lts.text.ts",
        "ubuntu.meta_release_devel.text.ts",
    )
    out: list[str] = []
    now_ts = int(time.time())

    for url, key, ts_key in zip(urls, keys, ts_keys):
        cached_text = cache_get(key)
        cached_ts_raw = cache_get(ts_key)
        if cached_text and cached_ts_raw:
            try:
                cached_ts = int(cached_ts_raw)
                age = now_ts - cached_ts
                if 0 <= age <= UBUNTU_META_CACHE_MAX_AGE_SECONDS:
                    out.append(cached_text)
                    continue
            except Exception:
                pass

        try:
            fresh_text = _fetch_ubuntu_meta_release(url)
        except (RuntimeError, UpstreamUnavailable):
            # The feed changes only when a release ships, so an expired copy is
            # far better than aborting the whole run on a transient outage.
            if not cached_text and url == UBUNTU_META_RELEASE_DEVEL_URL:
                print(
                    f"WARNING: could not fetch {url}; skipping it",
                    file=sys.stderr, flush=True,
                )
                out.append("")
                continue
            if not cached_text:
                raise
            print(
                f"WARNING: could not refresh {url}; using cached copy",
                file=sys.stderr, flush=True,
            )
            out.append(cached_text)
            continue
        cache_set(key, fresh_text)
        cache_set(ts_key, str(now_ts))
        out.append(fresh_text)

    # Filter after caching so the cache holds the raw feed.
    return (out[0], out[1], ubuntu_supported_blocks_only(out[2]))


def _fetch_ubuntu_meta_release(url: str) -> str:
    """Fetch a meta-release feed, retrying transient failures.

    The prewarm fetches this URL with retries=0 and a failure is remembered in
    HTTP_TEXT_FAILED for HTTP_TEXT_FAILED_TTL_SECONDS under the same cache key
    fetch_text() uses here, so without clearing it a single DNS blip during
    prewarm made this call re-raise the remembered error without ever retrying.
    """
    for attempt in range(UBUNTU_META_FETCH_ATTEMPTS):
        with HTTP_TEXT_CACHE_LOCK:
            for k in [k for k in HTTP_TEXT_FAILED if k[0] == url]:
                HTTP_TEXT_FAILED.pop(k, None)
        try:
            return fetch_text(url)
        except (RuntimeError, UpstreamUnavailable):
            if attempt == UBUNTU_META_FETCH_ATTEMPTS - 1:
                raise
            time.sleep(HTTP_TIMEOUT_BACKOFF_SECONDS * (attempt + 1))
    raise RuntimeError(f"Failed to fetch {url}: unknown error")


def ubuntu_supported_series() -> list[str]:
    texts = ubuntu_meta_release_texts()
    supported_versions: set[str] = set()
    for rel in [r for t in texts for r in parse_ubuntu_meta_release(t)]:
        version = parse_ubuntu_version_prefix(rel.get("Version", ""))
        if version is None:
            continue
        supported_versions.add(version)

    now = datetime.now(timezone.utc)
    candidate_series = {
        f"{int(v.split('.')[0])}.{int(v.split('.')[1]):02d}"
        for v in supported_versions
    }
    supported_series = {s for s in candidate_series if ubuntu_is_standard_supported(s, now)}

    lts_series = {
        s for s in supported_series
        if int(s.split(".")[1]) == 4 and int(s.split(".")[0]) % 2 == 0
    }
    interim_series = [s for s in supported_series if s not in lts_series]

    targets = set(lts_series)
    if interim_series:
        targets.add(max(interim_series, key=date_key))

    return sorted(targets, key=date_key)


@counted_lru_cache(maxsize=2)
def _ubuntu_latest_supported_codename(lts: bool) -> Optional[str]:
    texts = ubuntu_meta_release_texts()
    now = datetime.now(timezone.utc)
    latest_series: Optional[str] = None
    latest_codename: Optional[str] = None

    for rel in [r for t in texts for r in parse_ubuntu_meta_release(t)]:
        if rel.get("Supported", "").strip() != "1":
            continue
        version = parse_ubuntu_version_prefix(rel.get("Version", ""))
        dist_field = rel.get("Dist", "").strip().lower()
        dist_match = re.match(r"([a-z][a-z0-9-]*)", dist_field)
        dist = dist_match.group(1) if dist_match else ""
        if version is None or not dist:
            continue
        major, minor = [int(p) for p in version.split(".")[:2]]
        series = f"{major}.{minor:02d}"
        is_lts_series = (minor == 4 and major % 2 == 0)
        if is_lts_series != lts:
            continue
        if not ubuntu_is_standard_supported(series, now):
            continue
        if latest_series is None or date_key(series) > date_key(latest_series):
            latest_series = series
            latest_codename = dist

    return latest_codename


def ubuntu_latest_supported_lts_codename() -> Optional[str]:
    return _ubuntu_latest_supported_codename(lts=True)


def ubuntu_latest_supported_interim_codename() -> Optional[str]:
    return _ubuntu_latest_supported_codename(lts=False)


def ubuntu_latest_supported_lts_series() -> Optional[str]:
    lts = [
        s for s in ubuntu_supported_series()
        if int(s.split(".")[1]) == 4 and int(s.split(".")[0]) % 2 == 0
    ]
    return max(lts, key=date_key) if lts else None


def ubuntu_release_page_text(series: str) -> str:
    # Official releases.ubuntu.com tried first — see the kernel.org latency
    # note above LINUXMINT_STABLE_MIRRORS.
    official_url = f"{UBUNTU_RELEASES_BASE}/{series}/"
    mirror_url = f"{UBUNTU_RELEASES_MIRROR_BASE}/{series}/"
    try:
        return fetch_text_cached(official_url, retries=0, timeout=UBUNTU_RELEASES_TIMEOUT)
    except Exception:
        # Same short timeout on the mirror: when both sources stall, an unbounded
        # default-timeout wait here is what kept the 2026-10-22 12:28 wave 2 at 9.3s.
        return fetch_text_cached(
            mirror_url, retries=0, stale_on_error=True, timeout=UBUNTU_RELEASES_TIMEOUT
        )


def ubuntu_releases_index_text() -> str:
    """releases.ubuntu.com's top-level listing (one folder per series), with the
    same short timeout and kernel.org mirror fallback as the series pages."""
    try:
        return fetch_text_cached(f"{UBUNTU_RELEASES_BASE}/", retries=0, timeout=UBUNTU_RELEASES_TIMEOUT)
    except Exception:
        return fetch_text_cached(
            f"{UBUNTU_RELEASES_MIRROR_BASE}/", retries=0, stale_on_error=True,
            timeout=UBUNTU_RELEASES_TIMEOUT,
        )


def ubuntu_feed_latest_released_series(now: datetime) -> Optional[str]:
    """Newest series any meta-release feed lists with a release date already past."""
    released = [s for s, dt in ubuntu_release_dates_from_meta().items() if dt <= now]
    return max(released, key=date_key) if released else None


def ubuntu_final_torrent_pattern(series: str) -> str:
    """Final amd64 Desktop/Live Server torrent names for a series. Betas are named
    ubuntu-26.10-beta-desktop-..., so they never match."""
    return rf"ubuntu-{re.escape(series)}(?:\.\d+)*-(?:desktop|live-server)-amd64\.iso\.torrent"


def ubuntu_releases_site_unlisted_series(known_latest: str) -> list[str]:
    """Series newer than known_latest that have final torrents on releases.ubuntu.com,
    newest first. Only folders newer than the feeds' latest are opened, so a normal
    run costs just the index fetch."""
    index = ubuntu_releases_index_text()
    newer = sorted(
        {s for s in re.findall(r'href="(\d{2}\.\d{2})/"', index) if date_key(s) > date_key(known_latest)},
        key=date_key, reverse=True,
    )
    return [s for s in newer if re.search(ubuntu_final_torrent_pattern(s), ubuntu_release_page_text(s))]


def run_ubuntu_feed_check(spec: CheckSpec, source: str) -> CheckResult:
    known = ubuntu_feed_latest_released_series(datetime.now(timezone.utc))
    if known is None:
        return build_unknown_result(spec, source, None, "no released series found in the meta-release feeds")
    unlisted = ubuntu_releases_site_unlisted_series(known)
    if not unlisted:
        return build_result(spec, source, known, known, "OK", "feeds and releases.ubuntu.com agree")
    listed = ", ".join(unlisted)
    return build_result(
        spec, source, known, unlisted[0], "WARN",
        f"releases.ubuntu.com has final {listed} torrents but no meta-release feed lists "
        f"{'it' if len(unlisted) == 1 else 'them'} as released, so the Ubuntu {listed} checks are missing",
    )


def rescuezilla_key(v: str) -> Tuple[int, ...]:
    m = re.match(r"^([A-Za-z0-9._\-]+)-64bit\.([a-z0-9]+)$", v, re.I)
    if not m:
        return numeric_key(v)
    version_part = m.group(1)
    nums = tuple(int(n) for n in re.findall(r"\d+", version_part))
    return nums if nums else numeric_key(v)


def rescuezilla_upstream_latest_lts() -> Optional[str]:
    values = rescuezilla_upstream_values()
    if not values:
        return None

    target_codename = ubuntu_latest_supported_lts_codename()

    # Strict LTS policy: never choose interim-backed images.
    lts_codenames = [
        target_codename,
        "noble",
        "jammy",
    ]
    seen: set[str] = set()
    for codename in lts_codenames:
        if not codename:
            continue
        codename = codename.lower()
        if codename in seen:
            continue
        seen.add(codename)
        lts_values = [v for v in values if v.lower().endswith(f".{codename}")]
        if lts_values:
            return max(lts_values, key=rescuezilla_key)

    return None


def rescuezilla_upstream_latest_interim() -> Optional[str]:
    values = rescuezilla_upstream_values()
    if not values:
        return None

    target_codename = ubuntu_latest_supported_interim_codename()
    if not target_codename:
        return None
    interim_values = [v for v in values if v.lower().endswith(f".{target_codename.lower()}")]
    if interim_values:
        return max(interim_values, key=rescuezilla_key)
    return None


def rescuezilla_upstream_entries() -> dict[str, str]:
    cached_values_raw = cache_get("rescuezilla.values")
    cached_sources_raw = cache_get("rescuezilla.value_sources")
    cached_ts_raw = cache_get("rescuezilla.values.ts")
    if cached_values_raw and cached_sources_raw and cached_ts_raw and not runtime_config().debug_rescuezilla:
        try:
            cached_ts = int(cached_ts_raw)
            age = int(time.time()) - cached_ts
            cached_values = json.loads(cached_values_raw)
            cached_sources = json.loads(cached_sources_raw)
            if (
                age >= 0
                and age <= RESCUEZILLA_CACHE_MAX_AGE_SECONDS
                and isinstance(cached_values, list)
                and all(isinstance(v, str) for v in cached_values)
                and isinstance(cached_sources, dict)
                and all(isinstance(k, str) and isinstance(v, str) for k, v in cached_sources.items())
            ):
                rz_debug(f"using fresh cached values ({age}s old)")
                return {v: str(cached_sources.get(v, "Official")) for v in cached_values}
        except Exception:
            pass

    value_sources: dict[str, str] = {}
    target_codename = ubuntu_latest_supported_lts_codename()

    # Official site first (if direct filenames are present).
    try:
        html = fetch_text(RESCUEZILLA_DOWNLOAD_URL)
        direct_matches = re.findall(
            r"rescuezilla-([A-Za-z0-9._\-]+)-64bit\.([a-z0-9]+)\.iso(?:\.torrent)?",
            html,
            re.I,
        )
        for ver, codename in direct_matches:
            value_sources.setdefault(f"{ver}-64bit.{codename.lower()}", "Official")
        rz_debug(f"official direct matches: {len(direct_matches)}")

        text_matches = re.findall(
            r"Downloading\s+Ubuntu\s+([a-z0-9]+)\s+(\d+(?:\.\d+)+)\s*\(64bit\)",
            html,
            re.I,
        )
        for codename, ver in text_matches:
            value_sources.setdefault(f"{ver}-64bit.{codename.lower()}", "Official")
        rz_debug(f"official text matches: {len(text_matches)}")

        dn_matches = re.findall(
            r"dn=(?:[^&]*?)rescuezilla-([A-Za-z0-9._\-]+)-64bit\.([a-z0-9]+)\.iso",
            unquote(html),
            re.I,
        )
        for ver, codename in dn_matches:
            value_sources.setdefault(f"{ver}-64bit.{codename.lower()}", "Official")
        rz_debug(f"official magnet dn matches: {len(dn_matches)}")
    except (RuntimeError, UpstreamUnavailable) as e:
        rz_debug(f"official fetch failed: {e}")

    # FOSS Torrents often exposes details on thankyou pages.
    try:
        base = FOSSTORRENTS_RESCUEZILLA_URL
        html = fetch_text(base)
        direct_matches = re.findall(
            r"rescuezilla-([A-Za-z0-9._\-]+)-64bit\.([a-z0-9]+)\.iso(?:\.torrent)?",
            html,
            re.I,
        )
        for ver, codename in direct_matches:
            value_sources.setdefault(f"{ver}-64bit.{codename.lower()}", "FOSS Torrents")
        rz_debug(f"foss direct matches: {len(direct_matches)}")

        dn_matches = re.findall(
            r"dn=(?:[^&]*?)rescuezilla-([A-Za-z0-9._\-]+)-64bit\.([a-z0-9]+)\.iso",
            unquote(html),
            re.I,
        )
        for ver, codename in dn_matches:
            value_sources.setdefault(f"{ver}-64bit.{codename.lower()}", "FOSS Torrents")
        rz_debug(f"foss magnet dn matches: {len(dn_matches)}")

        # FOSS page cards may contain plain text like "Ubuntu noble - 2.6.1"
        text_matches = re.findall(
            r"Ubuntu\s+([a-z0-9]+)\s*-\s*(\d+(?:\.\d+)+)",
            html,
            re.I,
        )
        for codename, ver in text_matches:
            value_sources.setdefault(f"{ver}-64bit.{codename.lower()}", "FOSS Torrents")
        rz_debug(f"foss text matches: {len(text_matches)}")

        thankyou_links = re.findall(
            r'href="([^"]*thankyou[^"]*name=rescuezilla[^"]*)"',
            html,
            re.I,
        )
        unique_links = sorted(set(thankyou_links))
        rz_debug(f"foss thankyou links: {len(unique_links)}")

        def link_priority(href: str) -> int:
            h = href.lower()
            if target_codename and target_codename.lower() in h:
                return 0
            if "noble" in h:
                return 1
            if "jammy" in h:
                return 2
            if "focal" in h:
                return 3
            return 9

        ordered_links = sorted(unique_links, key=link_priority)

        # Parallel-fetch all thankyou pages (typically 8). Each is independent
        # network I/O — serializing them was the dominant cost of the Rescuezilla
        # interim resolution (~1.2s on the main thread). Process results in the
        # original priority order to preserve setdefault first-write-wins semantics.
        def _safe_fetch(href: str) -> Optional[str]:
            turl = urljoin(base, href)
            try:
                return fetch_text(turl)
            except (RuntimeError, UpstreamUnavailable):
                rz_debug(f"thankyou fetch failed: {turl}")
                return None
        if ordered_links:
            with ThreadPoolExecutor(max_workers=min(8, len(ordered_links))) as ty_ex:
                ty_futures = [submit_ctx(ty_ex, _safe_fetch, href) for href in ordered_links]
                thankyou_htmls = [fut.result() for fut in ty_futures]
        else:
            thankyou_htmls = []

        for i, (href, thtml) in enumerate(zip(ordered_links, thankyou_htmls), start=1):
            if thtml is None:
                continue
            turl = urljoin(base, href)
            rz_debug(f"thankyou fetch ok ({i}/{len(ordered_links)}): {turl}")

            # Example: "Downloading Ubuntu noble 2.6.1 (64bit)"
            m = re.search(
                r"Downloading\s+Ubuntu\s+([a-z0-9]+)\s+(\d+(?:\.\d+)+)\s*\(64bit\)",
                thtml,
                re.I,
            )
            if m:
                codename = m.group(1).lower()
                ver = m.group(2)
                value_sources.setdefault(f"{ver}-64bit.{codename}", "FOSS Torrents")
            else:
                m2 = re.search(
                    r"rescuezilla-([A-Za-z0-9._\-]+)-64bit\.([a-z0-9]+)\.iso(?:\.torrent)?",
                    thtml,
                    re.I,
                )
                if m2:
                    value_sources.setdefault(f"{m2.group(1)}-64bit.{m2.group(2).lower()}", "FOSS Torrents")

    except (RuntimeError, UpstreamUnavailable) as e:
        rz_debug(f"foss fetch failed: {e}")

    out = sorted(value_sources, key=rescuezilla_key)
    if out:
        cache_set("rescuezilla.values", json.dumps(out))
        cache_set("rescuezilla.value_sources", json.dumps({v: value_sources[v] for v in out}, sort_keys=True))
        cache_set("rescuezilla.values.ts", str(int(time.time())))
        rz_debug(f"resolved values: {out}")
        return {v: value_sources[v] for v in out}

    cached = cache_get("rescuezilla.values")
    cached_sources = cache_get("rescuezilla.value_sources")
    # Re-read ts here rather than reusing the value captured at the top of the
    # function: a concurrent caller may have successfully written a fresh ts
    # while live resolution was in flight above.  values/value_sources haven't
    # changed (the write above failed), so only ts benefits from the re-read.
    cached_ts_raw = cache_get("rescuezilla.values.ts")
    if cached and cached_sources:
        try:
            parsed = json.loads(cached)
            parsed_sources = json.loads(cached_sources)
            if (
                isinstance(parsed, list)
                and all(isinstance(v, str) for v in parsed)
                and isinstance(parsed_sources, dict)
                and all(isinstance(k, str) and isinstance(v, str) for k, v in parsed_sources.items())
            ):
                rz_debug(f"using cached values: {parsed}")
                ordered = sorted(set(parsed), key=rescuezilla_key)
                if cached_ts_raw:
                    try:
                        age_seconds = max(0, int(time.time()) - int(cached_ts_raw))
                        age_hours = age_seconds / 3600.0
                        rz_warn(
                            "using stale cached Rescuezilla upstream data "
                            f"({age_hours:.1f}h old) after live source resolution failed"
                        )
                    except Exception:
                        rz_warn("using stale cached Rescuezilla upstream data after live source resolution failed")
                return {v: str(parsed_sources.get(v, "Official")) for v in ordered}
        except Exception:
            pass
    rz_debug("no values resolved and no cache available")
    return {}


def rescuezilla_upstream_values() -> list[str]:
    return sorted(rescuezilla_upstream_entries(), key=rescuezilla_key)


def rescuezilla_upstream_for_codename(codename: str) -> Optional[str]:
    entries = rescuezilla_upstream_entries()
    targeted = [v for v in entries if v.lower().endswith(f".{codename.lower()}")]
    if targeted:
        upstream = max(targeted, key=rescuezilla_key)
        cache_set(f"rescuezilla.upstream.{codename.lower()}", upstream)
        cache_set(f"rescuezilla.upstream_source.{codename.lower()}", entries.get(upstream, "Official"))
        return upstream
    cached = cache_get(f"rescuezilla.upstream.{codename.lower()}")
    if cached:
        rz_debug(f"using cached codename upstream for {codename}: {cached}")
        return cached
    return None


def rescuezilla_upstream_source_for_codename(codename: str) -> Optional[str]:
    entries = rescuezilla_upstream_entries()
    targeted = [v for v in entries if v.lower().endswith(f".{codename.lower()}")]
    if targeted:
        upstream = max(targeted, key=rescuezilla_key)
        return entries.get(upstream)
    cached = cache_get(f"rescuezilla.upstream_source.{codename.lower()}")
    return cached if isinstance(cached, str) and cached else None


def rescuezilla_local_codename(local: Optional[str]) -> Optional[str]:
    if not local:
        return None
    m = re.search(r"-64bit\.([a-z0-9]+)$", local, re.I)
    return m.group(1).lower() if m else None


def rescuezilla_with_codename(local: Optional[str], codename: str) -> str:
    if local:
        return re.sub(r"-64bit\.[a-z0-9]+$", f"-64bit.{codename}", local, flags=re.I)
    return f"*-64bit.{codename}"


def append_detail(existing: str, extra: Optional[str]) -> str:
    if not extra:
        return existing
    return f"{existing}; {extra}" if existing else extra


def replace_result_source(
    result: CheckResult,
    source: str,
) -> CheckResult:
    return CheckResult(
        result.name,
        source,
        result.local,
        result.upstream,
        result.status,
        result.expires,
        result.detail,
    )


def replace_result_status_detail(
    result: CheckResult,
    *,
    status: Optional[str] = None,
    detail: Optional[str] = None,
) -> CheckResult:
    return CheckResult(
        result.name,
        result.source,
        result.local,
        result.upstream,
        status or result.status,
        result.expires,
        result.detail if detail is None else detail,
    )


def build_result(
    spec: CheckSpec,
    source: str,
    local: Optional[str],
    upstream: Optional[str],
    status: str,
    detail: str,
) -> CheckResult:
    return CheckResult(
        spec.name,
        source,
        local,
        upstream,
        status,
        format_expires(spec.name, local, upstream),
        detail,
    )


def torrent_info_hash(data: bytes) -> Optional[str]:
    """SHA-1 of the bencoded `info` dict (the torrent's identity), or None if
    `data` isn't a well-formed torrent."""
    try:
        if data[:1] != b"d":
            return None
        i = 1
        while data[i:i + 1] != b"e":
            key, i = bdecode(data, i)
            start = i
            _, i = bdecode(data, i)
            if key == b"info":
                return hashlib.sha1(data[start:i]).hexdigest()
    except (ValueError, IndexError, RecursionError):
        return None
    return None


def fetch_torrent_bytes(url: str, timeout: Optional[int] = None) -> Optional[bytes]:
    """GET a .torrent file. None on any failure (non-200, network error)."""
    used_timeout = runtime_config().http_timeout_seconds if timeout is None else timeout
    try:
        resp = http_session().get(url, timeout=used_timeout, headers=request_headers_for_url(url))
    except requests.RequestException:
        return None
    return resp.content if resp.status_code == 200 else None


def identical_relabel_result(
    spec: CheckSpec,
    result: CheckResult,
    filenames: list[str],
    torrent_dir: Path,
    fetch: Optional[Callable[[str], Optional[bytes]]] = None,
) -> CheckResult:
    """Turn a FossTorrents UPDATE into IDENTICAL when the new version's .torrent
    has the same info hash as the local one, i.e. FossTorrents only relabeled
    the version and the image is byte-for-byte the same (seen with Bazzite
    45.20261216 -> 45.20261217 on 2026-12-17). The new filename is the local
    one with the version swapped; anything that doesn't fit that shape, or any
    fetch/parse failure, leaves the UPDATE as it was."""
    local, upstream = result.local, result.upstream
    if (
        result.status != "UPDATE"
        or result.source != "FOSS Torrents"
        or not local
        or not upstream
        or local == upstream
    ):
        return result
    mine = [fn for fn in filenames if local in fn and spec.local_get([fn]) == local]
    if len(mine) != 1:
        return result
    new_name = mine[0].replace(local, upstream, 1)
    try:
        local_hash = torrent_info_hash((torrent_dir / mine[0]).read_bytes())
    except OSError:
        return result
    data = (fetch or fetch_torrent_bytes)(FOSSTORRENTS_DOWNLOAD_URL + quote(new_name))
    new_hash = torrent_info_hash(data) if data else None
    if local_hash is None or new_hash != local_hash:
        return result
    detail = (
        f"Same image: FossTorrents relabeled {local} as {upstream} "
        f"(identical info hash {local_hash[:12]}); nothing to change in qBittorrent. "
        f"To clear this row, swap the local file {mine[0]} for {new_name}"
    )
    return replace(result, status="IDENTICAL", detail=detail)


RELABEL_WORKERS = 9  # one per Bazzite live edition: a full relabel batch in one round


def apply_identical_relabels(
    checks: list[CheckSpec],
    results: list[CheckResult],
    filenames: list[str],
    torrent_dir: Path,
) -> list[CheckResult]:
    """identical_relabel_result() over a run's results, fetching in parallel.
    Only FossTorrents UPDATE rows can fetch; with none, no pool is started.
    Each fetch is bounded by the run's HTTP timeout. Nine serial fetches took
    10-13s on 2026-12-17 (~1.2-1.5s each to fosstorrents.com)."""
    todo = [i for i, r in enumerate(results) if r.status == "UPDATE" and r.source == "FOSS Torrents"]
    if not todo:
        return results
    out = list(results)
    with ThreadPoolExecutor(max_workers=min(RELABEL_WORKERS, len(todo))) as ex:
        futures = {
            i: submit_ctx(ex, identical_relabel_result, checks[i], results[i], filenames, torrent_dir)
            for i in todo
        }
        for i, fut in futures.items():
            out[i] = fut.result()
    return out


def apply_activity_detail(result: CheckResult) -> CheckResult:
    activity_detail = upstream_activity_detail(result.name, result.upstream)
    if not activity_detail:
        return result
    if result.status == "OK":
        return replace_result_status_detail(result, status="UNKNOWN", detail=activity_detail)
    if result.status == "UNKNOWN":
        return replace_result_status_detail(result, detail=append_detail(result.detail, activity_detail))
    return result


def finalize_result(
    result: CheckResult,
    source_urls_used: Optional[list[str]] = None,
) -> CheckResult:
    result = apply_activity_detail(result)
    stale_detail = stale_detail_if_unmaintained(
        result.name,
        result.local,
        result.upstream,
        result.status,
    )
    if stale_detail:
        if result.status == "OK":
            result = replace_result_status_detail(result, status="UNKNOWN", detail=stale_detail)
        elif result.status == "UNKNOWN":
            result = replace_result_status_detail(
                result,
                detail=append_detail(result.detail, stale_detail),
            )
    if result.status == "UNKNOWN":
        eol_detail = distro_eol_detail_if_unsupported(
            result.name,
            local=result.local,
            upstream=result.upstream,
        )
        if eol_detail:
            result = replace_result_status_detail(
                result,
                detail=append_detail(result.detail, eol_detail),
            )
        source_url = "; ".join(source_urls_used or [])
        if source_url:
            result = replace_result_status_detail(
                result,
                detail=append_detail(result.detail, f"source: {source_url}"),
            )
    pending_detail = clonezilla_pending_detail(result.name, result.upstream)
    if pending_detail:
        result = replace_result_status_detail(
            result,
            detail=append_detail(result.detail, pending_detail),
        )
    base_detail = rescuezilla_base_detail(result.name, result.local, result.upstream)
    if base_detail:
        result = replace_result_status_detail(
            result,
            detail=append_detail(result.detail, base_detail),
        )
    return annotate_result(result)


def finalize_standard_result(
    spec: CheckSpec,
    source: str,
    source_urls_used: list[str],
    local: Optional[str],
    upstream: Optional[str],
) -> CheckResult:
    status, detail = compare(local, upstream, spec.key_func)
    result = build_result(spec, source, local, upstream, status, detail)
    return finalize_result(result, source_urls_used=source_urls_used)


def build_unknown_result(
    spec: CheckSpec,
    source: str,
    local: Optional[str],
    detail: str,
) -> CheckResult:
    result = build_result(spec, source, local, None, "UNKNOWN", detail)
    return finalize_result(result)


def run_rescuezilla_check(
    spec: CheckSpec,
    source: str,
    source_urls_used: list[str],
    local: Optional[str],
) -> CheckResult:
    target_codename: Optional[str] = None
    local_codename: Optional[str] = None

    with trace_fetches() as fetched_urls:
        want_interim = "interim" in spec.name.lower()
        kind = "Interim" if want_interim else "LTS"
        target_codename = (
            ubuntu_latest_supported_interim_codename()
            if want_interim
            else ubuntu_latest_supported_lts_codename()
        )
        local_codename = rescuezilla_local_codename(local)
        if target_codename is None:
            result = build_result(
                spec,
                source,
                local,
                None,
                "UNKNOWN",
                f"Could not determine current Ubuntu {kind} codename policy",
            )
        elif local_codename is None:
            upstream = rescuezilla_with_codename(local, target_codename)
            result = build_result(
                spec,
                source,
                local,
                upstream,
                "UPDATE",
                f"Not found locally for current Ubuntu {kind} codename ({target_codename})",
            )
        elif local_codename != target_codename.lower():
            result = build_result(
                spec,
                source,
                local,
                None,
                "UPDATE",
                f"{kind} target codename: {target_codename.lower()} (policy)",
            )
        else:
            upstream = rescuezilla_upstream_for_codename(target_codename)
            if upstream is None:
                result = build_result(
                    spec,
                    source,
                    local,
                    local,
                    "OK",
                    f"{kind} pin active; upstream listing unavailable; local pinned OK",
                )
            else:
                status, detail = compare(local, upstream, rescuezilla_key)
                result = build_result(spec, source, local, upstream, status, detail)

    if fetched_urls:
        source = source_label_for_urls(fetched_urls)
        source_urls_used = fetched_urls
        result = replace_result_source(result, source)
    elif target_codename:
        if result.upstream is not None and local_codename == target_codename.lower():
            source = rescuezilla_upstream_source_for_codename(target_codename) or source
            source_urls_used = source_urls_for_label(source_urls_for_spec(spec), source)
        else:
            source = "Official"
            source_urls_used = source_urls_for_label(source_urls_for_spec(spec), source)
        result = replace_result_source(result, source)

    return finalize_result(result, source_urls_used=source_urls_used)


def run_rescuezilla_codename_check(
    spec: CheckSpec,
    source: str,
    source_urls_used: list[str],
    local: Optional[str],
    codename: str,
) -> CheckResult:
    """Compare a specific-codename Rescuezilla torrent against its upstream version.

    Unlike run_rescuezilla_check this performs no codename policy enforcement;
    the caller is intentionally seeding this particular codename.
    """
    with trace_fetches() as fetched_urls:
        upstream = rescuezilla_upstream_for_codename(codename)
    if upstream is None:
        result = build_result(
            spec, source, local, local, "OK",
            f"Upstream listing unavailable for {codename}; local pinned OK",
        )
    else:
        status, detail = compare(local, upstream, rescuezilla_key)
        result = build_result(spec, source, local, upstream, status, detail)
    if fetched_urls:
        source = source_label_for_urls(fetched_urls)
        result = replace_result_source(result, source)
    else:
        src = rescuezilla_upstream_source_for_codename(codename) or source
        result = replace_result_source(result, src)
    return finalize_result(result)


def run_single_check(
    spec: CheckSpec,
    filenames: list[str],
    strict_foss: bool,
    config: RuntimeConfig,
    collector: Optional[TimingCollector] = None,
) -> CheckResult:
    with configured_runtime(config), configured_timing(collector):
        local: Optional[str] = None
        source = "-"
        try:
            source = source_label_for_spec(spec)
            source_urls_used = source_urls_for_label(source_urls_for_spec(spec), source)
            local = spec.local_get(filenames)

            if spec.name == UBUNTU_FEED_CHECK_NAME:
                return run_ubuntu_feed_check(spec, source)

            if "rescuezilla" in spec.name.lower():
                cn_match = re.search(r"\(([a-z][a-z0-9]+)\)$", spec.name)
                if cn_match:
                    return run_rescuezilla_codename_check(
                        spec, source, source_urls_used, local, cn_match.group(1)
                    )
                return run_rescuezilla_check(spec, source, source_urls_used, local)

            with trace_fetches() as fetched_urls, trace_stale_cache_uses() as stale_uses:
                upstream = spec.upstream_get()
            if fetched_urls:
                source = source_label_for_urls(fetched_urls)
                source_urls_used = fetched_urls
            if (not strict_foss) and upstream is None and spec.name.startswith("Pop!_OS "):
                local_release = popos_release_from_build(local)
                with trace_fetches() as fallback_urls:
                    try:
                        official_release = popos_latest_release_major()
                    except (RuntimeError, UpstreamUnavailable):
                        official_release = None
                if fallback_urls:
                    source = source_label_for_urls(fallback_urls)
                    source_urls_used = fallback_urls
                if (
                    local_release is not None
                    and official_release is not None
                    and numeric_key(local_release) == numeric_key(official_release)
                ):
                    return annotate_result(
                        build_result(
                            spec,
                            source,
                            local,
                            local,
                            "OK",
                            f"matched by major release ({official_release}); upstream revision listing unavailable",
                        )
                    )
            return apply_stale_cache_warning(
                finalize_standard_result(spec, source, source_urls_used, local, upstream),
                stale_uses,
            )
        except UpstreamUnavailable as e:
            return build_unknown_result(spec, source, local, str(e))
        except Exception as e:
            return annotate_result(build_result(spec, source, local, None, "ERROR", str(e)))


def run_single_check_timed(
    spec: CheckSpec,
    filenames: list[str],
    strict_foss: bool,
    config: RuntimeConfig,
    collector: Optional[TimingCollector] = None,
) -> tuple[CheckResult, float]:
    started = time.perf_counter()
    result = run_single_check(spec, filenames, strict_foss, config, collector=collector)
    return result, (time.perf_counter() - started)


def compare(
    local: Optional[str],
    upstream: Optional[str],
    key_func: Callable[[str], Tuple[int, ...]] = numeric_key,
) -> Tuple[str, str]:
    if upstream is None:
        return ("UNKNOWN", "Could not determine upstream version")
    if local is None:
        return ("UPDATE", "Not found locally (consider adding)")

    local_v = key_func(local)
    upstream_v = key_func(upstream)
    if local_v == upstream_v:
        # No detail text for a plain match — the "OK" status column already says it,
        # and an empty detail keeps the row short (the redundant "Up to date" was
        # making lines wrap). Any real notes (EOL, Ubuntu base, activity) still append.
        return ("OK", "")
    if local_v < upstream_v:
        return ("UPDATE", f"Update available: {local} -> {upstream}")
    return ("UNKNOWN", f"Local appears newer than upstream: {local} vs {upstream}")


@counted_lru_cache(maxsize=1)
def linuxmint_upstream_editions() -> dict[str, str]:
    def resolve() -> dict[str, str]:
        for i, mirror in enumerate(LINUXMINT_STABLE_MIRRORS):
            timeout = LINUXMINT_PRIMARY_TIMEOUT_SECONDS if i == 0 else None
            try:
                stable_index = fetch_text_cached(mirror, retries=0, timeout=timeout)
            except (RuntimeError, UpstreamUnavailable):
                continue
            # Mint 27 (2026-12-18) is a bare "27/", like 22.0 was "22/".
            series = re.findall(r'href="(\d+(?:\.\d+)?)/"', stable_index)
            if not series:
                continue
            latest_series = max(series, key=date_key)
            try:
                series_index = fetch_text_cached(f"{mirror}{latest_series}/", retries=0, timeout=timeout)
            except (RuntimeError, UpstreamUnavailable):
                continue
            editions: dict[str, str] = {}
            for edition in ("cinnamon", "mate", "xfce"):
                if re.search(rf"linuxmint-{re.escape(latest_series)}-{edition}-64bit\.iso", series_index, re.I):
                    editions[edition] = latest_series
            return editions
        return {}

    return singleflight("linuxmint_upstream_editions", resolve)


def linuxmint_upstream_for_edition(edition: str) -> Optional[str]:
    return linuxmint_upstream_editions().get(edition.lower())


@counted_lru_cache(maxsize=1)
def lmde_upstream_latest() -> Optional[str]:
    def resolve() -> Optional[str]:
        for i, mirror in enumerate(LMDE_MIRRORS):
            timeout = LINUXMINT_PRIMARY_TIMEOUT_SECONDS if i == 0 else None
            try:
                index = fetch_text_cached(mirror, retries=0, timeout=timeout)
            except (RuntimeError, UpstreamUnavailable):
                continue
            versions = re.findall(r'href="lmde-(\d+)-cinnamon-64bit\.iso"', index)
            if not versions:
                continue
            return max(versions, key=int)
        return None

    return singleflight("lmde_upstream_latest", resolve)


def libreoffice_win_x64_upstream() -> Optional[str]:
    for base_url, stale in (
        (LIBREOFFICE_STABLE_MIRROR_BASE, False),
        (LIBREOFFICE_STABLE_BASE, True),
    ):
        try:
            stable_index = fetch_text_cached(base_url, retries=0, stale_on_error=stale)
        except Exception:
            continue
        versions = re.findall(r'href="(\d+\.\d+\.\d+(?:\.\d+)?)/"', stable_index, re.I)
        if not versions:
            continue
        for version in sorted(set(versions), key=numeric_key, reverse=True):
            win_dir = f"{base_url}{version}/win/x86_64/"
            try:
                win_index = fetch_text_cached(win_dir, retries=0)
            except (RuntimeError, UpstreamUnavailable):
                continue
            if re.search(
                rf"LibreOffice_{re.escape(version)}_Win_x86-64\.msi(?:\.torrent)?",
                win_index,
                re.I,
            ):
                return version
    return None


def haiku_beta_key(s: str) -> Tuple[int, ...]:
    m = re.match(r"r1beta(\d+)", s)
    return (int(m.group(1)),) if m else (0,)


def haiku_latest_beta_upstream() -> Optional[str]:
    # HAIKU_CDN_BASE (the official download host) doesn't support directory
    # listing, so discover the latest beta via a mirror's Apache index
    # (HAIKU_MIRRORS, fastest first), then confirm the x86_64 torrent actually
    # exists for it. A mirror that errors, lists no betas, or doesn't have the
    # torrent yet (it may lag the CDN) falls through to the next one.
    for i, base in enumerate(HAIKU_MIRRORS):
        timeout = HAIKU_PRIMARY_TIMEOUT_SECONDS if i == 0 else None
        try:
            root_text = fetch_text_cached(base, retries=0, timeout=timeout)
        except (RuntimeError, UpstreamUnavailable):
            continue
        betas = [int(m.group(1)) for m in re.finditer(r'href="r1beta(\d+)/"', root_text)]
        if not betas:
            continue
        rel = f"r1beta{max(betas)}"
        try:
            dir_text = fetch_text_cached(f"{base}{rel}/", retries=0, timeout=timeout)
        except (RuntimeError, UpstreamUnavailable):
            continue
        if re.search(rf'href="haiku-{re.escape(rel)}-x86_64\.torrent"', dir_text):
            return rel
    return None


def raspberry_pi_os_latest_date(latest_url: str) -> Optional[str]:
    # The `*_latest` endpoint redirects to the actual image file; the file date
    # is embedded in the Location URL, e.g. .../2026-04-21-raspios-trixie-arm64.img.xz
    location = fetch_redirect_location(latest_url)
    if not location:
        return None
    m = re.search(r'(\d{4}-\d{2}-\d{2})-raspios-', location)
    return m.group(1) if m else None


@counted_lru_cache(maxsize=1)
def mageia_upstream() -> Optional[str]:
    return singleflight("mageia_upstream", _mageia_upstream_resolve)


def _mageia_upstream_resolve() -> Optional[str]:
    for i, mirror in enumerate(MAGEIA_ISO_MIRRORS):
        timeout = MAGEIA_PRIMARY_TIMEOUT_SECONDS if i == 0 else None
        try:
            root_index = fetch_text_cached(mirror, retries=0, timeout=timeout)
        except (RuntimeError, UpstreamUnavailable):
            continue
        majors = re.findall(r'href="(\d+)/"', root_index)
        if not majors:
            continue
        unique = sorted({int(m) for m in majors}, reverse=True)

        def fetch_major(major: int) -> tuple[int, Optional[str]]:
            try:
                return major, latest_upstream_match(
                    f"{mirror}{major}/torrents/",
                    r"Mageia-(\d+)-x86_64\.torrent",
                    lambda s: (int(s),),
                    use_disk_cache=True,
                    timeout=timeout,
                    retries=0 if timeout is not None else None,
                )
            except (RuntimeError, UpstreamUnavailable):
                return major, None

        # Probe newest majors in small batches. This preserves release-window
        # fallback when a new major dir exists before its torrent, without
        # fanning out into every retained old major on the mirror.
        for i in range(0, len(unique), MAGEIA_MAJOR_PROBE_BATCH_SIZE):
            batch = unique[i:i + MAGEIA_MAJOR_PROBE_BATCH_SIZE]
            with ThreadPoolExecutor(max_workers=len(batch)) as ex:
                results = dict(
                    fut.result()
                    for fut in [submit_ctx(ex, fetch_major, major) for major in batch]
                )
            for major in batch:
                value = results.get(major)
                if value is not None:
                    return value
    return None


def popos_variant_values_from_text(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for variant, aliases in {
        "intel": ("intel", "generic"),
        "nvidia": ("nvidia",),
    }.items():
        values: list[str] = []
        for alias in aliases:
            values.extend(re.findall(rf"pop-os_(\d+\.\d+_amd64_{alias}_\d+)\.iso", text, re.I))
        if values:
            out[variant] = max(values, key=popos_key)
    return out


def popos_variant_values_from_titles(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    intel_matches = re.findall(
        r"\bIntel\b[^0-9]{0,20}(\d+\.\d+)[^0-9]{0,20}(?:rev(?:ision)?\s*|\()(\d+)",
        text,
        re.I,
    )
    if intel_matches:
        out["intel"] = max((f"{ver}_amd64_generic_{rev}" for ver, rev in intel_matches), key=popos_key)
    nvidia_matches = re.findall(
        r"\b(?:Intel\s+with\s+Nvidia|Nvidia)\b[^0-9]{0,20}(\d+\.\d+)[^0-9]{0,20}(?:rev(?:ision)?\s*|\()(\d+)",
        text,
        re.I,
    )
    if nvidia_matches:
        out["nvidia"] = max((f"{ver}_amd64_nvidia_{rev}" for ver, rev in nvidia_matches), key=popos_key)
    return out


@counted_lru_cache(maxsize=1)
def popos_upstream_variants() -> dict[str, str]:
    def resolve() -> dict[str, str]:
        resolved: dict[str, str] = {}

        try:
            html = fetch_text_cached(FOSSTORRENTS_POPOS_URL)
            for variant, value in popos_variant_values_from_text(html).items():
                if variant not in resolved:
                    resolved[variant] = value
                    foss_debug(f"popos[{variant}] resolved from FOSS page filename token")
            text = normalized_page_text(html)
            for variant, value in popos_variant_values_from_titles(text).items():
                if variant not in resolved:
                    resolved[variant] = value
                    foss_debug(f"popos[{variant}] resolved from FOSS page text card")
        except (RuntimeError, UpstreamUnavailable):
            pass

        for variant in ("intel", "nvidia"):
            if variant not in resolved:
                foss_debug(f"popos[{variant}] unresolved from official/FOSS sources")
        return resolved

    return singleflight("popos_upstream_variants", resolve)


def popos_upstream_variant(variant: str) -> Optional[str]:
    return popos_upstream_variants().get(variant.lower())


def popos_latest_release_major() -> Optional[str]:
    # Official download page usually exposes only major release (e.g. 24.04 LTS),
    # not per-variant revision numbers.
    html = fetch_text("https://system76.com/pop/download/")
    versions = re.findall(r"Pop!_OS\s+(\d+\.\d+)\s+LTS", normalized_page_text(html), re.I)
    if not versions:
        foss_debug("popos major release not found on system76 download page")
        return None
    foss_debug("popos major release resolved from system76 download page")
    return max(set(versions), key=numeric_key)


def freebsd_upstream_release() -> Optional[str]:
    # The ISO tree can expose staged bits before the public release. Treat the
    # official release-information page as the release gate.
    try:
        releases = fetch_text_cached(FREEBSD_RELEASES_URL)
        versions = re.findall(
            r"Production Release:\s*<a[^>]+/releases/(\d+\.\d+(?:\.\d+)?)R/announce/",
            releases,
            re.I,
        )
        for version in sorted(set(versions), key=numeric_key, reverse=True):
            try:
                page = fetch_text_cached(f"{FREEBSD_AMD64_ISO_ROOT_URL}{version}/")
            except (RuntimeError, UpstreamUnavailable):
                continue
            matches = re.findall(
                r"FreeBSD-(\d+\.\d+)-RELEASE-amd64-(?:dvd1|disc1)\.iso(?:\.xz)?",
                page,
                re.I,
            )
            if matches:
                foss_debug(f"freebsd resolved from official release page: {FREEBSD_RELEASES_URL}")
                return max(matches, key=numeric_key)
    except (RuntimeError, UpstreamUnavailable):
        foss_debug("freebsd official release page unavailable")

    foss_debug("freebsd unresolved from official release page")
    return None


def netbsd_upstream_release() -> Optional[str]:
    # Try mirrors in order; cdn.netbsd.org has been known to be unreachable.
    # NetBSD only creates release directories for actual stable releases, so the
    # highest-versioned directory in the root listing is always the current release.
    for mirror in NETBSD_ISO_MIRRORS:
        is_cdn = mirror == NETBSD_ISO_ROOT_URL
        try:
            index = fetch_text_cached(
                mirror,
                timeout=NETBSD_CDN_PROBE_TIMEOUT if is_cdn else None,
                retries=0,
            )
            versions = re.findall(r'href="(?:\./)?(\d+\.\d+(?:\.\d+)?)/"', index, re.I)
            if versions:
                return max(versions, key=numeric_key)
        except (RuntimeError, UpstreamUnavailable):
            continue
    return None


def qubes_upstream_release() -> Optional[str]:
    for url in QUBES_ISO_URLS:
        try:
            text = fetch_text_cached(url)
            versions = re.findall(r"Qubes-(R\d+\.\d+(?:\.\d+)?)-x86_64\.torrent", text, re.I)
            stable = [v for v in versions if re.match(r"^R\d+\.\d+(?:\.\d+)?$", v, re.I)]
            if stable:
                return max(stable, key=numeric_key)
        except (RuntimeError, UpstreamUnavailable):
            continue
    return None


def parrot_security_torrent_url(version: str) -> str:
    return f"{PARROT_ISO_ROOT_URL}{version}/Parrot-security-{version}_amd64.iso.torrent"


def parrot_security_upstream_from_download_page() -> Optional[str]:
    text = fetch_text_cached(PARROT_DOWNLOAD_URL)
    candidates: list[str] = []
    for pattern in (
        r"Latest:\s*v?(\d+(?:[.\-]\d+)*)",
        r"/parrot/iso/(\d+(?:[.\-]\d+)*)/signed-hashes\.txt",
        r"Parrot-security-(\d+(?:[.\-]\d+)*)_amd64\.iso(?:\.torrent)?",
    ):
        candidates.extend(re.findall(pattern, text, re.I))
    if not candidates:
        return None

    version = max(candidates, key=numeric_key)
    # The marketing page can update before mirrors settle; only accept the
    # page's release value once the matching torrent file appears in the dir.
    ver_dir = fetch_text_cached(f"{PARROT_ISO_ROOT_URL}{version}/", retries=0)
    torrent_name = f"Parrot-security-{version}_amd64.iso.torrent"
    if torrent_name not in ver_dir:
        raise UpstreamUnavailable(f"Torrent not yet published for Parrot {version}")
    return version


def parrot_security_amd64_upstream() -> Optional[str]:
    first_error: Optional[Exception] = None
    try:
        result = latest_upstream_match(
            PARROT_ISO_ROOT_URL,
            r'href="(\d+(?:[.\-]\d+)*)/"',
            numeric_key,
            use_disk_cache=True,
            retries=0,
            stale_on_error=True,
        )
        if result is not None:
            try:
                # Verify the torrent file is in the version directory, not just
                # that the directory exists. fetch_redirect_location_cached only
                # checks the first hop and succeeds on a 302 even if the final
                # destination 404s, so we scrape the version dir instead.
                ver_dir = fetch_text_cached(f"{PARROT_ISO_ROOT_URL}{result}/", retries=0)
                torrent_name = f"Parrot-security-{result}_amd64.iso.torrent"
                if torrent_name in ver_dir:
                    return result
                # torrent not yet in version dir — fall through to download page
            except (RuntimeError, UpstreamUnavailable):
                return result  # version dir unreachable; trust the listing
    except (RuntimeError, UpstreamUnavailable) as e:
        first_error = e

    try:
        result = parrot_security_upstream_from_download_page()
        if result is not None:
            return result
    except (RuntimeError, UpstreamUnavailable) as e:
        if first_error is None:
            first_error = e

    if first_error is not None:
        raise UpstreamUnavailable(f"Upstream unavailable: {PARROT_ISO_ROOT_URL} ({first_error})") from first_error
    return None


def almalinux_upstream_x86_64() -> Optional[str]:
    # Primary source: official repo directory listing by major release.
    for major in ("10", "9", "8"):
        torrents_url = f"{ALMALINUX_REPO_BASE_URL}{major}/isos/x86_64/"
        try:
            found = latest_upstream_match(
                torrents_url,
                r"AlmaLinux-(\d+\.\d+(?:\.\d+)?)-x86_64[^\"'<>]*\.torrent",
                numeric_key,
                use_disk_cache=True,
            )
            if found is not None:
                return found
        except (RuntimeError, UpstreamUnavailable):
            continue

    # Fallback metadata source when repo directory listing is unavailable.
    html = fetch_text_cached(ALMALINUX_ISOS_URL)
    versions = re.findall(r"/isos/x86_64/(\d+\.\d+(?:\.\d+)?)\.html", html, re.I)
    if not versions:
        row = re.search(
            r"x86_64(?!_v2)(.*?)(?:x86_64_v2|aarch64|ppc64le|s390x|</table>)",
            html,
            re.I | re.S,
        )
        if row:
            versions = re.findall(r"(\d+\.\d+(?:\.\d+)?)", row.group(1))
    return max(set(versions), key=numeric_key) if versions else None


@counted_lru_cache(maxsize=1)
def mx_upstream_variants() -> dict[str, str]:
    def resolve() -> dict[str, str]:
        patterns = {
            "fluxbox": r"MX-(\d+\.\d+)_fluxbox_x64\.iso",
            "kde": r"MX-(\d+\.\d+)_KDE_x64\.iso",
            "xfce_ahs": r"MX-(\d+\.\d+)_Xfce_ahs_x64\.iso",
            "xfce": r"MX-(\d+\.\d+)_Xfce_x64\.iso",
        }

        def try_url(url: str) -> dict[str, str]:
            text = fetch_text_cached(url)
            variants: dict[str, str] = {}
            for variant, pattern in patterns.items():
                found = latest_value_from_text(text, pattern, numeric_key, re.I)
                if found is not None:
                    variants[variant] = found
            return variants

        # mxrepo subnet (l2/l3/l4) has been TCP-unreachable since at least 2026-05-26;
        # mxlinux.org/torrent-files/ Cloudflare-blocks non-browser UAs. SF-RSS is the only
        # programmatic version-detection source actually responding. Try it first; keep
        # mxrepo and mxlinux.org in the chain so they pick up automatically when reachable.
        for url in (MX_SOURCEFORGE_RSS_URL, MX_TORRENT_FILES_URL, MXREPO_TORRENTS_URL, MX_SOURCEFORGE_URL):
            try:
                variants = try_url(url)
                if variants:
                    return variants
            except (RuntimeError, UpstreamUnavailable):
                continue

        fallback = mx_upstream_release_from_blog()
        if fallback is None:
            return {}
        return {k: fallback for k in patterns}

    return singleflight("mx_upstream_variants", resolve)


def mx_upstream_variant(variant: str) -> Optional[str]:
    return mx_upstream_variants().get(variant.lower())


def antix_upstream_full_x64() -> Optional[str]:
    # mxrepo l2 recovered 2026-05-29 (l3/l4 still down) and is ~3x faster than
    # antixlinux.com, so try it first; antixlinux.com and SF remain as fallbacks
    # that pick up automatically if l2 flaps again.  l2 can *stall* (not just fail)
    # under concurrent suite load, so cap its probe with a short timeout + retries=0
    # (MXREPO_PROBE_TIMEOUT) to fail fast to antixlinux.com instead of hanging ~12s.
    for url, pattern, timeout, retries in (
        (MXREPO_TORRENTS_URL, r"antiX-(\d+(?:\.\d+)?)_x64-full(?:\.iso)?(?:\.torrent)?\b", MXREPO_PROBE_TIMEOUT, 0),
        (ANTIX_TORRENT_FILES_URL, r"antiX-(\d+(?:\.\d+)?)_x64-full(?:\.iso)?(?:\.torrent)?\b", None, None),
        (ANTIX_SOURCEFORGE_FINAL_URL, r"/Final/antiX-(\d+(?:\.\d+)?)/", None, None),
    ):
        try:
            result = latest_upstream_match(
                url, pattern, numeric_key, use_disk_cache=True, timeout=timeout, retries=retries,
            )
            if result is not None:
                return result
        except (RuntimeError, UpstreamUnavailable):
            continue
    return None


def modarchive_latest_additions_year() -> Optional[str]:
    pattern = r"modarchive_(\d{4})_additions"
    for url in (MODARCHIVE_TEXTFILES_URL, MODARCHIVE_TRACKER_URL):
        try:
            result = latest_upstream_match(url, pattern, numeric_key, use_disk_cache=True)
            if result is not None:
                return result
        except (RuntimeError, UpstreamUnavailable):
            continue
    return None


def mx_upstream_release_from_blog() -> Optional[str]:
    text = normalized_page_text(fetch_text_cached(MX_BLOG_URL))
    # Recent posts: "We released MX 25.1 last week" (space separator, no "ISOs now available")
    # Older posts: "MX-23.x ISOs now available" (dash separator)
    versions = re.findall(r"released MX[ -](\d+\.\d+)\b", text, re.I)
    versions += re.findall(r"MX[ -](\d+\.\d+)\b[^\n]{0,120}ISOs?\s+(?:now\s+)?available", text, re.I)
    stable = [v for v in versions if not re.search(rf"MX[ -]{re.escape(v)}\b[^\n]{{0,120}}beta", text, re.I)]
    candidates = stable or versions
    return max(candidates, key=numeric_key) if candidates else None


def manjaro_upstream_from_products_page(variant: str) -> Optional[str]:
    # The Nuxt _payload.json is the same data the products page is rendered from,
    # but ~7x smaller on the wire. HTML page is the fallback if it disappears.
    # Both are on the official site, so staging/prepublish builds are still filtered out.
    pattern = rf"https://download\.manjaro\.org/{re.escape(variant)}/\d+\.\d+(?:\.\d+)?/manjaro-{re.escape(variant)}-(\d+\.\d+(?:\.\d+)?-\d{{6}}-linux\d+)\.iso"
    for url in (MANJARO_PRODUCTS_X86_PAYLOAD_URL, MANJARO_PRODUCTS_X86_URL):
        try:
            text = fetch_text_cached(url)
        except (RuntimeError, UpstreamUnavailable):
            continue
        matches = re.findall(pattern, text, re.I)
        if matches:
            return max(matches, key=manjaro_key)
    return None


def manjaro_upstream_variant(variant: str) -> Optional[str]:
    return manjaro_upstream_from_products_page(variant)


def make_checks(
    local_filenames: Optional[list[str]] = None,
    resolve_ubuntu_series: bool = True,
    only_filters: Optional[set[str]] = None,
) -> list[CheckSpec]:
    checks: list[CheckSpec] = []

    # Filter-aware construction: the dynamically-generated families (Ubuntu series,
    # Ubuntu flavors, Rocky, Rescuezilla) each resolve upstream data *eagerly* to
    # enumerate their checks. When only_filters excludes a family, skip its network
    # resolution and fall back to local-only enumeration — the generated specs get
    # filtered out by the caller anyway. only_filters=None (full run) selects every
    # family, preserving unfiltered behavior. Representative names are matched
    # through the same check_selected() the caller uses, so aliases stay consistent.
    def _family_selected(*sample_names: str) -> bool:
        return any(check_selected(name, only_filters) for name in sample_names)

    want_ubuntu = _family_selected("Ubuntu 0 Desktop", "Ubuntu 0 Live Server")
    want_ubuntu_flavors = _family_selected(
        "Kubuntu 0 Desktop", "Xubuntu 0 Desktop", "Lubuntu 0 Desktop",
        "Ubuntu Studio 0 Desktop", "Ubuntu Budgie 0 Desktop",
    )
    want_rocky = _family_selected("Rocky Linux 0 x86_64 DVD")
    want_rescuezilla = _family_selected("Rescuezilla 64-bit")

    checks.append(
        CheckSpec(
            "Arch Linux ISO",
            lambda fns: latest_local_match(fns, r"^archlinux-(\d{4}\.\d{2}\.\d{2})-x86_64\.iso\.torrent$", date_key),
            tagged_upstream(
                ARCH_RELEASES_URL,
                lambda: (
                    latest_upstream_match(ARCH_RELEASES_URL, r"archlinux-(\d{4}\.\d{2}\.\d{2})-x86_64\.iso", date_key, use_disk_cache=True)
                    or latest_upstream_match(ARCH_RELEASES_URL, r'href="(\d{4}\.\d{2}\.\d{2})/?"', date_key, use_disk_cache=True)
                ),
            ),
            date_key,
        )
    )

    checks.extend(
        [
            CheckSpec(
                "AlmaLinux x86_64",
                lambda fns: latest_local_match(
                    fns,
                    r"^AlmaLinux-(\d+\.\d+(?:\.\d+)?)-x86_64[^\"'<>]*\.torrent$",
                    numeric_key,
                ),
                tagged_upstream(f"{ALMALINUX_REPO_BASE_URL} ; {ALMALINUX_ISOS_URL}", almalinux_upstream_x86_64),
                numeric_key,
            ),
            CheckSpec(
                "antiX Full x64",
                lambda fns: latest_local_match(fns, r"^antiX-(\d+(?:\.\d+)?)_x64-full\.iso\.torrent$", numeric_key),
                tagged_upstream(ANTIX_TORRENT_FILES_URL, antix_upstream_full_x64),
                numeric_key,
            ),
            regex_check(
                "Clonezilla Live amd64",
                r"^clonezilla-live-(\d+\.\d+\.\d+-\d+)-amd64\.iso\.torrent$",
                FOSSTORRENTS_CLONEZILLA_URL,
                r"clonezilla-live-(\d+\.\d+\.\d+-\d+)-amd64\.iso",
                key_func=numeric_key,
                use_disk_cache=True,
            ),
            CheckSpec(
                "EndeavourOS ISO",
                lambda fns: latest_local_match(
                    fns,
                    r"^EndeavourOS_[A-Za-z0-9-]+-(\d{4}\.\d{2}\.\d{2})\.iso\.torrent$",
                    date_key,
                ),
                tagged_upstream(
                    ENDEAVOUR_RELEASE_URL,
                    lambda: latest_upstream_match(
                        ENDEAVOUR_RELEASE_URL,
                        r"EndeavourOS_[A-Za-z0-9-]+-(\d{4}\.\d{2}\.\d{2})\.iso\.torrent",
                        date_key,
                        use_disk_cache=True,
                    ),
                ),
                date_key,
            ),
            CheckSpec(
                "FreeBSD amd64 RELEASE",
                lambda fns: latest_local_match(
                    fns,
                    r"^FreeBSD-(\d+\.\d+)-RELEASE-amd64-(?:dvd1|disc1)\.iso(?:\.xz)?\.torrent$",
                    numeric_key,
                ),
                tagged_upstream(FREEBSD_ISO_ROOT_URL, freebsd_upstream_release),
                numeric_key,
            ),
            CheckSpec(
                "NetBSD amd64 ISO",
                lambda fns: latest_local_match(
                    fns,
                    r"^NetBSD-(\d+\.\d+(?:\.\d+)?)-(?:amd64|x86_64)\.iso(?:\.xz)?\.torrent$",
                    numeric_key,
                ),
                tagged_upstream(NETBSD_ISO_ROOT_URL, netbsd_upstream_release),
                numeric_key,
            ),
            CheckSpec(
                "NetBSD amd64 Install",
                lambda fns: latest_local_match(
                    fns,
                    r"^NetBSD-(\d+\.\d+(?:\.\d+)?)-(?:amd64|x86_64)-install\.img\.gz(?:\.xz)?\.torrent$",
                    numeric_key,
                ),
                tagged_upstream(NETBSD_ISO_ROOT_URL, netbsd_upstream_release),
                numeric_key,
            ),
            CheckSpec(
                "NetBSD amd64 DVD",
                lambda fns: latest_local_match(
                    fns,
                    r"^NetBSD-(\d+\.\d+(?:\.\d+)?)-(?:amd64|x86_64)-dvd\.iso(?:\.xz)?\.torrent$",
                    numeric_key,
                ),
                tagged_upstream(NETBSD_ISO_ROOT_URL, netbsd_upstream_release),
                numeric_key,
            ),
            CheckSpec(
                "Qubes OS x86_64",
                lambda fns: latest_local_match(
                    fns, r"^Qubes-(R\d+\.\d+(?:\.\d+)?)-x86_64\.torrent$", numeric_key
                ),
                tagged_upstream(QUBES_ISO_URLS[0], qubes_upstream_release),
                numeric_key,
            ),
            CheckSpec(
                "Haiku R1 x86_64",
                lambda fns: latest_local_match(
                    fns,
                    r"^haiku-(r1beta\d+)-x86_64\.torrent$",
                    haiku_beta_key,
                ),
                tagged_upstream(HAIKU_CDN_BASE, haiku_latest_beta_upstream),
                haiku_beta_key,
            ),
            regex_check(
                "Kali Installer amd64",
                r"^kali-linux-(\d+\.\d+)-installer-amd64\.iso\.torrent$",
                KALI_TORRENTS_URL,
                r"kali-linux-(\d+\.\d+)-installer-amd64\.iso\.torrent",
                use_disk_cache=True,
            ),
            regex_check(
                "KDE neon User",
                r"^neon-user(?:-desk(?:top)?)?-(\d{8}-\d{4})\.iso\.torrent$",
                KDE_NEON_USER_CURRENT_URL,
                r"neon-user(?:-desk(?:top)?)?-(\d{8}-\d{4})\.iso\.torrent",
                key_func=numeric_key,
                use_disk_cache=True,
            ),
            CheckSpec(
                "LibreOffice Win x86-64 MSI",
                lambda fns: latest_local_match(
                    fns,
                    r"^LibreOffice_(\d+\.\d+\.\d+(?:\.\d+)?)_Win_x86-64\.msi\.torrent$",
                    numeric_key,
                ),
                tagged_upstream(LIBREOFFICE_STABLE_BASE, libreoffice_win_x64_upstream),
                numeric_key,
            ),
            CheckSpec(
                "Mageia x86_64",
                lambda fns: latest_local_match(fns, r"^Mageia-(\d+)-x86_64\.torrent$", int_key),
                tagged_upstream(MAGEIA_ISO_MIRRORS[0], mageia_upstream),
                int_key,
            ),
            CheckSpec(
                "modarchive additions",
                lambda fns: latest_local_match(fns, r"^modarchive_(\d{4})_additions\.torrent$", numeric_key),
                tagged_upstream(MODARCHIVE_TRACKER_URL, modarchive_latest_additions_year),
                numeric_key,
            ),
            regex_check(
                "Alpine Standard x86_64",
                r"^alpine-standard-(\d+\.\d+\.\d+)-x86_64\.iso\.torrent$",
                FOSSTORRENTS_ALPINE_URL,
                r"alpine-standard-(\d+\.\d+\.\d+)-x86_64\.iso",
                key_func=numeric_key,
                use_disk_cache=True,
            ),
            CheckSpec(
                "LMDE Cinnamon 64-bit",
                lambda fns: latest_local_match(
                    fns, r"^lmde-(\d+)-cinnamon-64bit\.iso\.torrent$", int_key
                ),
                tagged_upstream(LMDE_MIRRORS[0], lmde_upstream_latest),
                int_key,
            ),
            regex_check(
                "TrueNAS SCALE",
                r"^TrueNAS-SCALE-(\d+\.\d+\.\d+(?:\.\d+)?)\.iso\.torrent$",
                FOSSTORRENTS_TRUENAS_URL,
                r"TrueNAS\s+(\d+\.\d+\.\d+(?:\.\d+)?)\b",
                key_func=numeric_key,
                use_disk_cache=True,
            ),
            regex_check(
                "SystemRescue amd64",
                r"^systemrescue-(\d+\.\d+)-amd64\.iso\.torrent$",
                FOSSTORRENTS_SYSTEMRESCUE_URL,
                r"systemrescue-(\d+\.\d+)-amd64\.iso",
                key_func=numeric_key,
                use_disk_cache=True,
            ),
            regex_check(
                "Proxmox Mail Gateway",
                r"^proxmox-mail-gateway_(\d+\.\d+-\d+)(?:\.iso)?\.torrent$",
                PROXMOX_DOWNLOADS_URL,
                r"proxmox-mail-gateway_(\d+\.\d+-\d+)(?:\.iso)?\.torrent",
                key_func=numeric_key,
                use_disk_cache=True,
            ),
            regex_check(
                "Proxmox Datacenter Manager",
                r"^proxmox-datacenter-manager_(\d+\.\d+-\d+)(?:\.iso)?\.torrent$",
                PROXMOX_DOWNLOADS_URL,
                r"proxmox-datacenter-manager_(\d+\.\d+-\d+)(?:\.iso)?\.torrent",
                key_func=numeric_key,
                use_disk_cache=True,
            ),
            regex_check(
                "Proxmox VE",
                r"^proxmox-ve_(\d+\.\d+-\d+)(?:\.iso)?\.torrent$",
                PROXMOX_VE_ISO_URL,
                r"proxmox-ve_(\d+\.\d+-\d+)(?:\.iso)?\.torrent",
                key_func=numeric_key,
                use_disk_cache=True,
            ),
            regex_check(
                "Proxmox Backup Server",
                r"^proxmox-backup-server_(\d+\.\d+-\d+)(?:\.iso)?\.torrent$",
                PROXMOX_DOWNLOADS_URL,
                r"proxmox-backup-server_(\d+\.\d+-\d+)(?:\.iso)?\.torrent",
                key_func=numeric_key,
                use_disk_cache=True,
            ),
            regex_check(
                "Slackware 64-bit",
                r"^slackware64-(\d+\.\d+)-install-dvd\.torrent$",
                SLACKWARE_SEEDBOX_URL,
                r"slackware64-(\d+\.\d+)-install-dvd",
                key_func=numeric_key,
                use_disk_cache=True,
                stale_on_error=True,
                timeout=SLACKWARE_TIMEOUT_SECONDS,
                retries=0,
            ),
            regex_check(
                "9front amd64",
                r"^9front-(\d+)\.amd64\.iso\.gz\.torrent$",
                NINEFRONT_ISO_URL,
                r"9front-(\d+)\.amd64\.iso\.gz\.torrent",
                key_func=int_key,
                use_disk_cache=True,
                stale_on_error=True,
            ),
            CheckSpec(
                "NixOS Graphical x86_64",
                lambda fns: latest_local_match(
                    fns,
                    r"^nixos-graphical-(\d+\.\d+\.\d+\.[0-9a-f]+)-x86_64-linux\.iso\.torrent$",
                    numeric_key,
                ),
                tagged_upstream(
                    (NIXOS_TORRENTS_LATEST_URL, NIXOS_TORRENTS_ATOM_URL),
                    nixos_upstream_release,
                ),
                numeric_key,
            ),
            CheckSpec(
                "Parrot OS Security amd64",
                lambda fns: latest_local_match(
                    fns,
                    r"^Parrot-security-(\d+(?:[.\-]\d+)*)_amd64\.iso\.torrent$",
                    numeric_key,
                ),
                tagged_upstream(
                    (PARROT_ISO_ROOT_URL, PARROT_DOWNLOAD_URL),
                    parrot_security_amd64_upstream,
                ),
                numeric_key,
            ),
            regex_check(
                "Zorin OS Core 64-bit",
                r"^Zorin-OS-(\d+(?:\.\d+)?)-Core-64-bit\.iso\.torrent$",
                FOSSTORRENTS_ZORIN_URL,
                r"Zorin-OS-(\d+(?:\.\d+)?)-Core-64-bit\.iso",
                key_func=numeric_key,
                use_disk_cache=True,
            ),
            regex_check(
                "KaOS x86_64",
                r"^KaOS-(\d{4}\.\d{2})-x86_64\.iso\.torrent$",
                FOSSTORRENTS_KAOS_URL,
                r"KaOS-(\d{4}\.\d{2})-x86_64\.iso",
                key_func=numeric_key,
                use_disk_cache=True,
            ),
        ]
    )

    # Bazzite's 10 edition/GPU/form-factor variants each build independently and
    # can sit on different versions at any given time (confirmed live: "Nvidia
    # Open - GNOME" lagged the rest by one build on 2026-09-30) — each needs its
    # own upstream regex isolated to its own <h3> label, not a shared one. The
    # downloaded .torrent FILENAME embeds the version (FossTorrents serves it as
    # e.g. bazzite-44.20260929-stable-amd64.iso.torrent), even though the
    # torrent's own info.name payload does not (always "bazzite-stable-amd64.iso"
    # regardless of build; from 45.20261123 on the filename AND payload gain a
    # "-live" infix, e.g. bazzite-45.20261123-stable-live-amd64.iso.torrent, so
    # the local regex accepts both shapes) — so as usual, delete the old torrent+payload before
    # adding a new version to avoid an on-disk filename collision.
    bazzite_editions = (
        ("Bazzite Desktop", "Bazzite", "stable"),
        ("Bazzite Desktop GNOME", "Bazzite - GNOME", "gnome-stable"),
        ("Bazzite Desktop Nvidia", "Nvidia Stable", "nvidia-stable"),
        ("Bazzite Desktop Nvidia GNOME", "Nvidia Stable - GNOME", "gnome-nvidia-stable"),
        ("Bazzite Desktop Nvidia Open", "Nvidia Open", "nvidia-open-stable"),
        ("Bazzite Desktop Nvidia Open GNOME", "Nvidia Open - GNOME", "gnome-nvidia-open-stable"),
        ("Bazzite Deck", "Deck", "deck-stable"),
        ("Bazzite Deck GNOME", "Deck - GNOME", "deck-gnome-stable"),
        # FossTorrents moved the Nvidia Deck builds under "Home Theater PC
        # Editions" (heading "Home Theater - Nvidia Stable") around 2026-11-23
        # while the .torrent filenames stayed deck-nvidia-*. Accept either
        # heading ("|" separates alternatives) so a revert doesn't break it too.
        ("Bazzite Deck Nvidia", "Deck - Nvidia Stable|Home Theater - Nvidia Stable", "deck-nvidia-stable"),
        ("Bazzite Deck Nvidia GNOME", "Deck - Nvidia Stable - GNOME|Home Theater - Nvidia Stable - GNOME", "deck-nvidia-gnome-stable"),
    )
    checks.extend(
        regex_check(
            name,
            rf"^bazzite-(\d+\.\d{{8}}(?:\.\d+)?)-{re.escape(slug)}(?:-live)?-amd64\.iso\.torrent$",
            FOSSTORRENTS_BAZZITE_URL,
            rf">(?:{'|'.join(re.escape(alt) for alt in label.split('|'))})</span>\s*-\s*(\d+\.\d{{8}}(?:\.\d+)?)</h3>",
            key_func=numeric_key,
            use_disk_cache=True,
        )
        for name, label, slug in bazzite_editions
    )

    # All Debian arches share the same version number per release, so one fetch covers all four checks.
    debian_specs = [
        ("Debian amd64 DVD-1", DEBIAN_DVD_TORRENTS_URL, r"^debian-(\d+\.\d+\.\d+)-amd64-DVD-1\.iso\.torrent$"),
        ("Debian amd64 netinst", DEBIAN_NETINST_TORRENTS_URL, r"^debian-(\d+\.\d+\.\d+)-amd64-netinst\.iso\.torrent$"),
        ("Debian arm64 DVD-1", DEBIAN_ARM64_DVD_TORRENTS_URL, r"^debian-(\d+\.\d+\.\d+)-arm64-DVD-1\.iso\.torrent$"),
        ("Debian arm64 netinst", DEBIAN_ARM64_NETINST_TORRENTS_URL, r"^debian-(\d+\.\d+\.\d+)-arm64-netinst\.iso\.torrent$"),
    ]
    checks.extend(
        CheckSpec(
            name,
            lambda fns, pat=local_pattern: latest_local_match(fns, pat, numeric_key),
            tagged_upstream(display_url, debian_current_version),
            numeric_key,
        )
        for name, display_url, local_pattern in debian_specs
    )

    fedora_specs = [
        ("Fedora Workstation x86_64", r"^Fedora-Workstation-Live-x86_64-(\d+)\.torrent$", r"Fedora-Workstation-Live-x86_64-(\d+)\.torrent"),
        ("Fedora Workstation aarch64", r"^Fedora-Workstation-Live-aarch64-(\d+)\.torrent$", r"Fedora-Workstation-Live-aarch64-(\d+)\.torrent"),
        ("Fedora Server x86_64", r"^Fedora-Server-dvd-x86_64-(\d+)\.torrent$", r"Fedora-Server-dvd-x86_64-(\d+)\.torrent"),
        ("Fedora Server aarch64", r"^Fedora-Server-dvd-aarch64-(\d+)\.torrent$", r"Fedora-Server-dvd-aarch64-(\d+)\.torrent"),
        ("Fedora KDE x86_64", r"^Fedora-KDE-Desktop-Live-x86_64-(\d+)\.torrent$", r"Fedora-KDE-Desktop-Live-x86_64-(\d+)\.torrent"),
        ("Fedora KDE aarch64", r"^Fedora-KDE-Desktop-Live-aarch64-(\d+)\.torrent$", r"Fedora-KDE-Desktop-Live-aarch64-(\d+)\.torrent"),
    ]
    checks.extend(
        CheckSpec(
            name,
            lambda fns, pat=local_pattern: latest_local_match(fns, pat, int_key),
            tagged_upstream(
                FEDORA_TORRENTS_URL,
                lambda pat=upstream_pattern: fedora_upstream_with_page_fallback(pat, int_key),
            ),
            int_key,
        )
        for name, local_pattern, upstream_pattern in fedora_specs
    )

    solus_editions = ("Budgie", "GNOME", "Plasma", "Xfce")
    checks.extend(
        regex_check(
            f"Solus {edition}",
            rf"^Solus-{edition}-Release-(\d{{4}}-\d{{2}}-\d{{2}})\.iso\.torrent$",
            SOLUS_DOWNLOAD_URL,
            rf"Solus-{edition}-Release-(\d{{4}}-\d{{2}}-\d{{2}})(?:\.iso)?\.torrent",
            date_key,
            use_disk_cache=True,
        )
        for edition in solus_editions
    )

    linuxmint_editions = (
        ("Cinnamon", "cinnamon"),
        ("MATE", "mate"),
        ("XFCE", "xfce"),
    )
    checks.extend(
        CheckSpec(
            f"Linux Mint {label}",
            lambda fns, e=edition: latest_local_match(fns, rf"^linuxmint-(\d+(?:\.\d+)?)-{re.escape(e)}-64bit\.iso\.torrent$", numeric_key),
            tagged_upstream(LINUXMINT_STABLE_MIRRORS[0], lambda e=edition: linuxmint_upstream_for_edition(e)),
            numeric_key,
        )
        for label, edition in linuxmint_editions
    )

    checks.append(regex_check(
        "CachyOS Desktop",
        r"^cachyos-desktop-linux-(\d{6})\.torrent$",
        CACHYOS_DOWNLOAD_URL,
        r"cachyos-desktop-linux-(\d{6})",
        key_func=numeric_key,
        use_disk_cache=True,
    ))

    manjaro_variants = (
        ("GNOME", "gnome"),
        ("KDE", "kde"),
        ("XFCE", "xfce"),
    )
    checks.extend(
        CheckSpec(
            f"Manjaro {label}",
            lambda fns, v=variant: latest_local_match(
                fns,
                rf"^manjaro-{re.escape(v)}-(\d+\.\d+(?:\.\d+)?-\d{{6}}-linux\d+)\.iso\.torrent$",
                manjaro_key,
            ),
            tagged_upstream(MANJARO_PRODUCTS_X86_PAYLOAD_URL, lambda v=variant: manjaro_upstream_variant(v)),
            manjaro_key,
        )
        for label, variant in manjaro_variants
    )

    mx_variants = (
        ("Fluxbox", "fluxbox", r"^MX-(\d+\.\d+)_fluxbox_x64\.iso\.torrent$"),
        ("KDE", "kde", r"^MX-(\d+\.\d+)_KDE_x64\.iso\.torrent$"),
        ("XFCE AHS", "xfce_ahs", r"^MX-(\d+\.\d+)_Xfce_ahs_x64\.iso\.torrent$"),
        ("XFCE", "xfce", r"^MX-(\d+\.\d+)_Xfce_x64\.iso\.torrent$"),
    )
    checks.extend(
        CheckSpec(
            f"MX Linux {label}",
            lambda fns, pat=local_pattern: latest_local_match(fns, pat, numeric_key),
            tagged_upstream(MX_SOURCEFORGE_RSS_URL, lambda v=variant: mx_upstream_variant(v)),
            numeric_key,
        )
        for label, variant, local_pattern in mx_variants
    )

    checks.extend(
        [
        CheckSpec(
            "Pop!_OS Generic",
            lambda fns: latest_local_match(fns, r"^pop-os_(\d+\.\d+_amd64_(?:intel|generic)_\d+)\.iso\.torrent$", popos_key),
            tagged_upstream(
                FOSSTORRENTS_POPOS_URL,
                lambda: popos_upstream_variant("intel"),
            ),
            popos_key,
        ),
        CheckSpec(
            "Pop!_OS NVIDIA",
            lambda fns: latest_local_match(fns, r"^pop-os_(\d+\.\d+_amd64_nvidia_\d+)\.iso\.torrent$", popos_key),
            tagged_upstream(
                FOSSTORRENTS_POPOS_URL,
                lambda: popos_upstream_variant("nvidia"),
            ),
            popos_key,
        ),
        CheckSpec(
            "Raspberry Pi OS arm64",
            lambda fns: latest_local_match(
                fns,
                r"^(\d{4}-\d{2}-\d{2})-raspios-[A-Za-z0-9_-]+-arm64\.img\.xz\.torrent$",
                date_key,
            ),
            tagged_upstream(
                RASPIOS_ARM64_LATEST_URL,
                lambda: raspberry_pi_os_latest_date(RASPIOS_ARM64_LATEST_URL),
            ),
            date_key,
        ),
        CheckSpec(
            "Raspberry Pi OS arm64 Full",
            lambda fns: latest_local_match(
                fns,
                r"^(\d{4}-\d{2}-\d{2})-raspios-[A-Za-z0-9_-]+-arm64-full\.img\.xz\.torrent$",
                date_key,
            ),
            tagged_upstream(
                RASPIOS_FULL_ARM64_LATEST_URL,
                lambda: raspberry_pi_os_latest_date(RASPIOS_FULL_ARM64_LATEST_URL),
            ),
            date_key,
        ),
        CheckSpec(
            "Raspberry Pi OS arm64 Lite",
            lambda fns: latest_local_match(
                fns,
                r"^(\d{4}-\d{2}-\d{2})-raspios-[A-Za-z0-9_-]+-arm64-lite\.img\.xz\.torrent$",
                date_key,
            ),
            tagged_upstream(
                RASPIOS_LITE_ARM64_LATEST_URL,
                lambda: raspberry_pi_os_latest_date(RASPIOS_LITE_ARM64_LATEST_URL),
            ),
            date_key,
        ),
        CheckSpec(
            "Rescuezilla 64-bit",
            lambda fns: rescuezilla_local_for_codename(
                fns, ubuntu_latest_supported_lts_codename()
            ),
            tagged_upstream(
                f"{RESCUEZILLA_DOWNLOAD_URL} ; {FOSSTORRENTS_RESCUEZILLA_URL}",
                rescuezilla_upstream_latest_lts,
            ),
            rescuezilla_key,
        ),
        CheckSpec(
            "Rescuezilla 64-bit Interim",
            lambda fns: rescuezilla_local_for_codename(
                fns, ubuntu_latest_supported_interim_codename()
            ),
            tagged_upstream(
                f"{RESCUEZILLA_DOWNLOAD_URL} ; {FOSSTORRENTS_RESCUEZILLA_URL}",
                rescuezilla_upstream_latest_interim,
            ),
            rescuezilla_key,
        ),
        *[
            CheckSpec(
                rocky_check_name(major),
                lambda fns, n=major: latest_local_match(
                    fns, rf"^Rocky-({n}\.\d+)-x86_64-{rocky_dvd_suffix(n)}\.torrent$", numeric_key
                ),
                tagged_upstream(
                    f"{ROCKY_TORRENTS_BASE_URL}{major}/isos/x86_64/",
                    lambda n=major: latest_upstream_match(
                        f"{ROCKY_TORRENTS_BASE_URL}{n}/isos/x86_64/",
                        rf"Rocky-({n}\.\d+)-x86_64-{rocky_dvd_suffix(n)}\.torrent",
                        numeric_key,
                        use_disk_cache=True,
                    ),
                ),
                numeric_key,
            )
            for major in rocky_major_versions_to_check(local_filenames or [], allow_network=resolve_ubuntu_series and want_rocky)
        ],
        ]
    )

    # Generate a per-codename check for any Rescuezilla torrents found locally that
    # are not already covered by the primary LTS or interim check above.
    if local_filenames:
        rz_pat = re.compile(
            r"^rescuezilla-[A-Za-z0-9._\-]+-64bit\.([a-z0-9]+)\.iso\.torrent$"
        )
        rz_local_codenames = {
            m.group(1) for fn in local_filenames if (m := rz_pat.match(fn))
        }
        primary_rz_codenames: set[str] = set()
        if resolve_ubuntu_series and want_rescuezilla:
            for _fn in [ubuntu_latest_supported_lts_codename, ubuntu_latest_supported_interim_codename]:
                try:
                    cn = _fn()
                    if cn:
                        primary_rz_codenames.add(cn.lower())
                except Exception:
                    pass
        for codename in sorted(rz_local_codenames - primary_rz_codenames):
            checks.append(CheckSpec(
                f"Rescuezilla 64-bit ({codename})",
                lambda fns, cn=codename: (
                    max(
                        [
                            m.group(1)
                            for fn in fns
                            if (m := re.match(
                                r"^rescuezilla-([A-Za-z0-9._\-]+-64bit\.[a-z0-9]+)\.iso\.torrent$",
                                fn,
                            ))
                            and m.group(1).lower().endswith(f".{cn}")
                        ],
                        key=rescuezilla_key,
                        default=None,
                    )
                ),
                tagged_upstream(
                    f"{RESCUEZILLA_DOWNLOAD_URL} ; {FOSSTORRENTS_RESCUEZILLA_URL}",
                    lambda cn=codename: rescuezilla_upstream_for_codename(cn),
                ),
                rescuezilla_key,
            ))

    if resolve_ubuntu_series and want_ubuntu:
        try:
            ubuntu_series = ubuntu_supported_series()
        except (RuntimeError, UpstreamUnavailable):
            # If meta-release is temporarily unavailable, keep checks usable.
            ubuntu_series = ubuntu_series_from_local(local_filenames or [])
    else:
        ubuntu_series = ubuntu_series_from_local(local_filenames or [])

    for series in ubuntu_series:
        checks.append(
            CheckSpec(
                f"Ubuntu {series} Desktop",
                lambda fns, s=series: latest_local_match(
                    fns, rf"^ubuntu-({re.escape(s)}(?:\.\d+)*)-desktop-amd64\.iso\.torrent$", numeric_key
                ),
                tagged_upstream(
                    f"{UBUNTU_RELEASES_BASE}/{series}/",
                    lambda s=series: latest_value_from_text(
                        ubuntu_release_page_text(s),
                        rf"ubuntu-({re.escape(s)}(?:\.\d+)*)-desktop-amd64\.iso\.torrent",
                        numeric_key,
                    ),
                ),
                numeric_key,
            )
        )
        checks.append(
            CheckSpec(
                f"Ubuntu {series} Live Server",
                lambda fns, s=series: latest_local_match(
                    fns, rf"^ubuntu-({re.escape(s)}(?:\.\d+)*)-live-server-amd64\.iso\.torrent$", numeric_key
                ),
                tagged_upstream(
                    f"{UBUNTU_RELEASES_BASE}/{series}/",
                    lambda s=series: latest_value_from_text(
                        ubuntu_release_page_text(s),
                        rf"ubuntu-({re.escape(s)}(?:\.\d+)*)-live-server-amd64\.iso\.torrent",
                        numeric_key,
                    ),
                ),
                numeric_key,
            )
        )

    if want_ubuntu:
        checks.append(
            CheckSpec(
                UBUNTU_FEED_CHECK_NAME,
                lambda fns: None,
                tagged_upstream(f"{UBUNTU_RELEASES_BASE}/ ; {UBUNTU_META_RELEASE_URL}", lambda: None),
                date_key,
            )
        )

    # Ubuntu flavor desktops (Kubuntu, Xubuntu, Lubuntu, Ubuntu Studio, Ubuntu
    # Budgie): policy is to keep only the latest LTS, so each check tracks the
    # current LTS series rather than a pinned version.
    flavor_lts_series: Optional[str] = None
    flavor_lts_codename: Optional[str] = None
    if resolve_ubuntu_series and want_ubuntu_flavors:
        try:
            flavor_lts_series = ubuntu_latest_supported_lts_series()
            flavor_lts_codename = ubuntu_latest_supported_lts_codename()
        except (RuntimeError, UpstreamUnavailable):
            flavor_lts_series = None
    if flavor_lts_series is None:
        flavor_lts_series = ubuntu_flavor_latest_lts_series_from_local(local_filenames or [])
    if flavor_lts_codename is None and flavor_lts_series is not None:
        # Reverse lookup from the meta-release codename→series dict.
        series_to_codename = {v: k for k, v in ubuntu_codename_to_series().items()}
        flavor_lts_codename = series_to_codename.get(flavor_lts_series)

    if flavor_lts_series is not None:
        s_re = re.escape(flavor_lts_series)
        for label, slug in (
            ("Kubuntu", "kubuntu"),
            ("Xubuntu", "xubuntu"),
            ("Lubuntu", "lubuntu"),
            ("Ubuntu Studio", "ubuntustudio"),
            ("Ubuntu Budgie", "ubuntu-budgie"),
        ):
            # torrent.ubuntu.com uses codename-based paths and is reliably accessible;
            # cdimage.ubuntu.com/flavor/releases/{version}/ returns 403 for some flavors.
            if flavor_lts_codename is not None:
                flavor_url = f"{UBUNTU_TORRENT_BASE}/{slug}/releases/{flavor_lts_codename}/release/desktop/"
            else:
                flavor_url = f"{UBUNTU_CDIMAGE_BASE}/{slug}/releases/{flavor_lts_series}/release/"
            checks.append(regex_check(
                f"{label} {flavor_lts_series} Desktop",
                rf"^{re.escape(slug)}-({s_re}(?:\.\d+)*)-desktop-amd64\.iso\.torrent$",
                flavor_url,
                rf"{re.escape(slug)}-({s_re}(?:\.\d+)*)-desktop-amd64\.iso\.torrent",
                key_func=numeric_key,
                use_disk_cache=True,
            ))

    checks.sort(key=lambda c: c.name.lower())
    return checks


def _run_checks_internal(
    torrent_dir: Path,
    only_filters: Optional[set[str]] = None,
    show_progress: bool = True,
    strict_foss: bool = False,
    config: RuntimeConfig = RuntimeConfig(),
    collect_timings: bool = False,
) -> tuple[list[CheckResult], list[str], Optional[RunTimingSummary]]:
    # Create the collector before prewarm/setup (not after) and bind it into the
    # context so copy_context()-propagated workers (prewarm, nested pools) count
    # their fetches too — otherwise the prewarm phase's network work is invisible
    # to the fetch/live counters even though it's in the wall time.
    collector = TimingCollector() if collect_timings else None
    with configured_runtime(config), configured_timing(collector):
        try:
            started = time.perf_counter()
            run_at = datetime.now().astimezone()
            phase_marks: list[tuple[str, float]] = []
            def _mark(name: str, last: float) -> float:
                now = time.perf_counter()
                phase_marks.append((name, now - last))
                return now
            _t = started
            if show_progress:
                print("[prep] Preparing checks...", file=sys.stderr, flush=True)
            filenames = list_torrent_filenames(torrent_dir)
            _t = _mark("filenames", _t)
            # Run prewarm_shared_upstream() in parallel with the interim
            # Rescuezilla resolution. Both are pure network work on the main
            # thread; serialized they cost ~0.7s + ~1.2s = ~2s before any
            # per-check worker dispatches.  make_checks() must still wait for
            # prewarm_shared since it resolves Ubuntu series via cached fetches.
            #
            # Prewarm only pays off on a full run, where high-fanout shared URLs
            # feed many checks. A narrow --only run touches few checks, so warming
            # the entire shared set would fetch upstreams the run never uses; skip
            # it and let the selected checks warm their own caches. Likewise only
            # resolve the interim-keep question when the interim check survives the
            # filter. make_checks() is itself filter-aware (only_filters), so an
            # --only run skips the eager Ubuntu/Rocky/Rescuezilla network resolution
            # for unselected families too.
            do_prewarm = not only_filters
            want_interim = check_selected("Rescuezilla 64-bit Interim", only_filters)
            def _resolve_keep_interim() -> bool:
                try:
                    interim_codename = ubuntu_latest_supported_interim_codename()
                    return bool(
                        interim_codename
                        and rescuezilla_upstream_for_codename(interim_codename) is not None
                    )
                except Exception:
                    return False
            with ThreadPoolExecutor(max_workers=2) as setup_ex:
                interim_future = submit_ctx(setup_ex, _resolve_keep_interim) if want_interim else None
                prewarm_future = submit_ctx(setup_ex, prewarm_shared_upstream) if do_prewarm else None
                if prewarm_future is not None:
                    prewarm_future.result()
                _t = _mark("prewarm_shared", _t)
                if collector is not None:
                    if collector.prewarm_wave1_seconds is not None:
                        phase_marks.append(("prewarm_shared:wave1", collector.prewarm_wave1_seconds))
                    if collector.prewarm_wave2_seconds is not None:
                        phase_marks.append(("prewarm_shared:wave2", collector.prewarm_wave2_seconds))
                checks = [c for c in make_checks(filenames, only_filters=only_filters) if check_selected(c.name, only_filters)]
                _t = _mark("make_checks", _t)
                keep_interim = interim_future.result() if interim_future is not None else False
            if not keep_interim:
                checks = [c for c in checks if c.name != "Rescuezilla 64-bit Interim"]
            if not checks:
                raise ValueError("No checks selected; adjust --only filters")
            total = len(checks)

            indexed_results: dict[int, CheckResult] = {}
            indexed_timings: dict[int, float] = {}
            workers = max(1, min(config.http_workers, total))
            _t = _mark("interim_filter", _t)
            with ThreadPoolExecutor(max_workers=workers) as executor:
                future_map = {
                    executor.submit(run_single_check_timed, spec, filenames, strict_foss, config, collector): (idx, spec)
                    for idx, spec in enumerate(checks, start=1)
                }
                _t = _mark("dispatch", _t)
                for future in as_completed(future_map):
                    idx, spec = future_map[future]
                    result, elapsed = future.result()
                    indexed_results[idx] = result
                    indexed_timings[idx] = elapsed
                    if show_progress:
                        print(f"[{idx}/{total}] {result.status} {spec.name}", file=sys.stderr, flush=True)
            ordered_results = apply_identical_relabels(
                checks, [indexed_results[idx] for idx in range(1, total + 1)], filenames, torrent_dir
            )
            if not collect_timings or collector is None:
                return ordered_results, filenames, None
            _mark("worker_join", _t)
            # Flush here (not just in the finally below) so its cost lands inside
            # total_seconds — otherwise TIMINGS total= and the run-log wall_s
            # (which wraps this whole call) diverge by the flush's cost. The
            # finally-block call becomes a no-op safety net via the _CACHE_DIRTY
            # check in cache_flush() itself.
            cache_flush()
            summary = RunTimingSummary(
                run_at=run_at,
                total_seconds=time.perf_counter() - started,
                checks=[
                    CheckTiming(
                        name=indexed_results[idx].name,
                        status=indexed_results[idx].status,
                        seconds=indexed_timings[idx],
                    )
                    for idx in range(1, total + 1)
                ],
                fetch_calls=collector.fetch_calls,
                cache_hits=collector.cache_hits,
                disk_cache_hits=collector.disk_cache_hits,
                inflight_waits=collector.inflight_waits,
                live_fetches=collector.live_fetches,
                live_fetch_seconds=collector.live_fetch_seconds,
                fetches=sorted(collector.live_fetch_by_url.values(), key=lambda item: item.seconds, reverse=True),
                workers=workers,
                python_cache_hits=collector.python_cache_hits,
                phases=phase_marks,
                fetch_retries=collector.fetch_retries,
                retried_fetches=sorted(collector.retry_fetch_by_url.values(), key=lambda item: item.seconds, reverse=True),
                failed_fetches=list(collector.failed_fetches),
            )
            return ordered_results, filenames, summary
        finally:
            cache_flush()


def run_checks(
    torrent_dir: Path,
    only_filters: Optional[set[str]] = None,
    show_progress: bool = True,
    strict_foss: bool = False,
    config: RuntimeConfig = RuntimeConfig(),
) -> list[CheckResult]:
    results, _, _ = _run_checks_internal(
        torrent_dir,
        only_filters=only_filters,
        show_progress=show_progress,
        strict_foss=strict_foss,
        config=config,
        collect_timings=False,
    )
    return results


def summarize_non_ok_results(non_ok: list[CheckResult]) -> tuple[str, int, int, int, int, int, int]:
    """(summary status, updates, warnings, waiting, unknown, errors, identical)."""
    update_count = sum(1 for r in non_ok if r.status == "UPDATE")
    identical_count = sum(1 for r in non_ok if r.status == "IDENTICAL")
    warn_count = sum(1 for r in non_ok if r.status == "WARN")
    waiting_count = sum(1 for r in non_ok if r.status == "WAITING")
    unknown_count = sum(1 for r in non_ok if r.status == "UNKNOWN")
    error_count = sum(1 for r in non_ok if r.status == "ERROR")
    if error_count > 0:
        summary_status = "ERROR"
    elif update_count > 0:
        summary_status = "UPDATE"
    elif warn_count > 0:
        summary_status = "WARN"
    elif identical_count > 0:
        summary_status = "IDENTICAL"
    elif unknown_count > 0:
        summary_status = "UNKNOWN"
    else:
        summary_status = "WAITING"
    return summary_status, update_count, warn_count, waiting_count, unknown_count, error_count, identical_count


def annotate_result(result: CheckResult, now: Optional[datetime] = None) -> CheckResult:
    check_now = now or datetime.now(timezone.utc)
    details: list[str] = []
    if result.detail:
        details.append(result.detail)

    age_detail = release_age_detail(result.name, result.upstream, check_now)
    if age_detail:
        details.append(age_detail)

    if result.status == "OK" and result.local and result.upstream and result.local == result.upstream:
        unchanged_detail = unchanged_info_detail(result.name, result.upstream, check_now)
        if unchanged_detail:
            details.append(unchanged_detail)

    status = result.status
    if result.status == "OK":
        soon_detail = expiring_soon_detail(result.expires, check_now)
        if soon_detail:
            status = "WARN"
            details.append(soon_detail)

    return CheckResult(
        result.name,
        result.source,
        result.local,
        result.upstream,
        status,
        result.expires,
        "; ".join(details),
    )


def collect_removal_candidates(
    filenames: list[str],
    results: list[CheckResult],
    now: Optional[datetime] = None,
) -> list[RemovalCandidate]:
    check_now = now or datetime.now(timezone.utc)
    upstream_by_name = {r.name: r.upstream for r in results if r.upstream}
    candidates: dict[str, RemovalCandidate] = {}

    def add(filename: str, reason: str) -> None:
        if filename not in candidates:
            candidates[filename] = RemovalCandidate(filename, reason)

    for fn in filenames:
        m = re.match(r"^ubuntu-(\d{2}\.\d{2})(?:\.\d+)?-(?:desktop|live-server)-amd64\.iso\.torrent$", fn, re.I)
        if m:
            series = m.group(1)
            eol = ubuntu_standard_support_end_date(series)
            if eol and check_now > eol:
                add(fn, f"Ubuntu {series} standard support ended on {eol.strftime('%Y-%m-%d')}")
            continue

        m = re.match(r"^pop-os_(\d+\.\d+_amd64_(?:intel|generic|nvidia)_\d+)\.iso\.torrent$", fn, re.I)
        if m:
            series = popos_series_from_value(m.group(1))
            eol = ubuntu_standard_support_end_date(series) if series else None
            if eol and check_now > eol:
                add(fn, f"Pop!_OS {series} support ended on {eol.strftime('%Y-%m-%d')}")
            continue

        m = re.match(r"^rescuezilla-([A-Za-z0-9._\-]+-64bit\.[a-z0-9]+)\.iso\.torrent$", fn, re.I)
        if m:
            codename = rescuezilla_codename_from_value(m.group(1))
            series = ubuntu_series_for_codename(codename or "")
            eol = ubuntu_standard_support_end_date(series) if series else None
            if eol and check_now > eol:
                add(fn, f"Rescuezilla base Ubuntu support ended on {eol.strftime('%Y-%m-%d')}")
            continue

        m = re.match(r"^debian-(\d+\.\d+\.\d+)-(?:amd64|arm64)-(?:DVD-1|netinst)\.iso\.torrent$", fn, re.I)
        if m:
            detail = distro_eol_detail_if_unsupported("Debian amd64 netinst", local=m.group(1), now=check_now)
            if detail:
                add(fn, detail)
            continue

        m = re.match(
            r"^Fedora-(?:Workstation-Live-(?:x86_64|aarch64)|Server-dvd-(?:x86_64|aarch64)|KDE-Desktop-Live-(?:x86_64|aarch64))-(\d+)\.torrent$",
            fn,
            re.I,
        )
        if m:
            detail = distro_eol_detail_if_unsupported("Fedora Workstation x86_64", local=m.group(1), now=check_now)
            if detail:
                add(fn, detail)
            continue

        feed_match = next(
            ((fm, check_name) for pattern, check_name in LIFECYCLE_FEED_FILENAME_PATTERNS
             if (fm := re.match(pattern, fn, re.I))),
            None,
        )
        if feed_match:
            fm, check_name = feed_match
            detail = distro_eol_detail_if_unsupported(check_name, local=fm.group(1), now=check_now)
            if detail:
                add(fn, detail)
            continue

        m = re.match(r"^Rocky-(\d+)(\.\d+)-x86_64-dvd\d*\.torrent$", fn, re.I)
        if m:
            major = int(m.group(1))
            local_ver = f"{m.group(1)}{m.group(2)}"
            detail = distro_eol_detail_if_unsupported(rocky_check_name(major), local=local_ver, now=check_now)
            if detail:
                add(fn, detail)
            continue

        m = re.match(r"^AlmaLinux-(\d+\.\d+(?:\.\d+)?)-x86_64[^\"'<>]*\.torrent$", fn, re.I)
        if m:
            detail = distro_eol_detail_if_unsupported("AlmaLinux x86_64", local=m.group(1), now=check_now)
            if detail:
                add(fn, detail)
            continue

        m = re.match(r"^Qubes-(R\d+\.\d+(?:\.\d+)?)-x86_64\.torrent$", fn, re.I)
        if m:
            local_ver = m.group(1)
            upstream = upstream_by_name.get("Qubes OS x86_64")
            if upstream and numeric_key(local_ver) < numeric_key(upstream):
                add(fn, f"Superseded by current Qubes OS release {upstream}")
            continue

    return sorted(candidates.values(), key=lambda c: c.filename.lower())


def run_tune_jobs(args: "argparse.Namespace") -> int:
    """Try a range of --jobs values and report wall-clock times to find the sweet spot."""
    reps        = args.tune_reps
    jobs_ladder = [1, 2, 4, 6, 8, 10, 12, 14, 16, 20, 24, 32, 40, 48, 64, 96]
    script      = sys.argv[0]

    # NOTE: --refresh is intentionally not forwarded; each rep already gets an
    # isolated temp cache file so cold-cache behaviour is guaranteed without it.
    # --no-log is always forced on child runs (regardless of whether the parent
    # --tune-jobs invocation passed it) — benchmark repetitions aren't real
    # freshness runs and must never pollute the operational run-log history.
    passthrough: list[str] = [
        "--timings", "--timings-top", "0",
        "--no-progress", "--quiet", "--no-log",
        "--torrent-dir", str(args.torrent_dir),
        "--timeout",     str(args.timeout),
    ]
    if args.only:
        passthrough += ["--only", args.only]
    if getattr(args, "strict_foss", False):
        passthrough.append("--strict-foss")
    if getattr(args, "activity_stale_days", None) is not None:
        passthrough += ["--activity-stale-days", str(args.activity_stale_days)]

    def _fmt(t: Optional[float]) -> str:
        return f"{t:6.2f}s" if t is not None else "  ERROR"

    default_jobs = RuntimeConfig().http_workers
    rep_header = " | ".join(f"{'rep' + str(i + 1):>7}" for i in range(reps))
    header     = f"  {'jobs':>4} | {rep_header} |    mean"
    divider    = "  " + "-" * (len(header) - 2)

    print(f"Benchmarking --jobs values ({reps} rep{'s' if reps != 1 else ''} each)…", flush=True)
    print(f"Current default: --jobs {default_jobs}")
    print()
    print(header)
    print(divider)

    best_jobs: Optional[int] = None
    best_mean  = float("inf")

    for jobs in jobs_ladder:
        times: list[Optional[float]] = []
        for rep in range(1, reps + 1):
            print(f"  testing --jobs {jobs:<2}  ({rep}/{reps})…", end="\r", file=sys.stderr, flush=True)
            tmp_fd, tmp_path = tempfile.mkstemp(suffix=".json", prefix=".tune_cache_")
            os.close(tmp_fd)
            try:
                cmd  = [sys.executable, script, "--jobs", str(jobs), "--cache-file", tmp_path] + passthrough
                proc = subprocess.run(cmd, capture_output=True, text=True)
            finally:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
            elapsed: Optional[float] = None
            for line in proc.stderr.splitlines():
                m = re.search(r"\btotal=([\d.]+)s", line)
                if m:
                    elapsed = float(m.group(1))
                    break
            times.append(elapsed)

        print(" " * 50, end="\r", file=sys.stderr, flush=True)  # clear progress line

        valid = [t for t in times if t is not None]
        mean: Optional[float] = (sum(valid) / len(valid)) if valid else None
        if mean is not None and mean < best_mean:
            best_mean = mean
            best_jobs = jobs

        rep_cols = " | ".join(_fmt(t) for t in times)
        marker = " *" if jobs == default_jobs else ""
        print(f"  {jobs:>4} | {rep_cols} | {_fmt(mean)}{marker}", flush=True)

    print()
    if best_jobs is not None:
        print(f"Best: --jobs {best_jobs}  (mean {best_mean:.2f}s)")
    return 0


def _append_run_log(
    run_at: datetime,
    wall_s: float,
    results: list[CheckResult],
    removal_candidates: int,
    jobs: int,
    only_filters: Optional[set[str]],
    timing_summary: Optional[RunTimingSummary],
) -> None:
    record: dict[str, object] = {
        "run_at": run_at.isoformat(),
        "wall_s": round(wall_s, 3),
        "total": len(results),
        "ok": sum(1 for r in results if r.status == "OK"),
        "update": sum(1 for r in results if r.status == "UPDATE"),
        "identical": sum(1 for r in results if r.status == "IDENTICAL"),
        "warn": sum(1 for r in results if r.status == "WARN"),
        "waiting": sum(1 for r in results if r.status == "WAITING"),
        "unknown": sum(1 for r in results if r.status == "UNKNOWN"),
        "error": sum(1 for r in results if r.status == "ERROR"),
        "removal_candidates": removal_candidates,
        "jobs": jobs,
        "only": sorted(only_filters) if only_filters else None,
    }
    if timing_summary is not None:
        record["fetch_calls"] = timing_summary.fetch_calls
        record["cache_hits"] = timing_summary.cache_hits
        record["disk_cache_hits"] = timing_summary.disk_cache_hits
        record["python_cache_hits"] = timing_summary.python_cache_hits
        record["inflight_waits"] = timing_summary.inflight_waits
        record["live_fetches"] = timing_summary.live_fetches
        record["live_fetch_s"] = round(timing_summary.live_fetch_seconds, 3)
        record["fetch_retries"] = timing_summary.fetch_retries
    try:
        with RUN_LOG_FILE.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, separators=(",", ":")) + "\n")
    except OSError:
        pass


def main() -> int:
    parser = argparse.ArgumentParser(description="Check local Linux distro torrents against upstream releases.")
    parser.add_argument(
        "--only",
        metavar="LIST",
        help="Comma-separated filter list (e.g. arch,ubuntu,kali). Matches by family/name.",
    )
    parser.add_argument(
        "--short",
        action="store_true",
        help="Print only non-OK result lines.",
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="Minimal output: no progress meter; print issue summary + non-OK lines, or a single OK summary.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print results and removal candidates as a JSON object.",
    )
    parser.add_argument(
        "--self-test",
        action="store_true",
        help="Run the local unittest suite and exit.",
    )
    parser.add_argument(
        "--list-checks",
        action="store_true",
        help="List the checks that would run and exit. Uses local-only Ubuntu series discovery.",
    )
    parser.add_argument(
        "--timings",
        action="store_true",
        help="Print a timing summary to stderr after the run.",
    )
    parser.add_argument(
        "--timings-all",
        action="store_true",
        help="With --timings, print timing rows for all checks.",
    )
    parser.add_argument(
        "--timings-phases",
        action="store_true",
        help="With --timings, print PHASE rows (setup-phase profiling). Implied by --timings-all.",
    )
    parser.add_argument(
        "--timings-top",
        metavar="N",
        type=int,
        default=10,
        help="With --timings, print the top N slowest checks (default: 10).",
    )
    parser.add_argument(
        "--torrent-dir", "--dir",
        metavar="PATH",
        default=str(TORRENT_DIR),
        help=f"Torrent directory to scan (default: {TORRENT_DIR})",
    )
    parser.add_argument(
        "--cache-file",
        metavar="PATH",
        default=None,
        help="Override the on-disk cache file path (default: .torrent_freshness_cache.json next to the script).",
    )
    parser.add_argument(
        "--timeout",
        metavar="SECONDS",
        type=int,
        default=DEFAULT_HTTP_TIMEOUT,
        help=f"HTTP timeout in seconds (default: {DEFAULT_HTTP_TIMEOUT})",
    )
    parser.add_argument(
        "--jobs",
        metavar="N",
        type=int,
        default=RuntimeConfig().http_workers,
        help=f"Number of concurrent upstream checks (default: {RuntimeConfig().http_workers})",
    )
    parser.add_argument(
        "--tune-jobs",
        action="store_true",
        help="Benchmark a range of --jobs values and print a timing table.",
    )
    parser.add_argument(
        "--tune-reps",
        metavar="N",
        type=int,
        default=2,
        help="Repetitions per --jobs value when tuning (default: 2).",
    )
    parser.add_argument(
        "--debug-rescuezilla",
        action="store_true",
        help="Print Rescuezilla scrape diagnostics to stderr.",
    )
    parser.add_argument(
        "--debug-foss",
        action="store_true",
        help="Print FOSS/official source-resolution diagnostics to stderr for Pop!_OS and FreeBSD checks.",
    )
    parser.add_argument(
        "--strict-foss",
        action="store_true",
        help=(
            "Disable relaxed FOSS fallbacks. For Pop!_OS, require variant revision "
            "discovery; do not treat major-release-only matches as OK."
        ),
    )
    parser.add_argument(
        "--activity-stale-days",
        metavar="DAYS",
        type=int,
        default=None,
        help=(
            "Override upstream-activity stale threshold for all checks. "
            "Set 0 or negative to disable activity-based stale warnings."
        ),
    )
    parser.add_argument(
        "--no-progress",
        action="store_true",
        help="Suppress per-check progress lines (Checking/OK/UPDATE) on stderr.",
    )
    parser.add_argument(
        "--refresh",
        action="store_true",
        help="Clear the on-disk artifact/page cache before running; lifecycle API cache is preserved.",
    )
    parser.add_argument(
        "--no-log",
        action="store_true",
        help=f"Skip appending this run to the run log ({RUN_LOG_FILE.name}).",
    )
    args = parser.parse_args()
    if args.cache_file is not None:
        # NOTE: mutating the module-level RESCUEZILLA_CACHE_FILE means main()
        # is not re-entrant.  This is fine for a CLI tool with a single call
        # site; do not call main() from a thread or a test.
        global RESCUEZILLA_CACHE_FILE
        RESCUEZILLA_CACHE_FILE = Path(args.cache_file).expanduser()
    if getattr(args, "refresh", False):
        cache_refresh_preserving_lifecycle()
    if args.self_test:
        return run_self_test()
    if args.tune_jobs:
        return run_tune_jobs(args)

    torrent_dir = Path(args.torrent_dir).expanduser()
    only_filters = parse_only_filters(args.only)
    if args.list_checks:
        return list_checks_command(torrent_dir, only_filters)

    config = RuntimeConfig(
        http_timeout_seconds=max(1, args.timeout),
        debug_rescuezilla=bool(args.debug_rescuezilla),
        debug_foss=bool(args.debug_foss),
        activity_stale_days_override=args.activity_stale_days,
        http_workers=max(1, args.jobs),
    )

    log_run_at = datetime.now().astimezone()
    log_started = time.perf_counter()
    try:
        results, filenames, timing_summary = _run_checks_internal(
            torrent_dir,
            only_filters=only_filters,
            show_progress=(not args.quiet and not args.no_progress),
            strict_foss=bool(args.strict_foss),
            config=config,
            collect_timings=bool(args.timings),
        )
    except Exception as e:
        print(f"ERROR: {e}")
        return 1
    # Round once here and reuse everywhere below — rounding the same raw float
    # separately at each display site (TIMINGS at 2dp, run-log wall_s at 3dp)
    # is double rounding and can disagree right at a .xx5 boundary.
    log_wall_s = round(time.perf_counter() - log_started, 3)
    # Overwrite with the single outer measurement so the printed TIMINGS total=
    # and the run-log wall_s are the exact same float, not two independent
    # perf_counter() snapshots that can only ever agree to within their gap.
    if timing_summary is not None:
        timing_summary = replace(timing_summary, total_seconds=log_wall_s)

    try:
        removal_candidates = collect_removal_candidates(filenames, results)
    except Exception:
        removal_candidates = []
    lifecycle_note = lifecycle_feed_issue_note()

    any_update = any(r.status == "UPDATE" for r in results)
    any_warn = any(r.status in ("WARN", "IDENTICAL") for r in results)
    any_error = any(r.status == "ERROR" for r in results)

    if args.json:
        payload = {
            "results": [
                {
                    "status": r.status,
                    "name": r.name,
                    "source": source_short(r.source),
                    "local": r.local,
                    "upstream": r.upstream,
                    "expires": r.expires,
                    "detail": r.detail,
                }
                for r in results
                if not (args.short and r.status == "OK")
            ],
            "removal_candidates": [
                {"filename": c.filename, "reason": c.reason}
                for c in removal_candidates
            ],
        }
        if lifecycle_note:
            payload["lifecycle_note"] = lifecycle_note
        print(json.dumps(payload, indent=2, sort_keys=False))
    elif args.quiet:
        non_ok = [r for r in results if r.status != "OK"]
        if not non_ok:
            print(f"OK | {len(results)} checks | all up to date")
            if removal_candidates:
                print("These torrents in your directory are no longer supported and should be removed:")
                for candidate in removal_candidates:
                    print(f"REMOVE | {candidate.filename} | {candidate.reason}")
        else:
            summary_status, update_count, warn_count, waiting_count, unknown_count, error_count, identical_count = summarize_non_ok_results(non_ok)
            print(
                f"{summary_status} | {update_count} updates | {identical_count} identical | {warn_count} warnings | {waiting_count} waiting | {unknown_count} unknown | {error_count} errors"
            )
            for r in non_ok:
                local = r.local or "-"
                upstream = r.upstream or "-"
                print(
                    f"{r.status} | {r.name} | src={source_short(r.source)} | "
                    f"local={local} | upstream={upstream} | {r.detail}"
                )
            if removal_candidates:
                print("These torrents in your directory are no longer supported and should be removed:")
                for candidate in removal_candidates:
                    print(f"REMOVE | {candidate.filename} | {candidate.reason}")
    else:
        for r in results:
            if args.short and r.status == "OK":
                continue
            local = r.local or "-"
            upstream = r.upstream or "-"
            expires = r.expires or "-"
            print(
                f"{r.status:9} | {r.name:28} | src: {source_short(r.source):8} | "
                f"local: {local:24} | upstream: {upstream:24} | expires: {expires:10} | {r.detail}"
            )
        non_ok = [r for r in results if r.status != "OK"]
        if not non_ok:
            print(f"OK | {len(results)} checks | all up to date")
        else:
            summary_status, update_count, warn_count, waiting_count, unknown_count, error_count, identical_count = summarize_non_ok_results(non_ok)
            print(
                f"{summary_status} | {update_count} updates | {identical_count} identical | {warn_count} warnings | {waiting_count} waiting | {unknown_count} unknown | {error_count} errors"
            )
        if removal_candidates:
            print("These torrents in your directory are no longer supported and should be removed:")
            for candidate in removal_candidates:
                print(f"REMOVE | {candidate.filename} | {candidate.reason}")

    if lifecycle_note and not args.json:
        print(lifecycle_note)

    if args.timings and timing_summary is not None:
        # Flush stdout so the timing block (stderr) doesn't interleave mid-line
        # with buffered result rows when the two streams are merged via 2>&1.
        sys.stdout.flush()
        for line in format_timing_summary(
            timing_summary,
            top_n=max(0, args.timings_top),
            show_all=bool(args.timings_all),
            show_phases=bool(args.timings_phases),
        ):
            print(line, file=sys.stderr)

    if not args.no_log:
        _append_run_log(
            run_at=log_run_at,
            wall_s=log_wall_s,
            results=results,
            removal_candidates=len(removal_candidates),
            jobs=max(1, args.jobs),
            only_filters=only_filters,
            timing_summary=timing_summary,
        )

    if any_error:
        return 1
    return 2 if (any_update or any_warn) else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
