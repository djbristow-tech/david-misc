#!/usr/bin/env python3
"""Audit a torrent directory for pairing issues.

Reports .torrent files whose payload is missing on disk, and payload files
or directories that have no matching .torrent. The pairing is established
by parsing each .torrent's bencoded `name` field — not by filename, since
a .torrent's filename does not always equal the name of its content.
"""

import argparse
import errno
import os
import stat
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

# Per-orphan walk budget: stop summing a directory tree after this many seconds
# and report the partial total with a "walk truncated" marker. Guards against
# pathological cases (huge unpacked trees) without complicating the common case.
DIR_SIZE_TIMEOUT_SECONDS = 5.0

# The torrent dir is on a Windows drive reached from WSL through its 9P file
# share, where each open/stat costs a few ms. Reading and checking the 116
# torrents one at a time (with up to 4 stats each) took ~1.9-3.3s; 8 threads,
# one lstat per payload, ~0.5s (2026-12-04). More threads measured no faster.
READ_WORKERS = 8

# errno values that Path.exists() treats as "does not exist" rather than raising.
_MISSING_ERRNOS = {errno.ENOENT, errno.ENOTDIR, errno.EBADF, errno.ELOOP}


def bdecode(data: bytes, i: int = 0):
    """Decode one bencoded value starting at offset i. Returns (value, next_offset)."""
    c = data[i:i+1]
    if c == b'i':
        end = data.index(b'e', i)
        return int(data[i+1:end]), end + 1
    if c == b'l':
        i += 1
        items = []
        while data[i:i+1] != b'e':
            v, i = bdecode(data, i)
            items.append(v)
        return items, i + 1
    if c == b'd':
        i += 1
        d = {}
        while data[i:i+1] != b'e':
            k, i = bdecode(data, i)
            v, i = bdecode(data, i)
            d[k] = v
        return d, i + 1
    if c.isdigit():
        colon = data.index(b':', i)
        n = int(data[i:colon])
        start = colon + 1
        if start + n > len(data):
            # Without this, Python slicing would silently return a short byte
            # string (and an offset past the end) instead of signalling the
            # truncation — keep the parser's intent explicit and fail loudly.
            raise ValueError("truncated byte string")
        return data[start:start+n], start + n
    raise ValueError(f"unexpected byte {c!r} at offset {i}")


def parse_torrent(path: Path):
    """Return (name, kind) where kind is 'single' or 'multi', or (None, None) on failure."""
    try:
        meta, _ = bdecode(path.read_bytes())
    except (ValueError, OSError, IndexError, KeyError, TypeError) as e:
        # Most corrupt bencoding surfaces as ValueError (`unexpected byte ...`),
        # but unusual structures (non-bytes dict keys, exotic nesting) could
        # plausibly raise IndexError/KeyError/TypeError. Catch the whole family
        # defensively so audit reports "parse error" instead of crashing.
        return None, f"parse error: {e}"
    info = meta.get(b'info') if isinstance(meta, dict) else None
    if not isinstance(info, dict):
        return None, "no info dict"
    name = info.get(b'name')
    if not isinstance(name, bytes):
        return None, "no name field"
    name_str = name.decode('utf-8', errors='replace')
    if is_unsafe_name(name_str):
        return None, f"unsafe name: {name_str!r}"
    kind = 'multi' if b'files' in info else 'single'
    if kind == 'multi':
        unsafe_path = unsafe_files_path(info.get(b'files'))
        if unsafe_path is not None:
            return None, f"unsafe path in info.files: {unsafe_path}"
    return name_str, kind


def payload_state(target: Path) -> tuple[str, str | None]:
    """One lstat answers what used to take is_symlink + exists + is_file/is_dir.

    Returns (state, link_target): state is 'symlink', 'missing', 'file', 'dir' or
    'other' (fifo, socket, device...); link_target only for symlinks. lstat does
    not follow links, so a dangling symlink is still reported as a symlink.
    """
    try:
        st = os.lstat(target)
    except OSError as e:
        if e.errno in _MISSING_ERRNOS:
            return 'missing', None
        raise
    if stat.S_ISLNK(st.st_mode):
        try:
            return 'symlink', os.readlink(target)
        except OSError:
            return 'symlink', "<unreadable>"
    if stat.S_ISREG(st.st_mode):
        return 'file', None
    if stat.S_ISDIR(st.st_mode):
        return 'dir', None
    return 'other', None


def inspect_torrent(tf: Path, torrent_dir: Path):
    """Parse one .torrent and check its payload: (name, kind, state, link_target).
    Run in a thread pool; the cost is file-share latency, not CPU."""
    name, kind = parse_torrent(tf)
    if name is None:
        return name, kind, None, None
    # See audit() for why '/' is stripped from the on-disk name.
    state, link_target = payload_state(torrent_dir / name.replace("/", ""))
    return name, kind, state, link_target


