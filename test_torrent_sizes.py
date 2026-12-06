#!/usr/bin/env python3
import contextlib
import io
import tempfile
import unittest
from unittest import mock
from pathlib import Path

import torrent_sizes as ts

GiB = 1024**3


def bencode(obj) -> bytes:
    if isinstance(obj, int):
        return b"i" + str(obj).encode() + b"e"
    if isinstance(obj, bytes):
        return str(len(obj)).encode() + b":" + obj
    if isinstance(obj, list):
        return b"l" + b"".join(bencode(x) for x in obj) + b"e"
    if isinstance(obj, dict):
        return b"d" + b"".join(bencode(k) + bencode(obj[k]) for k in sorted(obj)) + b"e"
    raise TypeError(type(obj))


def single(d: Path, name: str, length: int):
    (d / name).write_bytes(bencode({b"info": {b"name": b"x", b"length": length}}))


def multi(d: Path, name: str, lengths):
    files = [{b"length": n, b"path": [b"f%d" % i]} for i, n in enumerate(lengths)]
    (d / name).write_bytes(bencode({b"info": {b"name": b"x", b"files": files}}))


class SizesTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def run_main(self, args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = ts.main(args)
        return rc, out.getvalue(), err.getvalue()

    def test_single_and_multi_sizes(self):
        single(self.dir, "a.torrent", 2 * GiB)
        multi(self.dir, "b.torrent", [GiB, GiB, GiB])
        self.assertEqual(ts.payload_size(self.dir / "a.torrent"), 2 * GiB)
        self.assertEqual(ts.payload_size(self.dir / "b.torrent"), 3 * GiB)

    def test_parallel_collect_matches_sequential(self):
        for i in range(30):
            single(self.dir, f"s{i:02}.torrent", (i % 7) * GiB + i)
        multi(self.dir, "m.torrent", [GiB, 5])
        (self.dir / "bad.torrent").write_bytes(b"d4:info")
        (self.dir / "nolen.torrent").write_bytes(bencode({b"info": {b"name": b"x"}}))
        with mock.patch.object(ts, "READ_WORKERS", 1):
            sequential = ts.collect(self.dir)
        parallel = ts.collect(self.dir)
        self.assertEqual(parallel, sequential)
        self.assertEqual(len(parallel[0]), 31)
        self.assertEqual([n for n, _ in parallel[1]], ["bad.torrent", "nolen.torrent"])

    def test_sorted_largest_first_with_name_tiebreak(self):
        single(self.dir, "small.torrent", GiB)
        single(self.dir, "big.torrent", 5 * GiB)
        single(self.dir, "b-tie.torrent", 2 * GiB)
        single(self.dir, "a-tie.torrent", 2 * GiB)
        rows, errors = ts.collect(self.dir)
        self.assertEqual([n for _, n in rows],
                         ["big.torrent", "a-tie.torrent", "b-tie.torrent", "small.torrent"])
        self.assertEqual(errors, [])

    def test_total_line_and_binary_units(self):
        single(self.dir, "a.torrent", 3 * GiB)
        multi(self.dir, "b.torrent", [GiB // 2, GiB // 2])
        rc, out, _ = self.run_main([str(self.dir)])
        self.assertEqual(rc, 0)
        lines = out.strip().splitlines()
        self.assertIn("3.00 GiB  a.torrent", lines[0])
        self.assertIn("1.00 GiB  b.torrent", lines[1])
        self.assertIn("4.00 GiB  TOTAL (2 torrents)", lines[-1])

    def test_non_torrent_files_ignored(self):
        single(self.dir, "a.torrent", GiB)
        (self.dir / "a.iso").write_bytes(b"junk")
        rows, _ = ts.collect(self.dir)
        self.assertEqual(len(rows), 1)

    def test_corrupt_torrent_reported_not_fatal(self):
        single(self.dir, "ok.torrent", GiB)
        (self.dir / "bad.torrent").write_bytes(b"not bencode")
        rc, out, err = self.run_main([str(self.dir)])
        self.assertEqual(rc, 1)
        self.assertIn("ok.torrent", out)
        self.assertIn("TOTAL (1 torrents)", out)
        self.assertIn("parse error: bad.torrent", err)

    def test_empty_dir(self):
        rc, out, _ = self.run_main([str(self.dir)])
        self.assertEqual(rc, 0)
        self.assertIn("0.00 GiB  TOTAL (0 torrents)", out)

    def test_bad_args(self):
        rc, _, err = self.run_main([str(self.dir / "missing")])
        self.assertEqual(rc, 1)
        self.assertIn("not a directory", err)
        rc, _, _ = self.run_main(["a", "b"])
        self.assertEqual(rc, 2)


if __name__ == "__main__":
    unittest.main()
