#!/usr/bin/env python3
"""Verify downloaded torrent payload images/installers against each project's official checksum.

Companion to torrent_freshness.py / torrent_payload_audit.py / torrent_seed_audit.py.
For each `.torrent` in the directory, finds its payload image on disk (ISO, .img.xz,
.msi, .qcow2, …) and — if the file is fully downloaded — fetches the project's
*official* published checksum and compares. Confirms a third-party-sourced download
(FossTorrents, community mirrors/repos, SF mirrors, etc.) is bit-for-bit the genuine release,
not tampered or corrupted.

Per-distro checksum sources are a small registry (resolve_* functions); a payload
with no configured source is reported SKIP, not failed. Statuses:
  OK       — file complete and its hash matches the official checksum
  MISMATCH — file complete but hash differs (do NOT trust it)  -> exit 1
  UNSAFE   — hostile/corrupt torrent, refused and always shown: path-traversal in
             info.name or a file path, a symlink or realpath-escaping payload, a
             non-regular-file payload (e.g. a directory), a non-positive declared
             length, an on-disk file larger than declared, an unparseable .torrent,
             or missing info.name
  PENDING  — payload missing or not 100% downloaded yet (can't verify)
  SKIP     — no checksum source for this distro, or a non-image payload (hidden
             from the per-item list unless --show-skips; always counted in summary)
  NOSRC    — distro recognized but the checksum couldn't be fetched/parsed

Only the OK/MISMATCH path hashes the file, so a sweep only reads the ISOs it can
actually check. Use name substrings to target one or more payloads
(e.g. `torrent_verify.py nixos truenas`).
"""

from __future__ import annotations

import argparse
import base64
import functools
import glob
import hashlib
import json
import os
import shutil
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import date as _date, timedelta as _timedelta
from pathlib import Path

import torrent_payload_audit as tpa

DEFAULT_TORRENT_DIR = "/mnt/d/Downloads/Torrents"
HTTP_TIMEOUT = 20
# Some hosts (iso.pop-os.org, SourceForge listings) 403 non-browser agents.
BROWSER_UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/134.0 Safari/537.36")


class NoChecksumSource(Exception):
    """Distro was recognized, but its official checksum couldn't be fetched/parsed."""


def http_get(url: str, *, ua: bool = False, timeout: int = HTTP_TIMEOUT) -> str:
    headers = {"User-Agent": BROWSER_UA} if ua else {}
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 (https only in practice)
        return resp.read().decode("utf-8", "replace")


def file_hash(path: Path, algo: str, on_progress=None) -> str:
    """Hash in-process. `on_progress(bytes_done)`, if given, gets the running total."""
    h = hashlib.new(algo)
    done = 0
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
            done += len(chunk)
            if on_progress:
                on_progress(done)
    return h.hexdigest()


# --- hashing on Windows drives ----------------------------------------------
# WSL2 reaches Windows drives (/mnt/c, /mnt/d) through a 9P file share that caps
# reads at ~80 MB/s here, cached or not. Letting Windows hash the file itself and
# send back only the digest was ~4.5x faster on uncached 3 GiB ISOs (2026-12-05:
# 8.0s vs 36.0s, identical digests). So files on a drvfs mount are hashed by
# powershell.exe; anything else, or any failure there, uses file_hash above.
HASH_BACKEND = "auto"            # "auto" (Windows drives -> PowerShell) | "linux"; --hasher
POWERSHELL = "powershell.exe"    # Windows PowerShell 5.1: always installed, starts in ~0.4s
WINDOWS_PROGRESS_STEP = 32 * 1024 * 1024
_WINDOWS_ALGOS = {"md5": "MD5", "sha1": "SHA1", "sha256": "SHA256", "sha384": "SHA384", "sha512": "SHA512"}

# Same .NET hashing Get-FileHash uses, but in a loop that reports progress ("P
# <bytes>") so the progress bar keeps moving, then "H <hex>" (or "E <message>" on
# error: PowerShell's own stderr arrives as unreadable CLIXML when redirected). The path and algorithm
# arrive in environment variables (forwarded by WSLENV), so no filename is ever
# spliced into PowerShell source. FileShare ReadWrite: qBittorrent may hold the file open.
_PS_HASH_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
trap { [Console]::Out.WriteLine('E ' + $_.Exception.Message); exit 1 }
$h = [Security.Cryptography.IncrementalHash]::CreateHash([Security.Cryptography.HashAlgorithmName]::new($env:TV_HASH_ALGO))
$f = [IO.File]::Open($env:TV_HASH_PATH, [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]'ReadWrite, Delete')
try {
    $buf = New-Object byte[] (4MB)
    $step = [long]$env:TV_HASH_STEP
    $total = [long]0
    $next = $step
    while (($n = $f.Read($buf, 0, $buf.Length)) -gt 0) {
        $h.AppendData($buf, 0, $n)
        $total += $n
        if ($total -ge $next) { [Console]::Out.WriteLine("P $total"); [Console]::Out.Flush(); $next += $step }
    }
} finally { $f.Dispose() }
[Console]::Out.WriteLine('H ' + [BitConverter]::ToString($h.GetHashAndReset()).Replace('-', '').ToLower())
"""
_PS_HASH_ENCODED = base64.b64encode(_PS_HASH_SCRIPT.encode("utf-16-le")).decode("ascii")


class WindowsHashUnavailable(Exception):
    """PowerShell hashing couldn't produce a digest; the caller falls back to Linux."""


def _unescape_mount(field: str) -> str:
    """/proc/mounts writes space, tab, newline and backslash as octal escapes."""
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), field)