def is_unsafe_name(name: str) -> bool:
    """Reject torrent names that could escape the audit directory.

    Bencoded info.name is the root filename (single-file) or root directory
    (multi-file). A bare embedded `/` is allowed as a directory separator
    within the name — some official publishers use it cosmetically (e.g.
    Haiku's own torrents name themselves "Haiku R1/beta6 (x86_64)") — but only
    if every segment it produces is itself safe: no leading separator (which
    pathlib's `/` operator treats as discarding the whole base path outright,
    e.g. `Path("/base") / "/etc/passwd"` == `Path("/etc/passwd")`), and no
    empty/`.`/`..` segment (which mirrors the standard already applied to
    info.files[] path segments in unsafe_files_path below).
    """
    if not name or name in ('.', '..'):
        return True
    if '\\' in name:
        return True
    if '\x00' in name:  # No filesystem accepts NUL bytes; treat as malicious.
        return True
    if len(name) >= 2 and name[1] == ':':  # Windows drive letter
        return True
    if name.startswith('/'):
        return True
    for seg in name.split('/'):
        if not seg or seg in ('.', '..'):
            return True
    return False


def unsafe_files_path(files):
    """Return the first unsafe sub-path component found in a multi-file torrent's
    `info.files` list, or None if every entry is safe.

    Each entry's `path` is a list of byte strings — segments joined into a
    relative path under the root directory. A legitimate segment must not be
    empty, must not be `..`, and must not contain path separators or NUL bytes
    (those would let an entry escape the root via `root/../escape.iso` or
    similar). Mirrors `is_unsafe_name` one level down. We only flag the first
    offender; the caller treats the whole torrent as suspect.
    """
    if not isinstance(files, list):
        return None
    for entry in files:
        if not isinstance(entry, dict):
            continue
        path = entry.get(b'path')
        if not isinstance(path, list):
            continue
        for seg in path:
            if not isinstance(seg, bytes):
                # Non-bytes segment is a spec violation; quote it so the
                # operator can see the actual type that landed here. The
                # caller will report it via the "unsafe path in info.files:"
                # prefix without further wrapping.
                return f"<non-bytes:{seg!r}>"
            seg_str = seg.decode('utf-8', errors='replace')
            if (
                not seg_str
                or seg_str in ('.', '..')
                or '/' in seg_str
                or '\\' in seg_str
                or '\x00' in seg_str
            ):
                return seg_str
    return None


# Filename suffixes / patterns that should never count as orphan payloads.
# qBittorrent uses `.!qB` for incomplete file allocation and `.fastresume`
# for per-torrent session state; both live in the torrent dir alongside ISOs.
# Dotfiles are excluded as a class — anything starting with `.` is treated as
# metadata (e.g. `.torrent_freshness_cache.json`, `.DS_Store`, editor swap files).
IGNORED_SUFFIXES = ('.!qB', '.part', '.fastresume', '.tmp')
IGNORED_NAMES = {'__pycache__'}


def is_ignored_entry(name: str, script_basename: str) -> bool:
    if name in IGNORED_NAMES or name == script_basename:
        return True
    if name.startswith('.'):
        return True
    if name.endswith(IGNORED_SUFFIXES):
        return True
    return False


def dir_size(path: Path, max_seconds: float = DIR_SIZE_TIMEOUT_SECONDS) -> tuple[int, bool]:
    """Sum file sizes under `path`, returning (total_bytes, truncated).

    `os.walk` is invoked with `followlinks=False` so we never traverse into a
    symlinked subdirectory. The timeout check runs once per directory entered;
    a pathological single directory containing millions of files could still
    run past the budget, but the common case (deep tree of normal dirs) is
    bounded.
    """
    total = 0
    truncated = False
    started = time.monotonic()
    for root, _, files in os.walk(path, followlinks=False):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
        if time.monotonic() - started > max_seconds:
            truncated = True
            break
    return total, truncated


def human_size(n: int) -> str:
    if n >= 1024**3:
        return f"{n/1024**3:.2f} GiB"
    if n >= 1024**2:
        return f"{n/1024**2:.1f} MiB"
    if n >= 1024:
        return f"{n/1024:.1f} KiB"
    return f"{n} B"


