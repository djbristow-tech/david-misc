#!/usr/bin/env python3
"""
Query the torrent_freshness run log.

Reads .torrent_freshness_runs.jsonl (next to torrent_freshness.py) and prints
a table of the last N runs with a summary row.

Exit codes:
  0: log found and printed
  1: log file not found or no matching runs
"""

from __future__ import annotations

import argparse
import json
import sys
import unittest
from pathlib import Path
from datetime import datetime

LOG_FILE = Path(__file__).with_name(".torrent_freshness_runs.jsonl")

TIMING_COLS = ("fetch_calls", "cache_hits", "disk_cache_hits", "python_cache_hits",
               "inflight_waits", "live_fetches", "live_fetch_s", "fetch_retries")


def load_runs(log_file: Path) -> list[dict]:
    lines = log_file.read_text(encoding="utf-8").splitlines()
    runs = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            runs.append(json.loads(line))
        except json.JSONDecodeError:
            pass
    return runs


def fmt_optional_int(v: object) -> str:
    return str(int(v)) if v is not None else "-"


def fmt_float(v: object, decimals: int = 2) -> str:
    return f"{float(v):.{decimals}f}" if v is not None else "-"


def fmt_only(v: object) -> str:
    if not v:
        return ""
    items = list(v)
    joined = ",".join(items[:3])
    return joined + ("…" if len(items) > 3 else "")


def avg(vals: list[float]) -> float:
    return sum(vals) / len(vals) if vals else 0.0


def median(vals: list[float]) -> float:
    s = sorted(vals)
    n = len(s)
    mid = n // 2
    return (s[mid - 1] + s[mid]) / 2 if n % 2 == 0 else s[mid]


def p95(vals: list[float]) -> float:
    s = sorted(vals)
    idx = (len(s) - 1) * 0.95
    lo, hi = int(idx), min(int(idx) + 1, len(s) - 1)
    return s[lo] + (s[hi] - s[lo]) * (idx - lo)


def is_cache_dominated(r: dict) -> bool:
    """True if a run's live network fetches were dwarfed by disk-cache hits
    (fetch_calls < disk_cache_hits) — it barely touched the network, so its
    wall time shouldn't compete for a "fastest run" record. False (can't
    tell) if either field predates timing collection, rather than guessing."""
    fetch_calls = r.get("fetch_calls")
    disk_cache_hits = r.get("disk_cache_hits")
    if fetch_calls is None or disk_cache_hits is None:
        return False
    return fetch_calls < disk_cache_hits


def lacks_timing_data(r: dict) -> bool:
    """True if a run predates timing-field collection (no fetch_calls /
    disk_cache_hits at all), so is_cache_dominated() can't tell either way.
    Such a run might just as easily be a warm-cache fluke as a genuine
    network sweep — excluded from stats by default rather than trusted."""
    return r.get("fetch_calls") is None or r.get("disk_cache_hits") is None