def drvfs_mounts(mounts_file: str = "/proc/mounts") -> list[tuple[str, str]]:
    """(mount point, Windows root like 'D:\\') for each Windows drive WSL has mounted."""
    out = []
    try:
        with open(mounts_file, encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
    except OSError:
        return out
    for line in lines:
        parts = line.split()
        if len(parts) < 4:
            continue
        opts = re.split(r"[,;]", parts[3])
        if "aname=drvfs" not in opts:
            continue
        root = next((o[len("path="):] for o in opts if o.startswith("path=")), "")
        if root:
            out.append((_unescape_mount(parts[1]), _unescape_mount(root)))
    return out


def windows_path_for(path, mounts_file: str = "/proc/mounts") -> str | None:
    """The Windows path of `path` if it lives on a Windows drive, else None."""
    real = os.path.realpath(path)
    for mount, root in sorted(drvfs_mounts(mounts_file), key=lambda m: len(m[0]), reverse=True):
        if real == mount or real.startswith(mount.rstrip("/") + "/"):
            rel = real[len(mount.rstrip("/")):].lstrip("/")
            return root.rstrip("\\") + "\\" + rel.replace("/", "\\")
    return None


def windows_file_hash(path, algo: str, on_progress=None, *, mounts_file: str = "/proc/mounts",
                      powershell: str | None = None) -> str:
    """Hash `path` with PowerShell on the Windows side. Raises WindowsHashUnavailable
    on anything short of a well-formed digest, so the caller can fall back."""
    powershell = powershell or POWERSHELL
    win_algo = _WINDOWS_ALGOS.get(algo.lower())
    if win_algo is None:
        raise WindowsHashUnavailable(f"{algo} isn't supported by the PowerShell hasher")
    win_path = windows_path_for(path, mounts_file)
    if win_path is None:
        raise WindowsHashUnavailable("not on a Windows drive")
    names = "TV_HASH_PATH:TV_HASH_ALGO:TV_HASH_STEP"
    env = dict(os.environ, TV_HASH_PATH=win_path, TV_HASH_ALGO=win_algo,
               TV_HASH_STEP=str(WINDOWS_PROGRESS_STEP),
               WSLENV=":".join(x for x in (os.environ.get("WSLENV", ""), names) if x))
    try:
        proc = subprocess.Popen(
            [powershell, "-NoProfile", "-NonInteractive", "-EncodedCommand", _PS_HASH_ENCODED],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env=env, cwd=os.path.dirname(os.path.realpath(path)), text=True,
            encoding="utf-8", errors="replace",
        )
    except OSError as e:
        raise WindowsHashUnavailable(f"can't run {powershell}: {e.strerror or e}") from None
    digest = None
    ps_error = ""
    try:
        for line in proc.stdout:
            kind, _, value = line.strip().partition(" ")
            if kind == "P" and value.isdigit() and on_progress:
                on_progress(int(value))
            elif kind == "H":
                digest = value
            elif kind == "E":
                ps_error = value
        err = proc.stderr.read()
        rc = proc.wait()
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    want = hashlib.new(algo).digest_size * 2
    if rc != 0 or digest is None or not re.fullmatch(rf"[0-9a-f]{{{want}}}", digest):
        detail = ps_error or next((ln.strip() for ln in err.splitlines()
                                   if ln.strip() and not ln.startswith("#< CLIXML")), "") or f"exit {rc}, no digest"
        raise WindowsHashUnavailable(detail[:200])
    return digest


def hasher_description(directory, *, mounts_file: str = "/proc/mounts") -> str:
    """One line for the report header: which hasher this run will use for images
    in `directory`, and why. (If PowerShell then fails, hash_file still notes the
    fallback when it happens.)"""
    if HASH_BACKEND == "linux":
        return "hashing in Linux (Python hashlib; --hasher linux)"
    win = windows_path_for(directory, mounts_file)
    if win is None:
        return "hashing in Linux (Python hashlib; images aren't on a Windows drive)"
    if shutil.which(POWERSHELL) is None:
        return f"hashing in Linux (Python hashlib; {POWERSHELL} not found)"
    return f"hashing with Windows PowerShell ({POWERSHELL}; {win} is on a Windows drive)"


_fallback_noted = False


def hash_file(path, algo: str, on_progress=None) -> str:
    """Hash with PowerShell when the file is on a Windows drive (and HASH_BACKEND
    allows), else in-process. A PowerShell failure is noted once and falls back:
    it never turns into a MISMATCH by itself."""
    global _fallback_noted
    if HASH_BACKEND != "linux" and windows_path_for(path) is not None:
        try:
            return windows_file_hash(path, algo, on_progress)
        except WindowsHashUnavailable as e:
            if not _fallback_noted:
                _fallback_noted = True
                lead = "\r\033[2K" if sys.stdout.isatty() else ""
                print(f"{lead}note: Windows hashing unavailable ({e}); hashing through WSL instead",
                      file=sys.stderr)
            if on_progress:
                on_progress(0)
    return file_hash(path, algo, on_progress)


# --- per-distro resolvers -------------------------------------------------
# Each returns (expected_hex, algo, source) if the filename is its distro and the
# checksum is found; None if the filename isn't its distro; raises NoChecksumSource
# if it IS its distro but the official checksum couldn't be fetched/parsed.

def resolve_arch(name: str):
    if not re.fullmatch(r"archlinux-(\d{4}\.\d{2}\.\d{2})-x86_64\.iso", name):
        return None
    ver = name.split("-")[1]
    try:
        data = json.loads(_fetch("https://archlinux.org/releng/releases/json/"))
    except ValueError as e:
        raise NoChecksumSource(f"bad releng JSON: {e}") from e
    for rel in data.get("releases", []):
        if rel.get("version") == ver and rel.get("sha256_sum"):
            return rel["sha256_sum"], "sha256", "archlinux.org/releng"
    raise NoChecksumSource(f"version {ver} not in releng JSON")


def resolve_nixos(name: str):
    m = re.fullmatch(r"nixos-\w+-(\d+\.\d+\.\d+\.[0-9a-f]+)-x86_64-linux\.iso", name)
    if not m:
        return None
    ver = m.group(1)
    chan = ".".join(ver.split(".")[:2])
    url = f"https://releases.nixos.org/nixos/{chan}/nixos-{ver}/{name}.sha256"
    parts = _fetch(url).split()
    if parts and re.fullmatch(r"[0-9a-f]{64}", parts[0]):
        return parts[0], "sha256", url
    raise NoChecksumSource("no sha256 in .sha256 file")


def resolve_popos(name: str):
    m = re.fullmatch(r"pop-os_(\d+\.\d+)_amd64_(generic|nvidia|intel)_(\d+)\.iso", name)
    if not m:
        return None
    ver, chan, rev = m.groups()
    url = f"https://iso.pop-os.org/{ver}/amd64/{chan}/{rev}/SHA256SUMS"
    for line in _fetch(url, ua=True).splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[-1].lstrip("*") == name and re.fullmatch(r"[0-9a-f]{64}", parts[0]):
            return parts[0], "sha256", url
    raise NoChecksumSource(f"{name} not in SHA256SUMS")


def resolve_clonezilla(name: str):
    m = re.fullmatch(r"clonezilla-live-(\d+\.\d+\.\d+-\d+)-amd64\.iso", name)
    if not m:
        return None
    ver = m.group(1)
    # The SF HTML file-listing (which carries SHA1/SHA256) is anti-bot 403'd; the
    # RSS feed is the only machine-readable source and publishes MD5 only. MD5 has
    # no practical second-preimage attack, so a match still confirms the file is
    # SF's published ISO (collisions need control of both files — not our threat).
    url = ("https://sourceforge.net/projects/clonezilla/rss"
           f"?path=/clonezilla_live_stable/{ver}")
    txt = _fetch(url, ua=True)
    for item in re.finditer(r"<item>.*?</item>", txt, re.S):
        blk = item.group(0)
        if f"/{name}/download" in blk:
            mm = re.search(r'<media:hash algo="md5">([0-9a-f]{32})</media:hash>', blk)
            if mm:
                return mm.group(1), "md5", "sourceforge.net RSS (clonezilla_live_stable; MD5 only)"
            break
    raise NoChecksumSource("md5 not found in SF RSS feed")


# Per-run cache of checksum-file downloads, keyed by (url, ua). None = off (the
# default, so tests with canned http_get responses never share results); main()
# turns it on. Single-flight: when prefetch threads ask for the same file at once
# (e.g. three Mint ISOs share one sha256sum.txt), only one downloads it and the
# others wait for that result, success or NoChecksumSource alike.
_fetch_cache: dict | None = None
_fetch_cache_lock = threading.Lock()


def _fetch(url: str, *, ua: bool = False, retries: int = 3) -> str:
    cache = _fetch_cache
    if cache is None:
        return _fetch_uncached(url, ua=ua, retries=retries)
    with _fetch_cache_lock:
        entry = cache.get((url, ua))
        owner = entry is None
        if owner:
            entry = cache[(url, ua)] = {"done": threading.Event()}
    if owner:
        try:
            entry["text"] = _fetch_uncached(url, ua=ua, retries=retries)
        except NoChecksumSource as e:
            entry["error"] = e
        finally:
            entry["done"].set()
    else:
        entry["done"].wait()
    if "error" in entry:
        raise entry["error"]
    if "text" not in entry:   # the owner died on something unexpected
        raise NoChecksumSource("fetch failed")
    return entry["text"]


def _fetch_uncached(url: str, *, ua: bool = False, retries: int = 3) -> str:
    """http_get wrapper that converts network errors into NoChecksumSource (so a
    resolver that recognized its distro but couldn't reach the source is reported
    NOSRC, not silently 'not my distro'). Retries transient failures and treats an
    empty 200 as retryable — cdimage/releases.ubuntu.com DNS-round-robins to slow
    IPs that occasionally return an empty body (see torrent_freshness notes)."""
    last: Exception = NoChecksumSource("no attempt made")
    for _ in range(retries):
        try:
            txt = http_get(url, ua=ua)
        except (urllib.error.URLError, OSError) as e:
            last = e
            continue
        if txt.strip():
            return txt
        last = NoChecksumSource("empty 200 response (retryable)")
    raise NoChecksumSource(str(last)) if not isinstance(last, NoChecksumSource) else last


def _hash_bsd(text: str, filename: str, algo: str = "SHA256") -> str | None:
    """Parse a BSD/tagged line: `SHA256 (file) = hex`."""
    m = re.search(rf"{algo} \({re.escape(filename)}\) = ([0-9a-fA-F]+)", text)
    return m.group(1).lower() if m else None


def _hash_gnu(text: str, filename: str, length: int = 0) -> str | None:
    """Parse a GNU coreutils line: `hex  filename` (or `hex *filename`). If `length`
    is given, also require the hash to be exactly that many hex chars (lets a
    multi-algo file like Qubes' DIGESTS be filtered to one algorithm by length)."""
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 2 or parts[-1].lstrip("*") != filename:
            continue
        h = parts[0]
        if re.fullmatch(r"[0-9a-fA-F]+", h) and (length == 0 or len(h) == length):
            return h.lower()
    return None


def resolve_almalinux(name: str):
    m = re.fullmatch(r"AlmaLinux-(\d+)\.\d+-(x86_64|aarch64)-(?:boot|dvd|minimal)\.iso", name)
    if not m:
        return None
    major, arch = m.groups()
    url = f"https://repo.almalinux.org/almalinux/{major}/isos/{arch}/CHECKSUM"
    h = _hash_bsd(_fetch(url), name)
    if h:
        return h, "sha256", url
    raise NoChecksumSource(f"{name} not in CHECKSUM")


def resolve_rocky(name: str):
    # Since 9.9/10.3 (2026-11) the ISOs carry a build stamp, e.g.
    # Rocky-9.9-20261112.0-x86_64-dvd.iso; CHECKSUM lists that name too.
    m = re.fullmatch(r"Rocky-(\d+)\.\d+(?:-\d{8}\.\d+)?-(x86_64|aarch64)-\w+\.iso", name)
    if not m:
        return None
    major, arch = m.groups()
    url = f"https://download.rockylinux.org/pub/rocky/{major}/isos/{arch}/CHECKSUM"
    h = _hash_bsd(_fetch(url), name)
    if h:
        return h, "sha256", url
    raise NoChecksumSource(f"{name} not in CHECKSUM")


def resolve_fedora(name: str):
    # Workstation/KDE live images, and Server dvd/netinst — the CHECKSUM filename is
    # NOT the ISO name (e.g. Fedora-Workstation-44-1.7-x86_64-CHECKSUM), and the KDE
    # edition dir is /KDE/ while the ISO is Fedora-KDE-Desktop-Live-...
    m = re.fullmatch(r"Fedora-(Workstation|KDE)-(?:Desktop-)?Live-(\d+)-([\d.]+)\.(x86_64|aarch64)\.iso", name)
    if m:
        edition, ver, rel, arch = m.groups()
        checksum = f"Fedora-{edition}-{ver}-{rel}-{arch}-CHECKSUM"
        edir = edition
    else:
        ms = re.fullmatch(r"Fedora-Server-(?:dvd|netinst)-(x86_64|aarch64)-(\d+)-([\d.]+)\.iso", name)
        if not ms:
            return None
        arch, ver, rel = ms.groups()
        checksum = f"Fedora-Server-{ver}-{rel}-{arch}-CHECKSUM"
        edir = "Server"
    url = f"https://download.fedoraproject.org/pub/fedora/linux/releases/{ver}/{edir}/{arch}/iso/{checksum}"
    h = _hash_bsd(_fetch(url), name)
    if h:
        return h, "sha256", url
    raise NoChecksumSource(f"{name} not in {checksum}")


def resolve_mageia(name: str):
    m = re.fullmatch(r"Mageia-(\d+)-(x86_64|i586|aarch64)\.iso", name)
    if not m:
        return None
    ver, arch = m.groups()
    url = f"https://mirrors.kernel.org/mageia/iso/{ver}/Mageia-{ver}-{arch}/{name}.sha512"
    h = _hash_gnu(_fetch(url), name)
    if h:
        return h, "sha512", url
    raise NoChecksumSource(f"{name}.sha512 not found")


def resolve_qubes(name: str):
    if not re.fullmatch(r"Qubes-R[\d.]+-x86_64\.iso", name):
        return None
    url = f"https://ftp.qubes-os.org/iso/{name}.DIGESTS"
    # DIGESTS lists md5/sha1/sha256/sha512 with no algo label — pick the 64-hex (sha256) line.
    h = _hash_gnu(_fetch(url), name, length=64)
    if h:
        return h, "sha256", url
    raise NoChecksumSource("sha256 not in DIGESTS")


def _hash_bare(text: str) -> str | None:
    """Parse a file whose entire content is just the hash (no filename) — TrueNAS."""
    tok = text.strip().split()
    if tok and re.fullmatch(r"[0-9a-fA-F]{64}", tok[0]):
        return tok[0].lower()
    return None


def resolve_manjaro(name: str):
    m = re.fullmatch(r"manjaro-(gnome|kde|xfce)-([\d.]+)-\d+-linux\d+\.iso", name)
    if not m:
        return None
    edition, ver = m.groups()
    url = f"https://download.manjaro.org/{edition}/{ver}/{name}.sha256"
    h = _hash_gnu(_fetch(url), name)
    if h:
        return h, "sha256", url
    raise NoChecksumSource(f"{name}.sha256 not found")


def resolve_cachyos(name: str):
    m = re.fullmatch(r"cachyos-desktop-linux-(\d{6})\.iso", name)
    if not m:
        return None
    ver = m.group(1)
    url = f"https://cdn77.cachyos.org/ISO/desktop/{ver}/{name}.sha256"
    h = _hash_gnu(_fetch(url), name)
    if h:
        return h, "sha256", url
    raise NoChecksumSource(f"{name}.sha256 not found")


def resolve_endeavouros(name: str):
    if not re.fullmatch(r"EndeavourOS_[\w.-]+\.iso", name):
        return None
    base = f"https://mirror.alpix.eu/endeavouros/iso/{name}"
    # EndeavourOS has flip-flopped between the long-standing ".sha512sum" naming
    # and a bare ".sha512" (used for the Titan/Titan-Neo 2026 releases before
    # Titan-Nova reverted to ".sha512sum") — try both rather than hardcode one.
    last: Exception = NoChecksumSource(f"{name}.sha512(sum) not found")
    for suffix in (".sha512sum", ".sha512"):
        url = base + suffix
        try:
            text = _fetch(url)
        except NoChecksumSource as e:
            last = e
            continue
        h = _hash_gnu(text, name)
        if h:
            return h, "sha512", url
    raise NoChecksumSource(str(last))


def resolve_solus(name: str):
    m = re.fullmatch(r"Solus-\w+-Release-(\d{4}-\d{2}-\d{2})\.iso", name)
    if not m:
        return None
    date = m.group(1)
    url = f"https://downloads.getsol.us/isos/{date}/{name}.sha256sum"
    h = _hash_gnu(_fetch(url), name)
    if h:
        return h, "sha256", url
    raise NoChecksumSource(f"{name}.sha256sum not found")


def resolve_kaos(name: str):
    m = re.fullmatch(r"KaOS-(\d{4}\.\d{2})-x86_64\.iso", name)
    if not m:
        return None
    ver = m.group(1)
    # KaOS publishes the hash inline on the download page, not as a separate
    # checksum file: `SHA256SUM KaOS <ver> </span> <span ...>64-hex</span>`.
    # ua=True: the host 403s urllib's default "Python-urllib/x.y" UA specifically
    # (confirmed: bare/no UA and curl's UA both pass fine, only the script UA is
    # blocked) — a browser UA is required, unlike most other resolvers.
    url = "https://kaosx.us/download/"
    txt = _fetch(url, ua=True)
    mm = re.search(
        rf"SHA256SUM KaOS {re.escape(ver)}\s*</span>\s*<span[^>]*>\s*([0-9a-fA-F]{{64}})",
        txt,
    )
    if mm:
        return mm.group(1).lower(), "sha256", url
    raise NoChecksumSource(f"SHA256SUM for KaOS {ver} not found on page")


def resolve_zorin(name: str):
    m = re.fullmatch(r"Zorin-OS-([\d.]+)-(\w+)-64-bit\.iso", name)
    if not m:
        return None
    ver, edition = m.groups()
    # Zorin publishes hashes only in a help-page table, labelled by product name.
    label = f"Zorin OS {ver} {edition} 64-bit"
    url = "https://help.zorin.com/docs/getting-started/check-the-integrity-of-your-copy-of-zorin-os/"
    txt = _fetch(url, ua=True)  # bare UA gets a 404 page full of unrelated hex
    # On the page the hash follows the label inside `:</strong> <code>…</code>`.
    mm = re.search(rf"{re.escape(label)}\s*:?\s*(?:</strong>)?\s*(?:<code>)?\s*([0-9a-fA-F]{{64}})", txt)
    if mm:
        return mm.group(1).lower(), "sha256", url
    raise NoChecksumSource(f"label {label!r} not found on page")


def resolve_alpine(name: str):
    m = re.fullmatch(r"alpine-\w+-(\d+\.\d+)\.\d+-(x86_64|aarch64)\.iso", name)
    if not m:
        return None
    minor, arch = m.groups()
    url = f"https://dl-cdn.alpinelinux.org/alpine/v{minor}/releases/{arch}/{name}.sha256"
    h = _hash_gnu(_fetch(url), name)
    if h:
        return h, "sha256", url
    raise NoChecksumSource(f"{name}.sha256 not found")


def resolve_antix(name: str):
    m = re.fullmatch(r"antiX-(\d+(?:\.\d+)?)[._].*\.iso", name)
    if not m:
        return None
    ver = m.group(1)
    # NB: a browser UA trips SourceForge's Cloudflare ("Just a moment…", 403); a
    # plain/non-browser UA is allowed through to the file. So fetch with ua=False.
    url = f"https://sourceforge.net/projects/antix-linux/files/Final/antiX-{ver}/{name}.sha256/download"
    h = _hash_gnu(_fetch(url), name)
    if h:
        return h, "sha256", url
    raise NoChecksumSource(f"{name}.sha256 not found")


def resolve_mx(name: str):
    m = re.fullmatch(r"MX-[\d.]+_(KDE|Xfce_ahs|Xfce|fluxbox)_x64\.iso", name)
    if not m:
        return None
    desktop = {"KDE": "KDE", "Xfce": "Xfce", "Xfce_ahs": "Xfce", "fluxbox": "Fluxbox"}[m.group(1)]
    # ua=False: a browser UA trips SF's Cloudflare; a plain UA reaches the file.
    url = f"https://sourceforge.net/projects/mx-linux/files/Final/{desktop}/{name}.sha256/download"
    h = _hash_gnu(_fetch(url), name)
    if h:
        return h, "sha256", url
    raise NoChecksumSource(f"{name}.sha256 not found")


def resolve_slackware(name: str):
    m = re.fullmatch(r"slackware64-([\d.]+)-install-dvd\.iso", name)
    if not m:
        return None
    ver = m.group(1)
    # Slackware publishes only MD5 for the ISO (no sha256/512 anywhere official).
    url = f"https://mirrors.slackware.com/slackware/slackware-iso/slackware64-{ver}-iso/{name}.md5"
    h = _hash_gnu(_fetch(url), name)
    if h:
        return h, "md5", url
    raise NoChecksumSource(f"{name}.md5 not found")


def resolve_freebsd(name: str):
    m = re.fullmatch(r"FreeBSD-([\d.]+)-RELEASE-(amd64|arm64|i386)-\w+\.iso", name)
    if not m:
        return None
    ver, arch = m.groups()
    url = (f"https://download.freebsd.org/releases/{arch}/{arch}/ISO-IMAGES/{ver}/"
           f"CHECKSUM.SHA256-FreeBSD-{ver}-RELEASE-{arch}")
    h = _hash_bsd(_fetch(url), name)
    if h:
        return h, "sha256", url
    raise NoChecksumSource(f"{name} not in CHECKSUM")


def resolve_netbsd(name: str):
    m = re.fullmatch(r"NetBSD-([\d.]+)-(amd64|aarch64|i386)(?:\.iso|-install\.img\.gz|-dvd\.iso)", name)
    if not m:
        return None
    ver = m.group(1)
    # cdn.netbsd.org (Fastly) has had full outages (not just slow); ftp.netbsd.org
    # is a separate direct mirror serving the same file, tried as a fallback.
    urls = (
        f"https://cdn.netbsd.org/pub/NetBSD/NetBSD-{ver}/images/SHA512",
        f"https://ftp.netbsd.org/pub/NetBSD/NetBSD-{ver}/images/SHA512",
    )
    last: NoChecksumSource | None = None
    for url in urls:
        try:
            h = _hash_bsd(_fetch(url), name, algo="SHA512")
        except NoChecksumSource as e:
            last = e
            continue
        if h:
            return h, "sha512", url
        last = NoChecksumSource(f"{name} not in SHA512")
    raise last


def resolve_haiku(name: str):
    m = re.fullmatch(r"haiku-(r\d+beta\d+)-.*\.iso", name)
    if not m:
        return None
    rel = m.group(1)
    url = f"https://mirror.aarnet.edu.au/pub/haiku/{rel}/{name}.sha256"
    h = _hash_bsd(_fetch(url), name)
    if h:
        return h, "sha256", url
    raise NoChecksumSource(f"{name}.sha256 not found")


def resolve_systemrescue(name: str):
    m = re.fullmatch(r"systemrescue-([\d.]+)-(amd64|i686)\.iso", name)
    if not m:
        return None
    ver = m.group(1)
    url = f"https://fastly-cdn.system-rescue.org/releases/{ver}/{name}.sha256"
    h = _hash_gnu(_fetch(url), name)  # `hash *file`
    if h:
        return h, "sha256", url
    raise NoChecksumSource(f"{name}.sha256 not found")


def resolve_rescuezilla(name: str):
    m = re.fullmatch(r"rescuezilla-([\d.]+)-64bit\.\w+\.iso", name)
    if not m:
        return None
    ver = m.group(1)
    url = f"https://github.com/rescuezilla/rescuezilla/releases/download/{ver}/SHA256SUM"
    h = _hash_gnu(_fetch(url), name)
    if h:
        return h, "sha256", url
    raise NoChecksumSource(f"{name} not in SHA256SUM")


def resolve_proxmox(name: str):
    if not re.fullmatch(r"proxmox-[\w-]+_[\d.-]+\.iso", name):
        return None
    url = f"https://enterprise.proxmox.com/iso/{name}.sha256"
    h = _hash_gnu(_fetch(url), name)
    if h:
        return h, "sha256", url
    raise NoChecksumSource(f"{name}.sha256 not found")


# TrueNAS puts a train codename in the download path; map known trains here.
TRUENAS_CODENAMES = {"25.10": "Goldeye"}


def resolve_truenas(name: str):
    m = re.fullmatch(r"TrueNAS-SCALE-((\d+\.\d+)\.[\d.]+)\.iso", name)
    if not m:
        return None
    full, train = m.groups()
    codename = TRUENAS_CODENAMES.get(train)
    if not codename:
        raise NoChecksumSource(f"unknown TrueNAS train codename for {train}")
    url = f"https://download.sys.truenas.net/TrueNAS-SCALE-{codename}/{full}/{name}.sha256"
    h = _hash_bare(_fetch(url))  # the .sha256 contains only the hash, no filename
    if h:
        return h, "sha256", url
    raise NoChecksumSource("no bare hash in .sha256")


# RasPiOS variant -> mirror repo segment.
RASPIOS_REPO = {None: "raspios_arm64", "-full": "raspios_full_arm64", "-lite": "raspios_lite_arm64"}


def resolve_raspios(name: str):
    m = re.fullmatch(r"(\d{4}-\d{2}-\d{2})-raspios-\w+-arm64(-full|-lite)?\.img\.xz", name)
    if not m:
        return None
    file_date, variant = m.groups()
    repo = RASPIOS_REPO[variant]
    # RPi occasionally publishes images a day before creating the release directory,
    # so try file_date first, then file_date+1 as the directory name.
    dir_dates = [file_date]
    try:
        next_day = (_date.fromisoformat(file_date) + _timedelta(days=1)).isoformat()
        dir_dates.append(next_day)
    except ValueError:
        pass
    last_exc: Exception = NoChecksumSource(f"{name}.sha256 not found")
    for dir_date in dir_dates:
        url = f"https://downloads.raspberrypi.com/{repo}/images/{repo}-{dir_date}/{name}.sha256"
        try:
            h = _hash_gnu(_fetch(url), name)
        except NoChecksumSource as e:
            last_exc = e
            continue
        if h:
            return h, "sha256", url
    raise last_exc


def resolve_libreoffice(name: str):
    m = re.fullmatch(r"LibreOffice_([\d.]+)_Win_x86-64\.msi", name)
    if not m:
        return None
    ver = m.group(1)
    url = f"https://download.documentfoundation.org/libreoffice/stable/{ver}/win/x86_64/{name}.sha256"
    h = _hash_gnu(_fetch(url), name)
    if h:
        return h, "sha256", url
    raise NoChecksumSource(f"{name}.sha256 not found")


def resolve_9front(name: str):
    if not re.fullmatch(r"9front-\d+\.\w+\.iso\.gz", name):
        return None
    # 9front publishes no static checksum file; the sha256 lives in the dated release
    # announcement HTML. The release-feed RSS lists the dated pages — fetch the newest
    # few and find the `<sha256>  <name>` line. Brittle by nature, but routed through
    # _fetch (retry/empty-200) like the rest; a transient hiccup on one page skips to
    # the next rather than aborting the whole resolver.
    rels = sorted(set(re.findall(r"/releases/(\d{4}/\d{2}/\d{2}/\d+)/",
                                 _fetch("https://9front.org/releases/index.rss"))), reverse=True)
    if not rels:
        raise NoChecksumSource("no dated releases in feed")
    fetched_any = False
    for rel in rels[:6]:
        try:
            page = _fetch(f"https://9front.org/releases/{rel}/")
        except NoChecksumSource:
            continue  # transient page failure — try the next release page
        fetched_any = True
        mm = re.search(rf"([0-9a-fA-F]{{64}})\s+{re.escape(name)}", page)
        if mm:
            return mm.group(1).lower(), "sha256", f"9front.org/releases/{rel}/ (announcement HTML)"
    # Distinguish "looked and it's absent" from "couldn't look" — matches the NOSRC
    # detail standard elsewhere (we only land here as NOSRC either way).
    raise NoChecksumSource("sha256 not in fetched release announcements" if fetched_any
                           else "release announcements unreachable")


def resolve_debian(name: str):
    m = re.fullmatch(r"debian-([\d.]+)-(amd64|arm64)-(DVD-\d+|netinst)\.iso", name)
    if not m:
        return None
    ver, arch, kind = m.groups()
    medium = "iso-dvd" if "DVD" in kind else "iso-cd"
    url = f"https://cdimage.debian.org/cdimage/release/{ver}/{arch}/{medium}/SHA256SUMS"
    h = _hash_gnu(_fetch(url), name)
    if h:
        return h, "sha256", url
    raise NoChecksumSource(f"{name} not in SHA256SUMS")


def resolve_ubuntu(name: str):
    m = re.fullmatch(r"ubuntu-([\d.]+)-(?:desktop|live-server)-amd64\.iso", name)
    if not m:
        return None
    ver = m.group(1)
    url = f"https://releases.ubuntu.com/{ver}/SHA256SUMS"
    h = _hash_gnu(_fetch(url), name)
    if h:
        return h, "sha256", url
    raise NoChecksumSource(f"{name} not in SHA256SUMS")


def resolve_ubuntu_flavor(name: str):
    m = re.fullmatch(r"(kubuntu|xubuntu|lubuntu|ubuntu-budgie|ubuntustudio)-([\d.]+)-desktop-amd64\.iso", name)
    if not m:
        return None
    flavor, ver = m.groups()
    url = f"https://cdimage.ubuntu.com/{flavor}/releases/{ver}/release/SHA256SUMS"
    h = _hash_gnu(_fetch(url), name)
    if h:
        return h, "sha256", url
    raise NoChecksumSource(f"{name} not in SHA256SUMS")


def resolve_mint(name: str):
    m = re.fullmatch(r"linuxmint-([\d.]+)-\w+-64bit\.iso", name)
    if not m:
        return None
    ver = m.group(1)
    url = f"https://mirrors.edge.kernel.org/linuxmint/stable/{ver}/sha256sum.txt"
    h = _hash_gnu(_fetch(url), name)
    if h:
        return h, "sha256", url
    raise NoChecksumSource(f"{name} not in sha256sum.txt")


def resolve_lmde(name: str):
    if not re.fullmatch(r"lmde-\d+-\w+-64bit\.iso", name):
        return None
    url = "https://mirrors.edge.kernel.org/linuxmint/debian/sha256sum.txt"
    h = _hash_gnu(_fetch(url), name)
    if h:
        return h, "sha256", url
    raise NoChecksumSource(f"{name} not in sha256sum.txt")


def resolve_kali(name: str):
    m = re.fullmatch(r"kali-linux-([\d.]+)-\w+-amd64\.iso", name)
    if not m:
        return None
    ver = m.group(1)
    url = f"https://cdimage.kali.org/kali-{ver}/SHA256SUMS"
    h = _hash_gnu(_fetch(url), name)
    if h:
        return h, "sha256", url
    raise NoChecksumSource(f"{name} not in SHA256SUMS")


def resolve_parrot(name: str):
    m = re.fullmatch(r"Parrot-\w+-([\d.]+)_amd64\.iso", name)
    if not m:
        return None
    ver = m.group(1)
    # signed-hashes.txt is a PGP-clearsigned doc with md5/sha256/sha512 lines per
    # file; pick the 64-hex (sha256) line for our filename.
    url = f"https://deb.parrot.sh/parrot/iso/{ver}/signed-hashes.txt"
    h = _hash_gnu(_fetch(url), name, length=64)
    if h:
        return h, "sha256", url
    raise NoChecksumSource(f"{name} sha256 not in signed-hashes.txt")


def resolve_neon(name: str):
    # KDE renamed images/desktop/ -> images/desk/ (neon-user-desktop-* ->
    # neon-user-desk-*) by 2026-10-16; the desktop spelling is kept for payloads
    # downloaded before then (the old path 404s, but the dated dir may linger).
    m = re.fullmatch(r"neon-(user)-(desk(?:top)?)-(\d+-\d+)\.iso", name)
    if m:
        edition, variant, stamp = m.groups()
        url = (
            f"https://files.kde.org/neon/images/{variant}/{edition}/{stamp}/"
            f"neon-{edition}-{variant}-{stamp}.sha256sum"
        )
    else:
        m = re.fullmatch(r"neon-(\w+)-(\d+-\d+)\.iso", name)
        if not m:
            return None
        edition, stamp = m.groups()
        url = f"https://files.kde.org/neon/images/{edition}/current/neon-{edition}-{stamp}.sha256sum"
    h = _hash_gnu(_fetch(url), name)
    if h:
        return h, "sha256", url
    raise NoChecksumSource(f"{name} not in .sha256sum")


RESOLVERS = (
    resolve_arch, resolve_nixos, resolve_popos, resolve_clonezilla,
    resolve_almalinux, resolve_rocky, resolve_fedora, resolve_mageia, resolve_qubes,
    resolve_manjaro, resolve_cachyos, resolve_endeavouros, resolve_solus, resolve_kaos, resolve_zorin, resolve_alpine,
    resolve_antix, resolve_mx, resolve_slackware, resolve_freebsd, resolve_netbsd,
    resolve_haiku, resolve_systemrescue, resolve_rescuezilla, resolve_proxmox,
    resolve_truenas, resolve_raspios, resolve_libreoffice, resolve_9front,
    resolve_debian, resolve_ubuntu, resolve_ubuntu_flavor, resolve_mint, resolve_lmde,
    resolve_kali, resolve_parrot, resolve_neon,
)


def official_checksum(name: str):
    """(expected_hex, algo, source) if a resolver has a source, else None.
    Raises NoChecksumSource if the distro is recognized but the fetch failed."""
    for resolver in RESOLVERS:
        result = resolver(name)
        if result is not None:
            return result
    return None


def _default_hasher(path: Path, algo: str, name: str) -> str:
    return hash_file(path, algo)


def read_torrents(paths: list[str]) -> dict[str, bytes]:
    """Read every .torrent once, READ_WORKERS at a time. The torrent dir is on a
    Windows drive, where each open through WSL's file share costs milliseconds, so
    reading in parallel turns a ~1s serial pass into a fraction of that. A file
    that can't be read is left out; the per-torrent code reads it again itself and
    reports the error exactly as before."""
    def read(p: str):
        try:
            return p, Path(p).read_bytes()
        except OSError:
            return p, None
    with ThreadPoolExecutor(max_workers=tpa.READ_WORKERS) as pool:
        return {p: data for p, data in pool.map(read, paths) if data is not None}


@functools.lru_cache(maxsize=1024)
def _decode_cached(data: bytes):
    return tpa.bdecode(data)


def _decode_torrent(torrent_path: str, data: bytes | None):
    """bdecode a .torrent. Bytes from read_torrents are decoded once and reused by
    the filter, the % pre-pass and verify_torrent; callers only read the result."""
    if data is None:
        return tpa.bdecode(Path(torrent_path).read_bytes())
    return _decode_cached(data)


def payload_name(torrent_path: str, data: bytes | None = None) -> str | None:
    """Cheap peek at a torrent's payload name (no hashing) — used to apply the
    name filter before deciding whether to hash anything. `data`: the file's
    bytes if already read (read_torrents), else it's read here."""
    try:
        meta, _ = _decode_torrent(torrent_path, data)
    except (ValueError, OSError, IndexError, KeyError, TypeError):
        return None
    info = meta.get(b"info") if isinstance(meta, dict) else None
    if isinstance(info, dict) and isinstance(info.get(b"name"), bytes):
        return info[b"name"].decode("utf-8", "replace")
    return None


def matches_any_filter(name: str, filters: list[str]) -> bool:
    if not filters:
        return True
    name_l = name.lower()
    return any(f.lower() in name_l for f in filters)


# Filename suffixes we treat as a verifiable disk image / installer.
IMAGE_EXTS = (".iso", ".img", ".img.xz", ".img.gz", ".iso.gz", ".raw.xz", ".msi", ".qcow2")

# Algorithms that confirm "this is the published file" but are not collision-resistant.
# A match still rules out corruption and casual tampering, but flag it so an OK on a
# weak hash is never mistaken for a modern cryptographic guarantee.
WEAK_ALGOS = {"md5", "sha1"}

# Rescuezilla names its variants by Ubuntu base *codename* (e.g. ...64bit.resolute),
# not a version — annotate the display so you don't have to recall the mapping. Verify
# is offline/dependency-free (no meta-release feed), so this is a small hardcoded table;
# add a line per new Ubuntu release. Unknown codenames just get no annotation.
UBUNTU_CODENAMES = {
    "jammy": "22.04", "noble": "24.04", "oracular": "24.10",
    "plucky": "25.04", "questing": "25.10", "resolute": "26.04",
    "stonking": "26.10",
}


def ubuntu_base_note(name: str) -> str:
    """'Ubuntu <ver> base' for a Rescuezilla payload (mapped from its codename), else ''."""
    m = re.match(r"rescuezilla-.*-64bit\.([a-z0-9]+)\.iso$", name)
    if not m:
        return ""
    ver = UBUNTU_CODENAMES.get(m.group(1))
    return f"Ubuntu {ver} base" if ver else ""


def _is_image(filename: str) -> bool:
    return filename.lower().endswith(IMAGE_EXTS)


def _image_targets(info: dict, name: str, base: Path):
    """Yield (image_filename, on_disk_path, length) for each verifiable image in a
    torrent. Single-file → one target if the name has an image/installer suffix;
    multi-file → every image file it bundles (e.g. AlmaLinux ships boot+dvd+minimal
    in one torrent). Non-image payloads (modarchive music, videos, single-file
    docs/zips) yield nothing → reported "no disk image in payload", symmetrically."""
    # Real clients (qBittorrent/libtorrent) sanitize a `/` in info.name by
    # stripping it outright rather than nesting a subdirectory for it —
    # confirmed empirically against Haiku's own "Haiku R1/beta6 (x86_64)"
    # torrent, laid out on disk as the single flattened directory
    # "Haiku R1beta6 (x86_64)", not "Haiku R1/beta6 (x86_64)/". Applies to
    # both the single-file name and the multi-file root directory name.
    if isinstance(info.get(b"length"), int):
        on_disk_name = name.replace("/", "")
        if _is_image(name):
            yield name, base / on_disk_name, info[b"length"]
        return
    if isinstance(info.get(b"files"), list):
        dir_name = name.replace("/", "")
        for f in info[b"files"]:
            if not (isinstance(f, dict) and isinstance(f.get(b"length"), int)
                    and isinstance(f.get(b"path"), list)):
                continue
            parts = [p.decode("utf-8", "replace") for p in f[b"path"] if isinstance(p, bytes)]
            if parts and _is_image(parts[-1]):
                yield parts[-1], base.joinpath(dir_name, *parts), f[b"length"]


def _resolves_outside(path: Path, root: Path) -> str | None:
    """Reason string if `path` is a symlink or its real location escapes `root`
    (so hashing it could read a file outside the torrent dir); None if safe.

    Metadata path-traversal is already refused upstream via is_unsafe_name /
    unsafe_files_path. This covers the remaining vector Codex flagged: a
    safe-looking payload name that is itself a symlink to elsewhere. Mirrors
    torrent_payload_audit's symlink refusal, and the realpath/commonpath check
    also catches an escaping symlink anywhere in a multi-file path chain.
    """
    try:
        if path.is_symlink():
            return "payload is a symlink — refusing"
        real = os.path.realpath(path)
        root_real = os.path.realpath(root)
        if os.path.commonpath([real, root_real]) != root_real:
            return "payload resolves outside the torrent dir — refusing"
    except (OSError, ValueError) as e:
        return f"unresolvable payload path ({e}) — refusing"
    return None


def verify_torrent(torrent_path: str, hasher=_default_hasher, data: bytes | None = None,
                   checksum=None):
    """Return a list of (name, status, detail) rows for a torrent — usually one, but
    a multi-file torrent can bundle several images, so each present-on-disk image is
    verified. Hashes a file only on the OK/MISMATCH path. `hasher(path, algo, name)`
    is injectable so the CLI can show a spinner while it runs. `data`: the .torrent's
    bytes if already read (read_torrents). `checksum(img_name)`: how to look up the
    official checksum (default official_checksum; the CLI passes its prefetcher)."""
    try:
        meta, _ = _decode_torrent(torrent_path, data)
    except (ValueError, OSError, IndexError, KeyError, TypeError) as e:
        return [(Path(torrent_path).name, "UNSAFE", f"unparseable torrent: {e}")]
    info = meta.get(b"info") if isinstance(meta, dict) else None
    if not isinstance(info, dict) or not isinstance(info.get(b"name"), bytes):
        return [(Path(torrent_path).name, "UNSAFE", "no info.name in torrent")]
    name = info[b"name"].decode("utf-8", "replace")
    # Refuse path-traversal before building any filesystem path: a hostile .torrent
    # with `..`/separators in info.name or a multi-file path segment could otherwise
    # make us stat/hash a file outside the torrent dir. Reuse the payload-audit guards.
    # These are reported UNSAFE (shown), not SKIP (hidden) — a hostile/corrupt torrent
    # must be surfaced, not silently folded into the skipped count.
    if tpa.is_unsafe_name(name):
        return [(name or Path(torrent_path).name, "UNSAFE", "unsafe torrent name — refusing (path traversal?)")]
    multi = b"files" in info
    if multi:
        offender = tpa.unsafe_files_path(info.get(b"files"))
        if offender is not None:
            return [(name, "UNSAFE", f"unsafe path segment {offender!r} in info.files — refusing")]

    base = Path(torrent_path).parent
    targets = list(_image_targets(info, name, base))
    if not targets:
        return [(name, "SKIP", "no disk image in payload")]

    rows = []
    present_any = False
    for img_name, path, length in targets:
        # Check is_symlink() BEFORE exists(): exists() follows the link, so a dangling
        # symlink would otherwise read as PENDING (missing) instead of being refused.
        # Any payload symlink — live or dangling — is UNSAFE.
        if path.is_symlink():
            rows.append((img_name, "UNSAFE", "payload is a symlink — refusing"))
            present_any = True
            continue
        if not path.exists():
            # Single-file: the one payload simply isn't downloaded yet. Multi-file:
            # qBittorrent selective-download legitimately omits images, so don't
            # nag per-absent-image — fall through and report PENDING only if the
            # whole torrent has nothing on disk.
            if not multi:
                rows.append((img_name, "PENDING", "payload not downloaded"))
            continue
        present_any = True
        unsafe = _resolves_outside(path, base)  # realpath-escape via a parent symlink
        if unsafe:
            rows.append((img_name, "UNSAFE", unsafe))
            continue
        if not path.is_file():
            # A directory (or fifo/device) sharing the payload name would otherwise reach
            # open() — IsADirectoryError — if its stat size happened to match info.length.
            # Refuse anything that isn't a regular file before the size checks.
            rows.append((img_name, "UNSAFE", "payload is not a regular file — refusing"))
            continue
        if length <= 0:
            # Corrupt/hostile metadata: a 0/negative declared length would divide-by-zero
            # in the incomplete-% below and can't be a real image. Refuse defensively.
            rows.append((img_name, "UNSAFE", "non-positive declared length in metadata — refusing"))
            continue
        have = path.stat().st_size
        if have > length:
            # A complete download is *exactly* info.length; a bigger file means appended
            # data or a different file sharing the name — not a download-in-progress, and
            # as suspect as a traversal. Refuse rather than file it under PENDING.
            rows.append((img_name, "UNSAFE",
                         f"on-disk file larger than declared ({have:,} > {length:,} B) — not the published image"))
            continue
        if have < length:
            rows.append((img_name, "PENDING", f"incomplete ({have / length * 100:.0f}% of {length:,} B)"))
            continue
        try:
            src = (checksum or official_checksum)(img_name)
        except NoChecksumSource as e:
            rows.append((img_name, "NOSRC", f"checksum source unavailable: {e}"))
            continue
        if src is None:
            rows.append((img_name, "SKIP", "no checksum source configured"))
            continue
        expected, algo, source = src
        actual = hasher(path, algo, img_name)
        if actual.lower() == expected.lower():
            # MD5/SHA1 still confirm the published file (no practical 2nd-preimage),
            # but say so plainly — an OK on a weak hash must not read like SHA256.
            note = "  [weak hash: detects corruption, not tampering]" if algo in WEAK_ALGOS else ""
            rows.append((img_name, "OK", f"{algo} matches official ({source}){note}"))
        else:
            rows.append((img_name, "MISMATCH", f"{algo} {actual} != official {expected}"))

    if multi and not present_any:
        return [(name, "PENDING", "no image downloaded")]
    return rows


# status -> (style key, glyph) for the pretty output.
_STATUS_STYLE = {
    "OK": ("ok", "✓"),
    "MISMATCH": ("bad", "✗"),
    "UNSAFE": ("bad", "⛔"),
    "PENDING": ("warn", "…"),
    "NOSRC": ("warn", "⚠"),
    "SKIP": ("dim", "·"),
}


def _yaml_quote(s: str) -> str:
    """Double-quote a scalar for YAML. Uses json.dumps: a JSON string is a valid YAML
    double-quoted scalar, and it escapes newlines/tabs/control chars too — so a hostile
    torrent name with a '\\n' can't break out into a multiline scalar. (stdlib has no
    YAML writer and these tools are dependency-free, so we emit by hand.)"""
    return json.dumps(s)


def emit_yaml(rows, torrents: int, counts: dict) -> str:
    """Render results as a YAML document: a summary mapping + a `results` block
    sequence (every row, including SKIP — machine output should be complete).
    A row may carry a 4th item, the image's size in bytes, emitted as size_bytes."""
    out = [f"torrents: {torrents}", f"images: {sum(counts.values())}", "summary:"]
    for s in ("OK", "MISMATCH", "UNSAFE", "PENDING", "NOSRC", "SKIP"):
        out.append(f"  {s.lower()}: {counts.get(s, 0)}")
    if not rows:
        out.append("results: []")
        return "\n".join(out)
    out.append("results:")
    for name, status, detail, *rest in rows:
        out.append(f"  - name: {_yaml_quote(name)}")
        out.append(f"    status: {status}")
        out.append(f"    detail: {_yaml_quote(detail)}")
        if rest and rest[0] is not None:
            out.append(f"    size_bytes: {int(rest[0])}")
    return "\n".join(out)


def _styles(use_color: bool) -> dict:
    raw = {"ok": "\033[32m", "bad": "\033[31m", "warn": "\033[33m",
           "dim": "\033[2m", "bold": "\033[1m", "bright": "\033[97m", "reset": "\033[0m"}
    return raw if use_color else dict.fromkeys(raw, "")


def _ready_images(t: str, data: bytes | None) -> list[tuple[str, int]]:
    """(image name, length) for each image of torrent `t` that verify_torrent will
    look up and hash: present, complete, and not refused as unsafe."""
    try:
        meta, _ = _decode_torrent(t, data)
    except (ValueError, OSError, IndexError, KeyError, TypeError):
        return []
    info = meta.get(b"info") if isinstance(meta, dict) else None
    if not isinstance(info, dict) or not isinstance(info.get(b"name"), bytes):
        return []
    name = info[b"name"].decode("utf-8", "replace")
    # Mirror verify_torrent's refusals exactly so the denominator counts only what
    # will actually be hashed: unsafe name, unsafe file path (`is not None` — an
    # empty "" segment is falsy but still unsafe), and symlink/realpath escape.
    if tpa.is_unsafe_name(name) or (b"files" in info and tpa.unsafe_files_path(info.get(b"files")) is not None):
        return []
    base = Path(t).parent
    ready = []
    for img, path, length in _image_targets(info, name, base):
        try:
            if (path.is_symlink() or not path.exists() or not path.is_file()
                    or _resolves_outside(path, base) is not None):
                continue
            if path.stat().st_size == length:
                ready.append((img, length))
        except OSError:
            pass
    return ready


def ready_images(selected: list[str], cache: dict[str, bytes] | None = None) -> dict[str, list[tuple[str, int]]]:
    """_ready_images for every selected torrent, READ_WORKERS at a time (the stats
    go through WSL's file share). Feeds both the % denominator and the checksum
    prefetch."""
    cache = cache or {}
    with ThreadPoolExecutor(max_workers=tpa.READ_WORKERS) as pool:
        return dict(zip(selected, pool.map(lambda t: _ready_images(t, cache.get(t)), selected)))


def planned_hash_bytes(selected: list[str], cache: dict[str, bytes] | None = None) -> int:
    """Sum the sizes of payload images that are present-and-complete on disk across
    the selected torrents — i.e. the bytes the sweep will actually hash. Used as the
    denominator for the overall percentage. Cheap (metadata parse + stat, no hashing);
    skips unsafe/unparseable torrents the same way verify_torrent will. The stats go
    through WSL's file share too, so torrents are checked READ_WORKERS at a time.
    `cache`: .torrent bytes already read (read_torrents)."""
    return sum(length for imgs in ready_images(selected, cache).values() for _img, length in imgs)


CHECKSUM_WORKERS = 8


class ChecksumPrefetcher:
    """Looks up official checksums in the background, CHECKSUM_WORKERS at a time, in
    the order given, so each one is usually ready by the time its image has been
    reached. get() waits for a prefetched name (re-raising its NoChecksumSource) and
    looks up anything else directly. Daemon threads: Ctrl-C never waits on a
    network request in progress."""

    def __init__(self, names: list[str], resolve=None, workers: int = CHECKSUM_WORKERS,
                 on_done=None):
        self._resolve = resolve or (lambda name: official_checksum(name))
        self._on_done = on_done  # on_done(name, value, error) from the worker thread
        self._results: dict[str, dict] = {}
        order = list(dict.fromkeys(names))  # unique, first-seen order
        for name in order:
            self._results[name] = {"done": threading.Event()}
        self._queue = list(reversed(order))
        self._lock = threading.Lock()
        for _ in range(min(workers, len(order))):
            threading.Thread(target=self._work, daemon=True).start()

    def _work(self) -> None:
        while True:
            with self._lock:
                if not self._queue:
                    return
                name = self._queue.pop()
            entry = self._results[name]
            try:
                entry["value"] = self._resolve(name)
            except BaseException as e:  # handed to get(), which re-raises it
                entry["error"] = e
            finally:
                if self._on_done:
                    try:
                        self._on_done(name, entry.get("value"), entry.get("error"))
                    except Exception:  # a display hook must never lose the result
                        pass
                entry["done"].set()

    def get(self, name: str):
        entry = self._results.get(name)
        if entry is None:
            return self._resolve(name)
        entry["done"].wait()
        if "error" in entry:
            raise entry["error"]
        return entry["value"]


def _format_eta(seconds: float) -> str:
    """wget's own short duration format: '37s', '1m 30s', '2h 15m', '5d 2h'."""
    secs = max(0, int(seconds))
    if secs < 100:
        return f"{secs}s"
    mins, secs = divmod(secs, 60)
    if mins < 100:
        return f"{mins}m {secs}s"
    hours, mins = divmod(mins, 60)
    if hours < 100:
        return f"{hours}h {mins}m"
    days, hours = divmod(hours, 24)
    return f"{days}d {hours}h"


def timing_summary(elapsed: float, hashed_bytes: int, hash_seconds: float) -> str:
    """Closing line of the human report: 'took 4m 12s; hashed 371.0 GiB in 3m 50s
    (1.6 GiB/s)'. Hashing time is the hasher's own; the rest of `elapsed` is reading
    torrents, waiting on checksum downloads and printing."""
    line = f"took {_format_eta(elapsed)}"
    if hashed_bytes:
        line += f"; hashed {tpa.human_size(hashed_bytes)} in {_format_eta(hash_seconds)}"
        if hash_seconds > 0:
            line += f" ({tpa.human_size(int(hashed_bytes / hash_seconds))}/s)"
    else:
        line += "; nothing hashed"
    return line


def make_spinner_hasher(st: dict, progress: dict):
    """A hasher(path, algo, name) that shows a wget-style progress bar while hashing
    (TTY only). `progress` is a shared dict the caller updates per torrent. Keys:
    "i"/"n" drive the [x/y] counter; "done"/"cur"/"bytes" drive the overall
    percentage; "file_bytes" is set per-file so the bar reflects current-file
    progress. The hash thread updates "cur" live so the bar advances during a single
    multi-GB file, then rolls "cur" into "done" when the file finishes.

    The rate/ETA are per-file, not per-sweep: derived from this file's own hashing
    rate (bytes hashed / time spent on it so far), since disk/CPU throughput can
    vary a lot between a huge DVD image and a small netinst — a sweep-wide average
    would be a worse estimate for whichever file is currently running. Formatted
    wget-style ('45.6M/s    eta 1m 30s') for the same reason wget uses it: bytes/
    time and a short human duration read faster mid-sweep than a raw MM:SS clock.
    Nothing is shown until a rate can be estimated, same as wget itself."""
    def hasher(path: Path, algo: str, name: str) -> str:
        if not sys.stdout.isatty():
            return hash_file(path, algo)
        out: dict = {}
        progress["cur"] = 0
        progress["file_bytes"] = path.stat().st_size
        size_part = f"  ({tpa.human_size(progress['file_bytes'])})"
        file_start = time.monotonic()

        def work():
            try:
                out["h"] = hash_file(path, algo, on_progress=lambda n: progress.__setitem__("cur", n))
            except BaseException as e:
                out["e"] = e

        th = threading.Thread(target=work, daemon=True)
        th.start()
        w = len(str(progress["n"])) if progress.get("n") else 0
        max_name = 35
        # wget-style marquee: names longer than max_name scroll instead of being
        # truncated. Holds at the start for a beat, scrolls one char every 3 ticks
        # (~0.3s, since the loop polls every 0.1s), then holds again after wrapping.
        scroll_sep = "   "
        scroll_pos = 0
        pause_ticks = 10
        tick = 0
        while th.is_alive():
            cols = shutil.get_terminal_size(fallback=(80, 24)).columns
            tag = f"[{progress['i']:>{w}}/{progress['n']}] " if w else ""
            if progress.get("bytes"):
                done = progress.get("done", 0) + progress.get("cur", 0)
                overall = f"{min(100, int(done / progress['bytes'] * 100)):3d}% "
            else:
                overall = ""
            file_frac = min(1.0, progress.get("cur", 0) / (progress.get("file_bytes") or 1))
            file_pct = f"{int(file_frac * 100):3d}%"
            elapsed = time.monotonic() - file_start
            cur_bytes = progress.get("cur", 0)
            remaining_bytes = max(0, progress.get("file_bytes", 0) - cur_bytes)
            # Like wget itself: no rate/eta shown at all until enough of the file has
            # gone by to estimate one — a "0s"/"--" placeholder just looks broken early on.
            if elapsed > 0.3 and cur_bytes > 0:
                rate = cur_bytes / elapsed
                eta_part = f"  {tpa.human_size(int(rate))}/s    eta {_format_eta(remaining_bytes / rate)}"
            else:
                eta_part = ""
            if len(name) <= max_name:
                name_t = name.ljust(max_name)
            else:
                cycle = name + scroll_sep
                name_t = (cycle + cycle)[scroll_pos:scroll_pos + max_name]
                tick += 1
                if pause_ticks > 0:
                    pause_ticks -= 1
                elif tick % 3 == 0:
                    scroll_pos = (scroll_pos + 1) % len(cycle)
                    if scroll_pos == 0:
                        pause_ticks = 10
            # Layout: "  {tag}{overall}  {name_t}  ({size})  [{bar}]  {file_pct}  {rate}/s    eta {short}"
            prefix = f"  {tag}{overall}"
            suffix = f"  {file_pct}{eta_part}"
            bar_width = max(4, cols - len(prefix) - max_name - len(size_part) - 4 - len(suffix))
            filled = int(file_frac * bar_width)
            if filled >= bar_width:
                bar = "=" * bar_width
            else:
                bar = "=" * filled + ">" + " " * (bar_width - filled - 1)
            sys.stdout.write(f"\r\033[2K{prefix}{name_t}{size_part}  [{bar}]{suffix}")
            sys.stdout.flush()
            try:
                th.join(0.1)
            except KeyboardInterrupt:
                sys.stdout.write("\r\033[2K")
                sys.stdout.flush()
                raise
        progress["done"] = progress.get("done", 0) + progress.get("cur", 0)
        progress["cur"] = 0
        sys.stdout.write("\r\033[2K")
        sys.stdout.flush()
        if "e" in out:
            raise out["e"]
        return out["h"]

    return hasher


def main() -> int:
    global _fetch_cache
    try:
        return _main()
    finally:
        _fetch_cache = None   # the download cache lives for one run only


def _main() -> int:
    parser = argparse.ArgumentParser(
        description="Verify downloaded torrent payload images/installers against their project's official checksum."
    )
    parser.add_argument(
        "filters",
        nargs="*",
        help=(
            "Only verify torrents whose payload name contains any of these substrings "
            "(e.g. 'nixos truenas')."
        ),
    )
    parser.add_argument(
        "--torrent-dir", default=DEFAULT_TORRENT_DIR,
        help=f"Directory of .torrent files (default: {DEFAULT_TORRENT_DIR})",
    )
    parser.add_argument("--no-color", action="store_true",
                        help="Disable ANSI color — via this flag or the NO_COLOR env var. Either way "
                             "the progress spinner still shows on a terminal; only piping removes it.")
    parser.add_argument("--show-skips", action="store_true",
                        help="Also print the benign SKIP rows (no checksum source / non-image "
                             "payloads), which are hidden by default. For auditing what's not covered.")
    parser.add_argument("--yaml", action="store_true",
                        help="Emit results as YAML (every row, including SKIP) instead of the "
                             "human report — for diffing/archiving runs. No spinner or color; "
                             "dependency-free (hand-rolled, stdlib only).")
    # Granular opt-in failure modes for scripted/CI audits. MISMATCH always exits 1.
    # By default everything else is advisory (exit 0) — NOSRC especially is often a
    # transient mirror/layout issue, so it only fails when you explicitly ask.
    parser.add_argument("--fail-on-unsafe", action="store_true",
                        help="Exit non-zero if any UNSAFE torrent is found (hostile/corrupt metadata).")
    parser.add_argument("--fail-on-pending", action="store_true",
                        help="Exit non-zero if any payload is missing or still downloading (PENDING).")
    parser.add_argument("--fail-on-nosrc", action="store_true",
                        help="Exit non-zero if any checksum source was unreachable (NOSRC). For stable "
                             "CI only — NOSRC is often transient, so it stays advisory by default.")
    parser.add_argument("--hasher", choices=("auto", "linux"), default="auto",
                        help="auto (default): files on a Windows drive are hashed by PowerShell on "
                             "the Windows side (~4.5x faster than reading them through WSL), others "
                             "in-process; falls back with a note if PowerShell fails. linux: always "
                             "hash in-process.")
    parser.add_argument("--self-test", action="store_true", help="Run the local unittest suite and exit.")
    args = parser.parse_args()

    if args.self_test:
        return run_self_test()

    global HASH_BACKEND
    HASH_BACKEND = args.hasher
    run_start = time.monotonic()

    if not os.path.isdir(args.torrent_dir):
        print(f"ERROR: torrent dir not found: {args.torrent_dir}", file=sys.stderr)
        return 2

    use_color = (sys.stdout.isatty() and not args.no_color and not args.yaml
                 and os.environ.get("NO_COLOR") is None)
    st = _styles(use_color)

    # Filter by payload name first (cheap parse) so we never hash a file we won't show.
    torrents = sorted(glob.glob(os.path.join(args.torrent_dir, "*.torrent")))
    cache = read_torrents(torrents)  # each .torrent is read once, in parallel
    selected = [
        t for t in torrents
        if matches_any_filter(payload_name(t, cache.get(t)) or os.path.basename(t), args.filters)
    ]

    total = len(selected)
    yaml_mode = args.yaml
    # The spinner/% only make sense in the interactive human report; --yaml and piped
    # output skip them.
    show_spinner = sys.stdout.isatty() and not yaml_mode
    # Which images will be looked up and hashed: feeds the % denominator and starts
    # the checksum downloads in the background while the first images hash.
    ready = ready_images(selected, cache)
    total_bytes = sum(n for imgs in ready.values() for _img, n in imgs) if show_spinner else 0
    progress = {"i": 0, "n": total, "done": 0, "cur": 0, "bytes": total_bytes}
    global _fetch_cache
    _fetch_cache = {}  # main() turns it off again when the run ends
    # The % total counts every complete image, but one with no checksum source (SKIP)
    # or an unreachable source (NOSRC) is never hashed. As each prefetched lookup comes
    # back, drop those bytes from the total, or the bar stalls short of 100% (it
    # stopped at 72% on 2026-12-05: 105 GiB of Bazzite/Rocky images had no source).
    img_bytes: dict[str, int] = {}
    for t in selected:
        for img, n in ready[t]:
            img_bytes[img] = img_bytes.get(img, 0) + n
    bytes_lock = threading.Lock()

    def drop_unhashable(name: str, value, error) -> None:
        if show_spinner and ((error is None and value is None) or isinstance(error, NoChecksumSource)):
            with bytes_lock:
                progress["bytes"] -= img_bytes.get(name, 0)

    prefetch = ChecksumPrefetcher(list(img_bytes), on_done=drop_unhashable)
    base_hasher = make_spinner_hasher(st, progress) if not yaml_mode else _default_hasher
    hashed = {"bytes": 0, "seconds": 0.0}   # for the closing timing line

    def hasher(path: Path, algo: str, name: str) -> str:
        t0 = time.monotonic()
        digest = base_hasher(path, algo, name)
        hashed["seconds"] += time.monotonic() - t0
        try:
            hashed["bytes"] += path.stat().st_size
        except OSError:
            pass
        return digest
    width = len(str(total))  # zero-pad x so the counter column stays aligned

    if not yaml_mode:
        print(f"{st['bold']}Verifying {total} torrent(s) against official checksums…{st['reset']}")
        print(f"    {st['dim']}{hasher_description(args.torrent_dir)}{st['reset']}")

    counts: dict[str, int] = {}
    all_rows = []
    for i, t in enumerate(selected, 1):
        progress["i"] = i
        sizes = dict(ready[t])  # complete images of this torrent -> bytes
        for name, status, detail in verify_torrent(t, hasher=hasher, data=cache.get(t),
                                                   checksum=prefetch.get):
            counts[status] = counts.get(status, 0) + 1
            size = sizes.get(name)
            all_rows.append((name, status, detail, size))
            if yaml_mode or (status == "SKIP" and not args.show_skips):
                continue  # YAML collects everything; human report hides benign SKIPs
            key, glyph = _STATUS_STYLE[status]
            # A weak-hash OK gets a yellow check, not green — it matched, but on md5/sha1.
            if status == "OK" and detail.split()[0] in WEAK_ALGOS:
                key = "warn"
            emphasis = st["bold"] if status == "MISMATCH" else ""
            counter = f"{st['dim']}[{i:>{width}}/{total}]{st['reset']}"
            note = ubuntu_base_note(name)
            suffix = f"  {st['dim']}({note}){st['reset']}" if note else ""
            # The image's size sits next to its name in bright white (complete images only).
            size_part = f"  {st['bright']}{tpa.human_size(size)}{st['reset']}" if size is not None else ""
            print(f"  {counter} {st[key]}{emphasis}{glyph}{st['reset']} {name}{size_part}{suffix}")
            print(f"      {' ' * (width * 2 + 4)}{st['dim']}{detail}{st['reset']}")

    if yaml_mode:
        print(emit_yaml(all_rows, total, counts))
    else:
        order = ("OK", "MISMATCH", "UNSAFE", "PENDING", "NOSRC", "SKIP")
        labels = {"OK": "✓ verified", "MISMATCH": "✗ MISMATCH", "UNSAFE": "⛔ UNSAFE",
                  "PENDING": "pending", "NOSRC": "source unavailable", "SKIP": "skipped (uncovered)"}
        parts = [f"{st[_STATUS_STYLE[s][0]]}{counts[s]} {labels[s]}{st['reset']}"
                 for s in order if s in counts]
        print(f"{st['bold']}─── {sum(counts.values())} image(s) across {len(selected)} torrent(s):"
              f"{st['reset']} " + "  ".join(parts))
        print(f"{st['dim']}    {timing_summary(time.monotonic() - run_start, hashed['bytes'], hashed['seconds'])}"
              f"{st['reset']}")
        hidden = counts.get("SKIP", 0)
        if hidden and not args.show_skips:
            plural = "s" if hidden != 1 else ""
            print(f"{st['dim']}    ({hidden} benign SKIP row{plural} hidden — use --show-skips to list){st['reset']}")

    # Warnings + exit code apply to both modes (kept on stderr so YAML stdout stays clean).
    if counts.get("MISMATCH"):
        print(f"{st['bad']}{st['bold']}WARNING: hash MISMATCH — do not trust the flagged ISO(s).{st['reset']}",
              file=sys.stderr)

    # Exit code: MISMATCH always fails (hard). Everything else is advisory unless the
    # matching --fail-on-* flag opts in (NOSRC stays advisory by default — often transient).
    fail = bool(counts.get("MISMATCH"))
    opt_in = [("UNSAFE", args.fail_on_unsafe), ("PENDING", args.fail_on_pending),
              ("NOSRC", args.fail_on_nosrc)]
    triggered = [f"{counts[s]} {s}" for s, on in opt_in if on and counts.get(s)]
    if triggered:
        print(f"FAIL (--fail-on): {', '.join(triggered)}", file=sys.stderr)
        fail = True
    return 1 if fail else 0


def run_self_test() -> int:
    import subprocess
    test_file = Path(__file__).with_name("test_torrent_verify.py")
    if not test_file.exists():
        print(f"ERROR: test file not found: {test_file}")
        return 1
    completed = subprocess.run([sys.executable, "-m", "unittest", test_file.name], cwd=str(test_file.parent))
    return int(completed.returncode)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