def audit(torrent_dir: Path) -> int:
    if not torrent_dir.is_dir():
        print(f"error: not a directory: {torrent_dir}", file=sys.stderr)
        return 2

    script_basename = os.path.basename(__file__)
    # scandir's is_file() uses the directory listing's file type when it can,
    # instead of one stat per .torrent.
    with os.scandir(torrent_dir) as it:
        scanned = [(Path(e.path), e.is_file()) for e in it]
    entries = [p for p, _ in scanned]
    torrent_files = sorted(p for p, is_file in scanned if p.suffix == '.torrent' and is_file)
    non_torrent_names = {
        p.name for p in entries
        if p.suffix != '.torrent' and not is_ignored_entry(p.name, script_basename)
    }

    missing_payload = []
    type_mismatch = []
    symlink_payload = []
    parse_failures = []
    expected_payloads = set()

    # Parse and stat all torrents concurrently, then classify them in sorted
    # order on this thread, so the report is identical to a sequential pass.
    with ThreadPoolExecutor(max_workers=READ_WORKERS) as pool:
        inspected = list(pool.map(lambda tf: inspect_torrent(tf, torrent_dir), torrent_files))

    for tf, (name, kind, state, link_target) in zip(torrent_files, inspected):
        if name is None:
            # Parse failures intentionally do not contribute to expected_payloads,
            # so a file on disk whose name happens to match an unparseable
            # torrent will surface in BOTH the parse-failure and orphan-payload
            # sections. That's the desired behavior — the user wants visibility
            # into both states.
            parse_failures.append((tf.name, kind))
            continue
        # Real clients (qBittorrent/libtorrent) sanitize a `/` in info.name by
        # stripping it outright rather than nesting a subdirectory for it —
        # confirmed empirically against Haiku's own "Haiku R1/beta6 (x86_64)"
        # torrent, laid out on disk as "Haiku R1beta6 (x86_64)". Use the
        # sanitized form for the actual on-disk lookup; `name` (unsanitized)
        # is still what gets displayed below, since it's the torrent's real
        # metadata.
        on_disk_name = name.replace("/", "")
        expected_payloads.add(on_disk_name)
        # Symlinked payloads can escape the audit dir even with a "clean" name
        # (e.g., `name: foo` + `foo -> /etc/passwd`). Refuse to follow rather
        # than treat as valid; mirrors the unsafe-name guard one layer deeper.
        # payload_state() uses lstat, so a dangling symlink is reported as a
        # symlink, not misclassified as a missing payload.
        if state == 'symlink':
            symlink_payload.append((tf.name, name, kind, link_target))
            continue
        if state == 'missing':
            missing_payload.append((tf.name, name, kind))
            continue
        if kind == 'single' and state != 'file':
            type_mismatch.append((tf.name, name, kind, 'expected file, found directory'))
        elif kind == 'multi' and state != 'dir':
            type_mismatch.append((tf.name, name, kind, 'expected directory, found file'))

    orphan_payloads = sorted(non_torrent_names - expected_payloads)

    print(f"Auditing: {torrent_dir}")
    print(f"  .torrent files: {len(torrent_files)}")
    print(f"  non-torrent entries: {len(non_torrent_names)}")
    print()

    print("=== TORRENTS WITHOUT PAYLOAD ===")
    if missing_payload:
        for tf, name, kind in missing_payload:
            print(f"  {tf}")
            print(f"    expected: {name}  ({kind}-file)")
    else:
        print("  (none)")

    print()
    print("=== PAYLOADS WITHOUT MATCHING TORRENT ===")
    if orphan_payloads:
        for p in orphan_payloads:
            full = torrent_dir / p
            truncated = False
            if full.is_dir():
                size, truncated = dir_size(full)
                kind = 'dir'
            else:
                try:
                    size = full.stat().st_size
                except OSError:
                    size = 0
                kind = 'file'
            suffix = ", walk truncated" if truncated else ""
            print(f"  {p}  ({kind}, {human_size(size)}{suffix})")
    else:
        print("  (none)")

    if symlink_payload:
        print()
        print("=== SYMLINK PAYLOAD (refusing to follow) ===")
        for tf, name, kind, link_target in symlink_payload:
            print(f"  {tf}")
            print(f"    name: {name}  ({kind}-file)")
            print(f"    symlink -> {link_target}")

    if type_mismatch:
        print()
        print("=== TORRENT/PAYLOAD TYPE MISMATCH ===")
        for tf, name, kind, detail in type_mismatch:
            print(f"  {tf}")
            print(f"    name: {name}  ({kind}-file)")
            print(f"    {detail}")

    if parse_failures:
        print()
        print("=== TORRENTS THAT FAILED TO PARSE ===")
        for tf, reason in parse_failures:
            print(f"  {tf}  ({reason})")

    return 1 if (
        missing_payload or type_mismatch or symlink_payload or orphan_payloads or parse_failures
    ) else 0


def run_self_test() -> int:
    test_file = Path(__file__).with_name("test_torrent_payload_audit.py")
    if not test_file.exists():
        print(f"ERROR: test file not found: {test_file}")
        return 1
    cmd = [sys.executable, "-m", "unittest", test_file.name]
    completed = subprocess.run(cmd, cwd=str(test_file.parent))
    return int(completed.returncode)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    ap.add_argument('directory', nargs='?', default='/mnt/d/Downloads/Torrents',
                    help='Directory containing .torrent files and their payloads')
    ap.add_argument('--self-test', action='store_true',
                    help='Run the local unittest suite and exit.')
    args = ap.parse_args()
    if args.self_test:
        return run_self_test()
    return audit(Path(args.directory))


if __name__ == '__main__':
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