def print_table(runs: list[dict], show_timing: bool, show_only: bool, include_cached: bool = False) -> None:
    has_timing = show_timing and any(
        any(r.get(c) is not None for c in TIMING_COLS) for r in runs
    )

    # --- header ---
    cols: list[tuple[str, int]] = [
        ("date",   10),
        ("time",    5),
        ("wall_s",  6),
        ("total",   5),
        ("ok",      4),
        ("upd",     4),
        ("wrn",     4),
        ("wait",    4),
        ("unk",     4),
        ("err",     4),
        ("remove",  6),
        ("jobs",    4),
    ]
    if has_timing:
        cols += [
            ("fetches",  7),
            ("cache",    6),
            ("disk$",    5),
            ("py$",      4),
            ("inflt",    5),
            ("live",     5),
            ("live_s",   6),
            ("retries",  7),
        ]
    if show_only:
        cols.append(("only", 20))

    header = "  ".join(f"{name:>{width}}" for name, width in cols)
    sep = "  ".join("-" * width for _, width in cols)
    print(header)
    print(sep)

    wall_vals: list[float] = []

    for r in runs:
        run_at_str = r.get("run_at", "")
        try:
            dt = datetime.fromisoformat(run_at_str)
            date_s = dt.strftime("%Y-%m-%d")
            time_s = dt.strftime("%H:%M")
        except (ValueError, TypeError):
            date_s = run_at_str[:10] if run_at_str else "?"
            time_s = run_at_str[11:16] if len(run_at_str) >= 16 else "?"

        wall = r.get("wall_s")
        if wall is not None:
            wall_vals.append(float(wall))

        row_vals: list[str] = [
            date_s,
            time_s,
            fmt_float(wall, 3),
            fmt_optional_int(r.get("total")),
            fmt_optional_int(r.get("ok")),
            fmt_optional_int(r.get("update")),
            fmt_optional_int(r.get("warn")),
            fmt_optional_int(r.get("waiting")),
            fmt_optional_int(r.get("unknown")),
            fmt_optional_int(r.get("error")),
            fmt_optional_int(r.get("removal_candidates")),
            fmt_optional_int(r.get("jobs")),
        ]
        if has_timing:
            row_vals += [
                fmt_optional_int(r.get("fetch_calls")),
                fmt_optional_int(r.get("cache_hits")),
                fmt_optional_int(r.get("disk_cache_hits")),
                fmt_optional_int(r.get("python_cache_hits")),
                fmt_optional_int(r.get("inflight_waits")),
                fmt_optional_int(r.get("live_fetches")),
                fmt_float(r.get("live_fetch_s")),
                fmt_optional_int(r.get("fetch_retries")),
            ]
        if show_only:
            row_vals.append(fmt_only(r.get("only")))

        parts = []
        for v, (_, w) in zip(row_vals, cols):
            parts.append(f"{v:<{w}}" if _ == "only" else f"{v:>{w}}")
        print("  ".join(parts))

    print(sep)

    # summary row
    n = len(runs)
    full_runs = [r for r in runs if not r.get("only")]
    def excluded(r) -> bool:
        return is_cache_dominated(r) or lacks_timing_data(r)

    cache_dominated = [] if include_cached else [r for r in full_runs if is_cache_dominated(r)]
    untimed = [] if include_cached else [
        r for r in full_runs if lacks_timing_data(r) and not is_cache_dominated(r)
    ]
    stats_full_runs = full_runs if include_cached else [r for r in full_runs if not excluded(r)]
    full_walls = [float(r["wall_s"]) for r in stats_full_runs if r.get("wall_s") is not None]
    label = "full runs" if include_cached else "verified full runs"
    if full_walls:
        wall_summary = (
            f"wall min/med/avg/p95/max ({len(full_walls)} {label}): "
            f"{min(full_walls):.3f}s / {median(full_walls):.3f}s / {avg(full_walls):.3f}s"
            f" / {p95(full_walls):.3f}s / {max(full_walls):.3f}s"
        )
    elif wall_vals:
        stats_wall_vals = wall_vals if include_cached else [
            float(r["wall_s"]) for r in runs
            if r.get("wall_s") is not None and not excluded(r)
        ] or wall_vals
        wall_summary = (
            f"wall min/med/avg/p95/max ({len(stats_wall_vals)} partial runs): "
            f"{min(stats_wall_vals):.3f}s / {median(stats_wall_vals):.3f}s / {avg(stats_wall_vals):.3f}s"
            f" / {p95(stats_wall_vals):.3f}s / {max(stats_wall_vals):.3f}s"
        )
    else:
        wall_summary = ""
    partial = n - len(full_runs)
    partial_note = f", {partial} partial (--only)" if partial else ""
    cache_note = f", {len(cache_dominated)} cache-dominated" if cache_dominated else ""
    untimed_note = f", {len(untimed)} pre-timing (unverifiable)" if untimed else ""
    print(f"{n} runs shown{partial_note}{cache_note}{untimed_note}  |  {wall_summary}")


