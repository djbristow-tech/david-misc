#!/usr/bin/env python3
import io
import os
import tempfile
import unittest
from unittest import mock
from contextlib import redirect_stdout, redirect_stderr
from pathlib import Path

import torrent_payload_audit as tpa


def _bencode(v):
    if isinstance(v, bytes):
        return f"{len(v)}:".encode() + v
    if isinstance(v, str):
        b = v.encode("utf-8")
        return f"{len(b)}:".encode() + b
    if isinstance(v, int):
        return f"i{v}e".encode()
    if isinstance(v, list):
        return b"l" + b"".join(_bencode(x) for x in v) + b"e"
    if isinstance(v, dict):
        parts = [b"d"]
        for k in sorted(v):
            kb = k if isinstance(k, bytes) else k.encode("utf-8")
            parts.append(f"{len(kb)}:".encode() + kb)
            parts.append(_bencode(v[k]))
        parts.append(b"e")
        return b"".join(parts)
    raise TypeError(type(v))


def _write_single_torrent(directory: Path, filename: str, name: str, length: int = 1024) -> Path:
    info = {b"name": name.encode(), b"length": length, b"piece length": 16384, b"pieces": b"\x00" * 20}
    meta = {b"info": info}
    path = directory / filename
    path.write_bytes(_bencode(meta))
    return path


def _write_multi_torrent(
    directory: Path,
    filename: str,
    name: str,
    files: list[tuple[list[str], int]],
) -> Path:
    file_entries = [{b"length": length, b"path": [seg.encode() for seg in parts]} for parts, length in files]
    info = {b"name": name.encode(), b"files": file_entries, b"piece length": 16384, b"pieces": b"\x00" * 20}
    meta = {b"info": info}
    path = directory / filename
    path.write_bytes(_bencode(meta))
    return path


def _run_audit(directory: Path) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        rc = tpa.audit(directory)
    return rc, out.getvalue(), err.getvalue()


class HumanSizeTests(unittest.TestCase):
    def test_uses_binary_iec_labels(self) -> None:
        self.assertEqual(tpa.human_size(512), "512 B")
        self.assertEqual(tpa.human_size(1536), "1.5 KiB")
        self.assertEqual(tpa.human_size(2 * 1024**2), "2.0 MiB")
        self.assertEqual(tpa.human_size(3 * 1024**3), "3.00 GiB")

    def test_gib_threshold_uses_1024_not_1000(self) -> None:
        just_under = 1024**3 - 1
        self.assertTrue(tpa.human_size(just_under).endswith(" MiB"))
        self.assertTrue(tpa.human_size(1024**3).endswith(" GiB"))


class AuditTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_good_single_file_pair_is_clean(self) -> None:
        _write_single_torrent(self.dir, "demo.iso.torrent", "demo.iso")
        (self.dir / "demo.iso").write_bytes(b"x" * 4)
        rc, stdout, _ = _run_audit(self.dir)
        self.assertEqual(rc, 0, stdout)
        self.assertIn("=== TORRENTS WITHOUT PAYLOAD ===\n  (none)", stdout)
        self.assertIn("=== PAYLOADS WITHOUT MATCHING TORRENT ===\n  (none)", stdout)
        self.assertNotIn("TYPE MISMATCH", stdout)

    def test_good_multi_file_pair_is_clean(self) -> None:
        _write_multi_torrent(self.dir, "demo.torrent", "demo", [(["a.iso"], 1), (["sub", "b.iso"], 2)])
        payload = self.dir / "demo"
        payload.mkdir()
        (payload / "a.iso").write_bytes(b"1")
        (payload / "sub").mkdir()
        (payload / "sub" / "b.iso").write_bytes(b"22")
        rc, stdout, _ = _run_audit(self.dir)
        self.assertEqual(rc, 0, stdout)
        self.assertNotIn("TYPE MISMATCH", stdout)

    def test_single_file_slash_in_name_matches_client_flattened_name(self) -> None:
        # Same sanitization for symmetry with the multi-file case below.
        _write_single_torrent(self.dir, "weird.torrent", "weird/name.iso")
        (self.dir / "weirdname.iso").write_bytes(b"x" * 4)
        rc, stdout, _ = _run_audit(self.dir)
        self.assertEqual(rc, 0, stdout)
        self.assertIn("=== TORRENTS WITHOUT PAYLOAD ===\n  (none)", stdout)
        self.assertIn("=== PAYLOADS WITHOUT MATCHING TORRENT ===\n  (none)", stdout)

    def test_multi_file_slash_in_name_matches_client_flattened_dir(self) -> None:
        # Real-world case: Haiku's own official torrent names itself
        # "Haiku R1/beta6 (x86_64)". qBittorrent/libtorrent strips the `/`
        # outright when creating the directory (confirmed empirically) rather
        # than nesting two directory levels — audit() must look in the same
        # flattened place the client does, on both sides (expected_payloads
        # for orphan-detection, and the missing-payload existence check).
        name = "Haiku R1/beta6 (x86_64)"
        _write_multi_torrent(self.dir, "haiku.torrent", name, [(["haiku-r1beta6-x86_64-anyboot.iso"], 5)])
        flattened = self.dir / "Haiku R1beta6 (x86_64)"
        flattened.mkdir()
        (flattened / "haiku-r1beta6-x86_64-anyboot.iso").write_bytes(b"12345")
        rc, stdout, _ = _run_audit(self.dir)
        self.assertEqual(rc, 0, stdout)
        self.assertIn("=== TORRENTS WITHOUT PAYLOAD ===\n  (none)", stdout)
        self.assertIn("=== PAYLOADS WITHOUT MATCHING TORRENT ===\n  (none)", stdout)

    def test_missing_payload_is_reported(self) -> None:
        _write_single_torrent(self.dir, "ghost.iso.torrent", "ghost.iso")
        # No corresponding ghost.iso on disk.
        rc, stdout, _ = _run_audit(self.dir)
        self.assertEqual(rc, 1)
        self.assertIn("ghost.iso.torrent", stdout)
        self.assertIn("ghost.iso", stdout)
        self.assertIn("(single-file)", stdout)

    def test_orphan_payload_is_reported(self) -> None:
        # File on disk with no torrent claiming it.
        (self.dir / "stray.iso").write_bytes(b"stray")
        rc, stdout, _ = _run_audit(self.dir)
        self.assertEqual(rc, 1)
        self.assertIn("stray.iso", stdout)
        self.assertIn("file,", stdout)

    def test_parse_failure_is_reported(self) -> None:
        (self.dir / "broken.torrent").write_bytes(b"not bencoded data")
        rc, stdout, _ = _run_audit(self.dir)
        self.assertEqual(rc, 1)
        self.assertIn("TORRENTS THAT FAILED TO PARSE", stdout)
        self.assertIn("broken.torrent", stdout)

    def test_ignored_noise_does_not_become_orphan(self) -> None:
        # qBittorrent partial + fastresume + dotfile + cache file should be skipped.
        (self.dir / "linux.iso.!qB").write_bytes(b"partial")
        (self.dir / "session.fastresume").write_bytes(b"resume")
        (self.dir / ".torrent_freshness_cache.json").write_bytes(b"{}")
        (self.dir / ".DS_Store").write_bytes(b"\x00")
        rc, stdout, _ = _run_audit(self.dir)
        self.assertEqual(rc, 0, stdout)
        self.assertIn("=== PAYLOADS WITHOUT MATCHING TORRENT ===\n  (none)", stdout)

    def test_single_file_torrent_pointing_to_directory_is_type_mismatch(self) -> None:
        _write_single_torrent(self.dir, "weird.torrent", "weird")
        (self.dir / "weird").mkdir()  # wrong: single-file torrent expects a file
        rc, stdout, _ = _run_audit(self.dir)
        self.assertEqual(rc, 1)
        self.assertIn("TYPE MISMATCH", stdout)
        self.assertIn("expected file, found directory", stdout)

    def test_multi_file_torrent_pointing_to_file_is_type_mismatch(self) -> None:
        _write_multi_torrent(self.dir, "bundle.torrent", "bundle", [(["a.iso"], 1)])
        (self.dir / "bundle").write_bytes(b"oops, single file instead of dir")
        rc, stdout, _ = _run_audit(self.dir)
        self.assertEqual(rc, 1)
        self.assertIn("TYPE MISMATCH", stdout)
        self.assertIn("expected directory, found file", stdout)

    def test_unsafe_name_with_path_traversal_is_rejected(self) -> None:
        _write_single_torrent(self.dir, "evil.torrent", "../escape.iso")
        # Even if a file happens to exist at ../escape.iso, the audit must not
        # consider this a valid pairing (so no missing/orphan based on it).
        rc, stdout, _ = _run_audit(self.dir)
        self.assertEqual(rc, 1)
        self.assertIn("TORRENTS THAT FAILED TO PARSE", stdout)
        self.assertIn("unsafe name", stdout)

    def test_unsafe_name_with_absolute_path_is_rejected(self) -> None:
        _write_single_torrent(self.dir, "abs.torrent", "/etc/passwd")
        rc, stdout, _ = _run_audit(self.dir)
        self.assertEqual(rc, 1)
        self.assertIn("unsafe name", stdout)

    def test_is_unsafe_name_helper(self) -> None:
        self.assertTrue(tpa.is_unsafe_name(""))
        self.assertTrue(tpa.is_unsafe_name(".."))
        self.assertTrue(tpa.is_unsafe_name("../x"))
        self.assertTrue(tpa.is_unsafe_name("a\\b"))
        self.assertTrue(tpa.is_unsafe_name("C:foo"))
        self.assertFalse(tpa.is_unsafe_name("demo.iso"))
        self.assertFalse(tpa.is_unsafe_name("OpenBSD-7.9-amd64-USB.img"))

    def test_is_unsafe_name_allows_cosmetic_embedded_slash(self) -> None:
        # Haiku's own official torrents name themselves "Haiku R1/beta6
        # (x86_64)" — a bare embedded separator with no traversal intent must
        # be allowed, matching the per-segment standard already applied to
        # info.files[] path segments in unsafe_files_path.
        self.assertFalse(tpa.is_unsafe_name("a/b"))
        self.assertFalse(tpa.is_unsafe_name("Haiku R1/beta6 (x86_64)"))

    def test_is_unsafe_name_still_rejects_slash_traversal_variants(self) -> None:
        self.assertTrue(tpa.is_unsafe_name("a/../b"))       # .. segment
        self.assertTrue(tpa.is_unsafe_name("a/./b"))        # . segment
        self.assertTrue(tpa.is_unsafe_name("a//b"))         # empty segment
        self.assertTrue(tpa.is_unsafe_name("a/"))           # trailing empty segment
        self.assertTrue(tpa.is_unsafe_name("/etc/passwd"))  # leading separator: pathlib's
                                                             # `/` op would discard the base
        self.assertTrue(tpa.is_unsafe_name("//etc/passwd"))

    def test_non_directory_target_returns_error(self) -> None:
        bogus = self.dir / "does_not_exist"
        rc, _, stderr = _run_audit(bogus)
        self.assertEqual(rc, 2)
        self.assertIn("not a directory", stderr)

    def test_symlinked_single_file_payload_is_refused(self) -> None:
        _write_single_torrent(self.dir, "linked.torrent", "linked.iso")
        # Real file outside the audit dir, then a symlink inside pointing at it.
        with tempfile.NamedTemporaryFile(delete=False) as outside:
            outside.write(b"escape")
            outside_path = outside.name
        try:
            os.symlink(outside_path, self.dir / "linked.iso")
            rc, stdout, _ = _run_audit(self.dir)
            self.assertEqual(rc, 1)
            self.assertIn("SYMLINK PAYLOAD", stdout)
            self.assertIn("refusing to follow", stdout)
            self.assertIn(outside_path, stdout)
            # And it must NOT be classified as a clean single-file pairing or
            # as a type mismatch (the symlink branch should short-circuit).
            self.assertNotIn("TYPE MISMATCH", stdout)
        finally:
            os.unlink(outside_path)

    def test_symlinked_multi_file_payload_is_refused(self) -> None:
        _write_multi_torrent(self.dir, "bundle.torrent", "bundle", [(["a.iso"], 1)])
        with tempfile.TemporaryDirectory() as outside_dir:
            os.symlink(outside_dir, self.dir / "bundle")
            rc, stdout, _ = _run_audit(self.dir)
            self.assertEqual(rc, 1)
            self.assertIn("SYMLINK PAYLOAD", stdout)
            self.assertIn(outside_dir, stdout)

    def test_broken_symlink_is_refused_as_symlink_payload(self) -> None:
        # Check symlinks before exists(): exists() follows the link, so a dangling
        # symlink would otherwise be misclassified as missing.
        _write_single_torrent(self.dir, "ghost.torrent", "ghost.iso")
        os.symlink("/this/path/does/not/exist", self.dir / "ghost.iso")
        rc, stdout, _ = _run_audit(self.dir)
        self.assertEqual(rc, 1)
        self.assertIn("SYMLINK PAYLOAD", stdout)
        self.assertIn("ghost.torrent", stdout)
        self.assertIn("/this/path/does/not/exist", stdout)

    def test_payload_state_classifies_each_kind_with_one_lstat(self) -> None:
        (self.dir / "f.iso").write_bytes(b"x")
        (self.dir / "d").mkdir()
        os.symlink(self.dir / "f.iso", self.dir / "link")
        os.symlink(self.dir / "nowhere", self.dir / "dangling")
        os.mkfifo(self.dir / "pipe")
        self.assertEqual(tpa.payload_state(self.dir / "f.iso"), ("file", None))
        self.assertEqual(tpa.payload_state(self.dir / "d"), ("dir", None))
        self.assertEqual(tpa.payload_state(self.dir / "link"), ("symlink", str(self.dir / "f.iso")))
        self.assertEqual(tpa.payload_state(self.dir / "dangling"), ("symlink", str(self.dir / "nowhere")))
        self.assertEqual(tpa.payload_state(self.dir / "absent"), ("missing", None))
        self.assertEqual(tpa.payload_state(self.dir / "f.iso" / "under-a-file"), ("missing", None))
        self.assertEqual(tpa.payload_state(self.dir / "pipe"), ("other", None))
        with mock.patch.object(tpa.os, "lstat", side_effect=PermissionError(13, "denied")):
            with self.assertRaises(PermissionError):
                tpa.payload_state(self.dir / "f.iso")

    def test_fifo_payload_reported_as_type_mismatch_like_before(self) -> None:
        _write_single_torrent(self.dir, "p.torrent", "p.iso")
        os.mkfifo(self.dir / "p.iso")
        rc, stdout, _ = _run_audit(self.dir)
        self.assertEqual(rc, 1)
        self.assertIn("expected file, found directory", stdout)

    def test_parallel_audit_matches_sequential_audit(self) -> None:
        # Every outcome at once: good single/multi, missing, symlink, dangling,
        # type mismatches, parse failure, unsafe name and an orphan payload.
        for i in range(12):
            _write_single_torrent(self.dir, f"ok{i:02}.torrent", f"ok{i:02}.iso")
            (self.dir / f"ok{i:02}.iso").write_bytes(b"x")
        _write_multi_torrent(self.dir, "multi.torrent", "multi", [(["a"], 1)])
        (self.dir / "multi").mkdir()
        _write_single_torrent(self.dir, "gone.torrent", "gone.iso")
        _write_single_torrent(self.dir, "lnk.torrent", "lnk.iso")
        os.symlink("/etc/hostname", self.dir / "lnk.iso")
        _write_single_torrent(self.dir, "dang.torrent", "dang.iso")
        os.symlink(self.dir / "nowhere", self.dir / "dang.iso")
        _write_single_torrent(self.dir, "isdir.torrent", "isdir.iso")
        (self.dir / "isdir.iso").mkdir()
        _write_multi_torrent(self.dir, "isfile.torrent", "isfile", [(["a"], 1)])
        (self.dir / "isfile").write_bytes(b"x")
        (self.dir / "broken.torrent").write_bytes(b"d4:info")
        _write_single_torrent(self.dir, "evil.torrent", "../evil")
        (self.dir / "orphan.iso").write_bytes(b"x" * 10)
        with mock.patch.object(tpa, "READ_WORKERS", 1):
            sequential = _run_audit(self.dir)
        parallel = _run_audit(self.dir)
        self.assertEqual(parallel, sequential)
        out = parallel[1]
        for expected in ("gone.iso", "symlink -> /etc/hostname", "dang.iso", "expected file, found directory",
                         "expected directory, found file", "broken.torrent", "unsafe name", "orphan.iso"):
            self.assertIn(expected, out)

    def test_dir_size_returns_total_and_truncation_flag(self) -> None:
        # Small tree: total > 0, truncated=False.
        tree = self.dir / "tree"
        tree.mkdir()
        (tree / "a").write_bytes(b"x" * 100)
        (tree / "b").write_bytes(b"y" * 50)
        total, truncated = tpa.dir_size(tree)
        self.assertEqual(total, 150)
        self.assertFalse(truncated)

    def test_dir_size_time_cap_marks_truncated(self) -> None:
        # A zero-second cap forces the truncation branch on the first iteration.
        tree = self.dir / "tree"
        tree.mkdir()
        (tree / "a").write_bytes(b"x" * 100)
        (tree / "b").write_bytes(b"y" * 50)
        total, truncated = tpa.dir_size(tree, max_seconds=0.0)
        self.assertTrue(truncated)
        # Total may be partial — anything from 0 to full is acceptable, but
        # must not exceed the real total.
        self.assertLessEqual(total, 150)

    def test_truncated_bencode_does_not_crash(self) -> None:
        # A length-prefix that promises more bytes than exist used to raise
        # IndexError out of `bdecode` and propagate past parse_torrent's narrow
        # except clause. Must now be caught and reported as a parse failure.
        (self.dir / "truncated.torrent").write_bytes(b"d4:infod4:name5:abce")  # `5:abc` is short
        rc, stdout, _ = _run_audit(self.dir)
        self.assertEqual(rc, 1)
        self.assertIn("TORRENTS THAT FAILED TO PARSE", stdout)
        self.assertIn("truncated.torrent", stdout)

    def test_bdecode_truncated_byte_string_raises(self) -> None:
        # A byte string promising more bytes than remain must fail loudly rather
        # than silently returning a short slice (which would yield a wrong name
        # and an offset past the end). Length 5 declared, only 3 bytes follow.
        with self.assertRaises(ValueError):
            tpa.bdecode(b"5:abc")

    def test_unsafe_name_with_null_byte_is_rejected(self) -> None:
        _write_single_torrent(self.dir, "nullbyte.torrent", "evil\x00.iso")
        rc, stdout, _ = _run_audit(self.dir)
        self.assertEqual(rc, 1)
        self.assertIn("unsafe name", stdout)

    def test_is_unsafe_name_helper_null_byte(self) -> None:
        self.assertTrue(tpa.is_unsafe_name("evil\x00.iso"))

    def test_multi_file_path_with_parent_segment_is_rejected(self) -> None:
        # info.name is innocent, but a `path: ["..", "escape.iso"]` entry
        # would resolve outside the root directory. Must be flagged as unsafe
        # at parse time, never make it to the existence check.
        _write_multi_torrent(self.dir, "evil.torrent", "bundle", [(["..", "escape.iso"], 1)])
        # Even create the legitimate root directory — the unsafe sub-path
        # should still be caught regardless of whether the root exists.
        (self.dir / "bundle").mkdir()
        rc, stdout, _ = _run_audit(self.dir)
        self.assertEqual(rc, 1)
        self.assertIn("TORRENTS THAT FAILED TO PARSE", stdout)
        self.assertIn("unsafe path in info.files", stdout)
        # The legitimate `bundle/` is now an orphan because the torrent failed
        # to parse (no expected_payload was registered). That's by design.
        self.assertIn("bundle", stdout)

    def test_multi_file_path_with_separator_is_rejected(self) -> None:
        _write_multi_torrent(self.dir, "evil2.torrent", "bundle2", [(["sub/x.iso"], 1)])
        rc, stdout, _ = _run_audit(self.dir)
        self.assertEqual(rc, 1)
        self.assertIn("unsafe path in info.files", stdout)

    def test_unsafe_files_path_helper(self) -> None:
        # Direct tests for the parser-internal helper.
        self.assertIsNone(tpa.unsafe_files_path([{b'path': [b'a', b'b.iso'], b'length': 1}]))
        self.assertEqual(tpa.unsafe_files_path([{b'path': [b'..', b'x'], b'length': 1}]), "..")
        self.assertEqual(tpa.unsafe_files_path([{b'path': [b'a/b'], b'length': 1}]), "a/b")
        self.assertEqual(tpa.unsafe_files_path([{b'path': [b'evil\x00'], b'length': 1}]), "evil\x00")
        # Non-bytes segment is itself unsafe; returned with a typed marker.
        self.assertEqual(
            tpa.unsafe_files_path([{b'path': [123], b'length': 1}]),
            "<non-bytes:123>",
        )
        # Bad shape — None means "nothing to flag" since we never reached an entry.
        self.assertIsNone(tpa.unsafe_files_path(None))
        self.assertIsNone(tpa.unsafe_files_path([]))


if __name__ == "__main__":
    unittest.main()
