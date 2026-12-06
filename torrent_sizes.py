#!/usr/bin/env python3
"""List the total payload size of every .torrent in a directory, largest first."""
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from torrent_payload_audit import READ_WORKERS, bdecode

DEFAULT_DIR = "/mnt/d/Downloads/Torrents"


def payload_size(path: Path) -> int:
    """Total payload bytes for a .torrent (single-file `length` or sum of `files`)."""
    meta, _ = bdecode(path.read_bytes())
    info = meta[b"info"]
    if b"files" in info:
        return sum(f[b"length"] for f in info[b"files"])
    return info[b"length"]


def collect(directory: Path):
    """Return ([(size, name), ...] sorted largest-first, [(name, error), ...])."""
    rows, errors = [], []

    def measure(path: Path):
        try:
            return payload_size(path), None
        except (ValueError, OSError, IndexError, KeyError, TypeError) as e:
            return None, str(e)

    # Reading ~116 files on the Windows drive is latency-bound (WSL 9P share);
    # 8 threads cut ~0.87s to ~0.47s (2026-12-04); the rest is bdecode CPU time,
    # which threads cannot overlap. Results are sorted below, so order is moot.
    paths = list(directory.glob("*.torrent"))
    with ThreadPoolExecutor(max_workers=READ_WORKERS) as pool:
        for path, (size, err) in zip(paths, pool.map(measure, paths)):
            if err is None:
                rows.append((size, path.name))
            else:
                errors.append((path.name, err))
    rows.sort(key=lambda r: (-r[0], r[1]))
    errors.sort()
    return rows, errors


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) > 1:
        print(f"usage: {Path(sys.argv[0]).name} [torrent_dir]", file=sys.stderr)
        return 2
    directory = Path(argv[0] if argv else DEFAULT_DIR)
    if not directory.is_dir():
        print(f"not a directory: {directory}", file=sys.stderr)
        return 1
    rows, errors = collect(directory)
    for size, name in rows:
        print(f"{size / 1024**3:9.2f} GiB  {name}")
    total = sum(size for size, _ in rows)
    print(f"{'-' * 9}------")
    print(f"{total / 1024**3:9.2f} GiB  TOTAL ({len(rows)} torrents)")
    for name, err in errors:
        print(f"parse error: {name}: {err}", file=sys.stderr)
    return 1 if errors else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