class _Tests(unittest.TestCase):
    def test_median_odd(self):
        self.assertEqual(median([3, 1, 2]), 2.0)

    def test_median_even(self):
        self.assertEqual(median([1, 2, 3, 4]), 2.5)

    def test_median_single(self):
        self.assertEqual(median([7]), 7.0)

    def test_p95_exact(self):
        # 20 values 1..20; p95 idx = 19*0.95 = 18.05 → interp s[18]=19, s[19]=20
        vals = list(range(1, 21))
        self.assertAlmostEqual(p95(vals), 19.05)

    def test_p95_single(self):
        self.assertEqual(p95([42]), 42.0)

    def test_fmt_only_empty(self):
        self.assertEqual(fmt_only([]), "")

    def test_fmt_only_short(self):
        self.assertEqual(fmt_only(["a", "b"]), "a,b")

    def test_fmt_only_truncates(self):
        result = fmt_only(["a", "b", "c", "d"])
        self.assertEqual(result, "a,b,c…")

    def test_load_runs_skips_bad_json(self):
        import tempfile
        import os
        lines = ['{"wall_s": 1.0}\n', 'not json\n', '{"wall_s": 2.0}\n']
        with tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False) as f:
            f.writelines(lines)
            name = f.name
        try:
            runs = load_runs(Path(name))
            self.assertEqual(len(runs), 2)
            self.assertEqual(runs[0]["wall_s"], 1.0)
            self.assertEqual(runs[1]["wall_s"], 2.0)
        finally:
            os.unlink(name)

    def test_load_runs_skips_blank_lines(self):
        import tempfile
        import os
        lines = ['\n', '{"wall_s": 5.0}\n', '\n']
        with tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False) as f:
            f.writelines(lines)
            name = f.name
        try:
            runs = load_runs(Path(name))
            self.assertEqual(len(runs), 1)
        finally:
            os.unlink(name)

    def test_is_cache_dominated_true(self):
        self.assertTrue(is_cache_dominated({"fetch_calls": 3, "disk_cache_hits": 85}))

    def test_is_cache_dominated_false_when_network_led(self):
        self.assertFalse(is_cache_dominated({"fetch_calls": 68, "disk_cache_hits": 32}))

    def test_is_cache_dominated_false_when_fields_missing(self):
        self.assertFalse(is_cache_dominated({}))
        self.assertFalse(is_cache_dominated({"fetch_calls": 3}))
        self.assertFalse(is_cache_dominated({"disk_cache_hits": 85}))

    def test_lacks_timing_data(self):
        self.assertTrue(lacks_timing_data({}))
        self.assertTrue(lacks_timing_data({"fetch_calls": 3}))
        self.assertTrue(lacks_timing_data({"disk_cache_hits": 85}))
        self.assertFalse(lacks_timing_data({"fetch_calls": 3, "disk_cache_hits": 85}))

    def test_summary_excludes_untimed_runs_by_default(self):
        import io
        import contextlib

        runs = [
            # Predates timing-field collection — same suspiciously-fast magnitude
            # as a confirmed cache-dominated run, but unverifiable either way.
            {"run_at": "2026-07-03T22:25:34", "wall_s": 0.645, "total": 71, "ok": 70},
            {"run_at": "2026-06-29T15:09:32", "wall_s": 1.613, "total": 71, "ok": 70,
             "fetch_calls": 68, "disk_cache_hits": 34},
        ]

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            print_table(runs, show_timing=False, show_only=False)
        summary = buf.getvalue().splitlines()[-1]
        self.assertIn("1 pre-timing (unverifiable)", summary)
        self.assertIn("1.613s", summary)
        self.assertNotIn("0.645s", summary)

    def test_summary_excludes_cache_dominated_by_default(self):
        import io
        import contextlib

        runs = [
            {"run_at": "2026-08-03T18:27:12", "wall_s": 0.574, "total": 71, "ok": 70,
             "fetch_calls": 3, "disk_cache_hits": 85},
            {"run_at": "2026-08-19T19:45:39", "wall_s": 2.94, "total": 71, "ok": 70,
             "fetch_calls": 68, "disk_cache_hits": 32},
        ]

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            print_table(runs, show_timing=False, show_only=False)
        summary = buf.getvalue().splitlines()[-1]
        self.assertIn("1 cache-dominated", summary)
        self.assertIn("1 verified full runs", summary)
        self.assertIn("2.940s", summary)  # min/med/avg/p95/max all equal the one surviving run
        self.assertNotIn("0.574s", summary)

    def test_summary_include_cached_counts_everything(self):
        import io
        import contextlib

        runs = [
            {"run_at": "2026-08-03T18:27:12", "wall_s": 0.574, "total": 71, "ok": 70,
             "fetch_calls": 3, "disk_cache_hits": 85},
            {"run_at": "2026-08-19T19:45:39", "wall_s": 2.94, "total": 71, "ok": 70,
             "fetch_calls": 68, "disk_cache_hits": 32},
        ]

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            print_table(runs, show_timing=False, show_only=False, include_cached=True)
        summary = buf.getvalue().splitlines()[-1]
        self.assertNotIn("cache-dominated", summary)
        self.assertIn("2 full runs", summary)
        self.assertIn("0.574s", summary)

    def test_print_table_includes_waiting_column(self):
        import io
        import contextlib

        runs = [{
            "run_at": "2026-07-31T10:38:29",
            "wall_s": 2.12,
            "total": 71,
            "ok": 70,
            "update": 0,
            "warn": 0,
            "waiting": 1,
            "unknown": 0,
            "error": 0,
            "removal_candidates": 0,
            "jobs": 40,
        }]

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            print_table(runs, show_timing=False, show_only=False)
        output = buf.getvalue()

        header_line = output.splitlines()[0]
        self.assertIn("wait", header_line)
        # columns: date time wall_s total ok upd wrn wait unk err remove jobs
        row_cols = output.splitlines()[2].split()
        self.assertEqual(row_cols[7], "1")


def run_self_test() -> int:
    suite = unittest.TestLoader().loadTestsFromTestCase(_Tests)
    runner = unittest.TextTestRunner(verbosity=2)
    result = runner.run(suite)
    return 0 if result.wasSuccessful() else 1


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Summarize torrent_freshness run history."
    )
    parser.add_argument(
        "--self-test",
        action="store_true",
        help="Run the local unittest suite and exit.",
    )
    parser.add_argument(
        "--last", "-n",
        metavar="N",
        type=int,
        default=10,
        help="Show the last N runs (default: 10; 0 = all).",
    )
    parser.add_argument(
        "--full-only",
        action="store_true",
        help="Exclude partial runs (those run with --only filters).",
    )
    parser.add_argument(
        "--timings",
        action="store_true",
        help="Show timing columns (fetch_calls, cache_hits, etc.) when available.",
    )
    parser.add_argument(
        "--log-file",
        metavar="PATH",
        default=None,
        help=f"Override log file path (default: {LOG_FILE}).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit raw records as JSON array instead of a table.",
    )
    parser.add_argument(
        "--include-cached",
        action="store_true",
        help=(
            "Include cache-dominated runs (fetch_calls < disk_cache_hits) AND runs "
            "that predate timing-field collection (unverifiable either way) in the "
            "wall-time summary stats. Off by default: none of these should compete "
            "for a 'fastest run' record."
        ),
    )
    args = parser.parse_args()

    if args.self_test:
        return run_self_test()

    log_file = Path(args.log_file).expanduser() if args.log_file else LOG_FILE
    if not log_file.exists():
        print(f"No run log found: {log_file}", file=sys.stderr)
        return 1

    runs = load_runs(log_file)
    if not runs:
        print("Log file is empty.", file=sys.stderr)
        return 1

    if args.full_only:
        runs = [r for r in runs if not r.get("only")]

    if args.last > 0:
        runs = runs[-args.last:]

    if not runs:
        print("No runs match the filters.", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(runs, indent=2))
        return 0

    show_only = any(r.get("only") for r in runs)
    print_table(runs, show_timing=args.timings, show_only=show_only, include_cached=args.include_cached)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
