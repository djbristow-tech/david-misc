#!/usr/bin/env python3
"""Tests for torrent_verify.py.

Network resolvers are exercised with http_get monkeypatched to canned responses,
so nothing here touches the network. verify_torrent's status logic is exercised
with real temp .torrent + payload files and official_checksum stubbed.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import torrent_verify as tv

# Never let a test start the real powershell.exe: hash in-process by default, and
# point POWERSHELL at a path that can't exist in case something (main() resets
# HASH_BACKEND from --hasher) turns "auto" back on. The Windows-hasher tests mock
# subprocess.Popen.
_REAL_HASH_BACKEND = tv.HASH_BACKEND
_REAL_POWERSHELL = tv.POWERSHELL


def setUpModule() -> None:
    tv.HASH_BACKEND = "linux"
    tv.POWERSHELL = "/nonexistent/torrent-verify-test/powershell.exe"
    tv._fetch_cache = None   # canned http_get responses must never be shared across tests


def tearDownModule() -> None:
    tv.HASH_BACKEND = _REAL_HASH_BACKEND
    tv.POWERSHELL = _REAL_POWERSHELL


def bencode(obj) -> bytes:
    if isinstance(obj, bool):
        raise TypeError("bool not bencodable")
    if isinstance(obj, int):
        return b"i" + str(obj).encode() + b"e"
    if isinstance(obj, bytes):
        return str(len(obj)).encode() + b":" + obj
    if isinstance(obj, str):
        return bencode(obj.encode())
    if isinstance(obj, list):
        return b"l" + b"".join(bencode(x) for x in obj) + b"e"
    if isinstance(obj, dict):
        out = b"d"
        for k in sorted(obj):
            kk = k if isinstance(k, bytes) else k.encode()
            out += bencode(kk) + bencode(obj[k])
        return out + b"e"
    raise TypeError(f"cannot bencode {type(obj)}")


def write_torrent(path: Path, name: str, *, length: int | None = None, files=None) -> None:
    info = {b"name": name.encode(), b"piece length": 262144, b"pieces": b"\x00" * 20}
    if files is not None:
        info[b"files"] = files
    elif length is not None:
        info[b"length"] = length
    path.write_bytes(bencode({b"info": info, b"announce": b"http://tracker"}))


class FileHashTests(unittest.TestCase):
    def test_sha256_and_sha1(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "f.bin"
            content = b"the quick brown fox" * 1000
            p.write_bytes(content)
            self.assertEqual(tv.file_hash(p, "sha256"), hashlib.sha256(content).hexdigest())
            self.assertEqual(tv.file_hash(p, "sha1"), hashlib.sha1(content).hexdigest())

    def test_progress_reports_running_total(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "f.bin"
            p.write_bytes(b"a" * (1024 * 1024 + 5))
            seen = []
            tv.file_hash(p, "sha256", seen.append)
            self.assertEqual(seen, [1024 * 1024, 1024 * 1024 + 5])


MOUNTS = (
    "none / ext4 rw,relatime 0 0\n"
    "drivers /usr/lib/wsl/drivers 9p ro,aname=drivers;fmask=222 0 0\n"
    "C:\\134 /mnt/c 9p rw,noatime,aname=drvfs;path=C:\\;uid=1000;symlinkroot=/mnt/ 0 0\n"
    "D:\\134 /mnt/d 9p rw,noatime,aname=drvfs;path=D:\\;uid=1000;symlinkroot=/mnt/ 0 0\n"
    "E:\\134 /mnt/my\\040drive 9p rw,aname=drvfs;path=E:\\ 0 0\n"
)


class FakePopen:
    """Stands in for subprocess.Popen(powershell.exe ...): canned stdout lines."""
    def __init__(self, lines, rc=0, stderr=""):
        self._lines, self._rc, self._stderr = lines, rc, stderr
        self.args = self.kwargs = None

    def __call__(self, args, **kwargs):
        self.args, self.kwargs = args, kwargs
        self.stdout = iter(line + "\n" for line in self._lines)
        self.stderr = mock.Mock(read=mock.Mock(return_value=self._stderr))
        return self

    def wait(self):
        return self._rc

    def poll(self):
        return self._rc


class WindowsHasherTests(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.mounts = Path(d.name) / "mounts"
        self.mounts.write_text(MOUNTS)
        self.sha = hashlib.sha256(b"x").hexdigest()

    def test_drvfs_mounts_parsed_and_unescaped(self):
        self.assertEqual(tv.drvfs_mounts(str(self.mounts)),
                         [("/mnt/c", "C:\\"), ("/mnt/d", "D:\\"), ("/mnt/my drive", "E:\\")])

    def test_windows_path_for(self):
        m = str(self.mounts)
        with mock.patch("os.path.realpath", side_effect=lambda p: str(p)):
            self.assertEqual(tv.windows_path_for("/mnt/d/Downloads/Torrents/a b.iso", m),
                             "D:\\Downloads\\Torrents\\a b.iso")
            self.assertEqual(tv.windows_path_for("/mnt/my drive/x.iso", m), "E:\\x.iso")
            self.assertIsNone(tv.windows_path_for("/mnt/dd/x.iso", m))   # prefix, not a mount
            self.assertIsNone(tv.windows_path_for("/home/u/x.iso", m))

    def _hash(self, fake, algo="sha256", progress=None):
        with mock.patch("os.path.realpath", side_effect=lambda p: str(p)), \
                mock.patch("subprocess.Popen", fake):
            return tv.windows_file_hash("/mnt/d/T/it's $(x).iso", algo, progress,
                                        mounts_file=str(self.mounts))

    def test_digest_progress_and_no_path_in_command(self):
        fake = FakePopen(["P 33554432", "P 67108864", "H " + self.sha])
        seen = []
        self.assertEqual(self._hash(fake, progress=seen.append), self.sha)
        self.assertEqual(seen, [33554432, 67108864])
        self.assertEqual(fake.args[0], tv.POWERSHELL)   # the module-level setting, read per call
        self.assertIn("-EncodedCommand", fake.args)
        self.assertNotIn("it's", " ".join(fake.args))   # path travels in the environment
        env = fake.kwargs["env"]
        self.assertEqual(env["TV_HASH_PATH"], "D:\\T\\it's $(x).iso")
        self.assertEqual(env["TV_HASH_ALGO"], "SHA256")
        self.assertIn("TV_HASH_PATH", env["WSLENV"].split(":"))

    def test_existing_wslenv_is_kept(self):
        fake = FakePopen(["H " + self.sha])
        with mock.patch.dict("os.environ", {"WSLENV": "FOO/p"}):
            self._hash(fake)
        self.assertTrue(fake.kwargs["env"]["WSLENV"].startswith("FOO/p:"))

    def test_script_round_trips_through_encoding(self):
        import base64
        decoded = base64.b64decode(tv._PS_HASH_ENCODED).decode("utf-16-le")
        self.assertEqual(decoded, tv._PS_HASH_SCRIPT)
        self.assertIn("$env:TV_HASH_PATH", decoded)

    def test_powershell_error_line_becomes_unavailable(self):
        fake = FakePopen(["E Could not find file 'D:\\T\\x.iso'."], rc=1, stderr="#< CLIXML\n<Objs/>")
        with self.assertRaisesRegex(tv.WindowsHashUnavailable, "Could not find file"):
            self._hash(fake)

    def test_bad_or_missing_digest_is_unavailable(self):
        for lines, rc in ((["H xyz"], 0), ([], 0), (["H " + self.sha], 1), (["H " + self.sha[:-2]], 0)):
            with self.subTest(lines=lines, rc=rc), self.assertRaises(tv.WindowsHashUnavailable):
                self._hash(FakePopen(lines, rc=rc))

    def test_missing_powershell_is_unavailable(self):
        with self.assertRaisesRegex(tv.WindowsHashUnavailable, "can't run"):
            self._hash(mock.Mock(side_effect=FileNotFoundError(2, "No such file or directory")))

    def test_unsupported_algo_and_non_windows_path(self):
        with self.assertRaisesRegex(tv.WindowsHashUnavailable, "isn't supported"):
            self._hash(FakePopen([]), algo="blake2b")
        with mock.patch("os.path.realpath", side_effect=lambda p: str(p)), \
                self.assertRaisesRegex(tv.WindowsHashUnavailable, "not on a Windows drive"):
            tv.windows_file_hash("/home/u/x.iso", "sha256", mounts_file=str(self.mounts))

    def test_hash_file_falls_back_once_with_note_and_reset_progress(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "f.iso"
            p.write_bytes(b"payload")
            seen = []
            fail = mock.Mock(side_effect=tv.WindowsHashUnavailable("boom"))
            err = io.StringIO()
            with mock.patch.object(tv, "HASH_BACKEND", "auto"), \
                    mock.patch.object(tv, "_fallback_noted", False), \
                    mock.patch.object(tv, "windows_path_for", return_value="D:\\f.iso"), \
                    mock.patch.object(tv, "windows_file_hash", fail), \
                    contextlib.redirect_stderr(err):
                first = tv.hash_file(p, "sha256", seen.append)
                second = tv.hash_file(p, "sha256")
            want = hashlib.sha256(b"payload").hexdigest()
            self.assertEqual((first, second), (want, want))
            self.assertEqual(err.getvalue().count("Windows hashing unavailable (boom)"), 1)
            self.assertEqual(seen, [0, len(b"payload")])

    def test_hash_file_uses_windows_for_windows_paths_only(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "f.iso"
            p.write_bytes(b"payload")
            win = mock.Mock(return_value="windows-digest")
            with mock.patch.object(tv, "HASH_BACKEND", "auto"), \
                    mock.patch.object(tv, "windows_file_hash", win):
                with mock.patch.object(tv, "windows_path_for", return_value="D:\\f.iso"):
                    self.assertEqual(tv.hash_file(p, "sha256"), "windows-digest")
                with mock.patch.object(tv, "windows_path_for", return_value=None):
                    self.assertEqual(tv.hash_file(p, "sha256"), hashlib.sha256(b"payload").hexdigest())
            self.assertEqual(win.call_count, 1)

    def test_linux_backend_never_calls_windows(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "f.iso"
            p.write_bytes(b"payload")
            win = mock.Mock()
            with mock.patch.object(tv, "HASH_BACKEND", "linux"), \
                    mock.patch.object(tv, "windows_path_for", return_value="D:\\f.iso"), \
                    mock.patch.object(tv, "windows_file_hash", win):
                tv.hash_file(p, "sha256")
            win.assert_not_called()

    def test_tests_never_reach_real_powershell(self):
        self.assertTrue(tv.POWERSHELL.startswith("/nonexistent/"))


class ReadOnceTests(unittest.TestCase):
    """Each .torrent is read once (in parallel) and decoded once, with identical results."""
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.dir = Path(d.name)
        self.paths = []
        for i in range(12):
            t = self.dir / f"t{i}.torrent"
            write_torrent(t, f"img{i}.iso", length=10 + i)
            (self.dir / f"img{i}.iso").write_bytes(b"x" * (10 + i if i % 2 else 3))  # odd = complete
            self.paths.append(str(t))
        tv._decode_cached.cache_clear()

    def test_read_torrents_reads_all_and_skips_unreadable(self):
        missing = str(self.dir / "gone.torrent")
        cache = tv.read_torrents(self.paths + [missing])
        self.assertEqual(sorted(cache), sorted(self.paths))
        self.assertEqual(cache[self.paths[0]], Path(self.paths[0]).read_bytes())

    def test_results_match_reading_each_file_directly(self):
        cache = tv.read_torrents(self.paths)
        for t in self.paths:
            self.assertEqual(tv.payload_name(t, cache[t]), tv.payload_name(t))
        self.assertEqual(tv.planned_hash_bytes(self.paths, cache), tv.planned_hash_bytes(self.paths))
        self.assertEqual(tv.planned_hash_bytes(self.paths), sum(10 + i for i in range(12) if i % 2))

    def test_cached_bytes_are_decoded_once(self):
        cache = tv.read_torrents(self.paths)
        for t in self.paths:
            tv.payload_name(t, cache[t])
        tv.planned_hash_bytes(self.paths, cache)
        info = tv._decode_cached.cache_info()
        self.assertEqual((info.misses, info.hits), (len(self.paths), len(self.paths)))

    def test_verify_torrent_with_and_without_cached_bytes(self):
        cache = tv.read_torrents(self.paths)
        with mock.patch.object(tv, "official_checksum", return_value=None):
            for t in self.paths:
                self.assertEqual(tv.verify_torrent(t, data=cache[t]), tv.verify_torrent(t))

    def test_unreadable_torrent_reported_as_before(self):
        missing = str(self.dir / "gone.torrent")
        rows = tv.verify_torrent(missing, data=tv.read_torrents([missing]).get(missing))
        self.assertEqual(rows[0][1], "UNSAFE")
        self.assertIn("unparseable torrent", rows[0][2])


class FetchCacheTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(setattr, tv, "_fetch_cache", None)

    def test_off_by_default_refetches(self):
        self.assertIsNone(tv._fetch_cache)
        with mock.patch.object(tv, "http_get", return_value="body") as get:
            tv._fetch("https://x/SUMS")
            tv._fetch("https://x/SUMS")
        self.assertEqual(get.call_count, 2)

    def test_concurrent_requests_for_one_url_download_once(self):
        import threading
        tv._fetch_cache = {}
        gate = threading.Event()

        def slow_get(url, ua=False):
            gate.wait(2)
            return "body of " + url
        results = []
        with mock.patch.object(tv, "http_get", side_effect=slow_get) as get:
            threads = [threading.Thread(target=lambda: results.append(tv._fetch("https://x/SUMS")))
                       for _ in range(5)]
            for th in threads:
                th.start()
            gate.set()
            for th in threads:
                th.join(5)
            tv._fetch("https://x/OTHER")
        self.assertEqual(results, ["body of https://x/SUMS"] * 5)
        self.assertEqual(get.call_count, 2)   # SUMS once, OTHER once

    def test_failure_is_shared_not_retried_per_image(self):
        tv._fetch_cache = {}
        with mock.patch.object(tv, "http_get", side_effect=OSError("down")) as get:
            for _ in range(3):
                with self.assertRaises(tv.NoChecksumSource):
                    tv._fetch("https://x/SUMS", retries=2)
        self.assertEqual(get.call_count, 2)   # one fetch's two retries, then cached

    def test_main_turns_cache_off_afterwards(self):
        with tempfile.TemporaryDirectory() as d, \
                mock.patch("sys.argv", ["torrent_verify.py", "--torrent-dir", d, "--yaml"]), \
                contextlib.redirect_stdout(io.StringIO()):
            tv.main()
        self.assertIsNone(tv._fetch_cache)


class TimingSummaryTests(unittest.TestCase):
    def test_formats(self):
        self.assertEqual(tv.timing_summary(252, 371 * 2**30, 230),
                         "took 4m 12s; hashed 371.00 GiB in 3m 50s (1.61 GiB/s)")
        self.assertEqual(tv.timing_summary(3.4, 0, 0), "took 3s; nothing hashed")
        self.assertEqual(tv.timing_summary(5, 100, 0), "took 5s; hashed 100 B in 0s")

    def test_report_ends_with_timing_line(self):
        with tempfile.TemporaryDirectory() as d:
            t = Path(d) / "x.torrent"
            write_torrent(t, "x.iso", length=3)
            (Path(d) / "x.iso").write_bytes(b"abc")
            h = hashlib.sha256(b"abc").hexdigest()
            out = io.StringIO()
            with mock.patch.object(tv, "official_checksum", return_value=(h, "sha256", "src")), \
                    mock.patch("sys.argv", ["torrent_verify.py", "--torrent-dir", d, "--no-color"]), \
                    contextlib.redirect_stdout(out):
                tv.main()
            text = out.getvalue()
            self.assertRegex(text, r"took \d+s; hashed .+ in \d+s")
            yaml_out = io.StringIO()
            with mock.patch.object(tv, "official_checksum", return_value=(h, "sha256", "src")), \
                    mock.patch("sys.argv", ["torrent_verify.py", "--torrent-dir", d, "--yaml"]), \
                    contextlib.redirect_stdout(yaml_out):
                tv.main()
            self.assertNotIn("took ", yaml_out.getvalue())   # YAML stays diffable


class SizeOnNameLineTests(unittest.TestCase):
    def _run(self, d, *flags):
        out = io.StringIO()
        h = hashlib.sha256(b"x" * 2048).hexdigest()
        with mock.patch.object(tv, "official_checksum", return_value=(h, "sha256", "src")), \
                mock.patch("sys.argv", ["torrent_verify.py", "--torrent-dir", d, *flags]), \
                contextlib.redirect_stdout(out):
            tv.main()
        return out.getvalue()

    def _setup(self, d):
        write_torrent(Path(d) / "a.torrent", "a.iso", length=2048)
        (Path(d) / "a.iso").write_bytes(b"x" * 2048)
        write_torrent(Path(d) / "b.torrent", "b.iso", length=4096)
        (Path(d) / "b.iso").write_bytes(b"y" * 10)     # still downloading: no size shown

    def test_size_follows_name_and_not_detail(self):
        with tempfile.TemporaryDirectory() as d:
            self._setup(d)
            text = self._run(d, "--no-color")
            lines = text.splitlines()
            name_line = next(ln for ln in lines
                             if ln.rstrip().endswith("a.iso  " + tv.tpa.human_size(2048)))
            detail = lines[lines.index(name_line) + 1]
            self.assertEqual(detail.strip(), "sha256 matches official (src)")
            pending = next(ln for ln in lines if "b.iso" in ln)
            self.assertFalse(pending.rstrip().endswith("B"))   # no size on an incomplete image

    def test_size_is_bright_white_with_color(self):
        with tempfile.TemporaryDirectory() as d:
            self._setup(d)
            st = tv._styles(True)
            self.assertEqual(st["bright"], "\033[97m")
            self.assertEqual(tv._styles(False)["bright"], "")

    def test_yaml_carries_exact_size(self):
        with tempfile.TemporaryDirectory() as d:
            self._setup(d)
            text = self._run(d, "--yaml")
            self.assertIn("    size_bytes: 2048", text)
            self.assertEqual(text.count("size_bytes"), 1)    # not for the incomplete one
        self.assertNotIn("size_bytes", tv.emit_yaml([("x.iso", "SKIP", "d")], 1, {"SKIP": 1}))


class HasherDescriptionTests(unittest.TestCase):
    def setUp(self):
        saved = (tv.HASH_BACKEND, tv.POWERSHELL)
        self.addCleanup(lambda: (setattr(tv, "HASH_BACKEND", saved[0]),
                                 setattr(tv, "POWERSHELL", saved[1])))
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.mounts = str(Path(d.name) / "mounts")
        Path(self.mounts).write_text(MOUNTS)

    def test_linux_flag_wins(self):
        tv.HASH_BACKEND = "linux"
        self.assertIn("--hasher linux", tv.hasher_description("/mnt/d/x", mounts_file=self.mounts))

    def test_not_on_windows_drive(self):
        tv.HASH_BACKEND = "auto"
        self.assertIn("aren't on a Windows drive",
                      tv.hasher_description("/home/u/t", mounts_file=self.mounts))

    def test_powershell_missing(self):
        tv.HASH_BACKEND = "auto"
        tv.POWERSHELL = "/nonexistent/powershell.exe"
        with mock.patch("os.path.realpath", side_effect=lambda p: p):
            text = tv.hasher_description("/mnt/d/Downloads/Torrents", mounts_file=self.mounts)
        self.assertIn("not found", text)

    def test_powershell_used(self):
        tv.HASH_BACKEND = "auto"
        tv.POWERSHELL = "powershell.exe"
        with mock.patch("os.path.realpath", side_effect=lambda p: p), \
                mock.patch("shutil.which", return_value="/mnt/c/x/powershell.exe"):
            text = tv.hasher_description("/mnt/d/Downloads/Torrents", mounts_file=self.mounts)
        self.assertEqual(text, "hashing with Windows PowerShell (powershell.exe; "
                               "D:\\Downloads\\Torrents is on a Windows drive)")


class ChecksumPrefetcherTests(unittest.TestCase):
    def test_results_errors_and_unknown_names(self):
        def resolve(name):
            if name == "bad.iso":
                raise tv.NoChecksumSource("mirror down")
            return ("h-" + name, "sha256", "src")
        pf = tv.ChecksumPrefetcher(["a.iso", "bad.iso", "a.iso", "b.iso"], resolve, workers=3)
        self.assertEqual(pf.get("a.iso"), ("h-a.iso", "sha256", "src"))
        self.assertEqual(pf.get("b.iso"), ("h-b.iso", "sha256", "src"))
        with self.assertRaisesRegex(tv.NoChecksumSource, "mirror down"):
            pf.get("bad.iso")
        self.assertEqual(pf.get("late.iso"), ("h-late.iso", "sha256", "src"))  # not prefetched

    def test_on_done_reports_each_result_and_cannot_lose_it(self):
        import threading
        seen, lock = [], threading.Lock()

        def on_done(name, value, error):
            with lock:
                seen.append((name, value, type(error).__name__ if error else None))
            raise RuntimeError("hook bug")   # must not affect get()

        def resolve(name):
            if name == "down.iso":
                raise tv.NoChecksumSource("x")
            return None if name == "none.iso" else ("h", "sha256", "s")
        pf = tv.ChecksumPrefetcher(["ok.iso", "none.iso", "down.iso"], resolve, on_done=on_done)
        self.assertEqual(pf.get("ok.iso"), ("h", "sha256", "s"))
        self.assertIsNone(pf.get("none.iso"))
        with self.assertRaises(tv.NoChecksumSource):
            pf.get("down.iso")
        self.assertEqual(sorted(seen), [("down.iso", None, "NoChecksumSource"),
                                        ("none.iso", None, None),
                                        ("ok.iso", ("h", "sha256", "s"), None)])

    def test_each_name_resolved_once_in_order(self):
        seen = []
        pf = tv.ChecksumPrefetcher(["c", "a", "c", "b"], lambda n: seen.append(n) or n, workers=1)
        for n in ("c", "a", "b"):
            pf.get(n)
        self.assertEqual(seen, ["c", "a", "b"])

    def test_default_resolver_is_looked_up_at_call_time(self):
        with mock.patch.object(tv, "official_checksum", return_value=("h", "sha256", "s")):
            pf = tv.ChecksumPrefetcher(["x.iso"])
            self.assertEqual(pf.get("x.iso"), ("h", "sha256", "s"))

    def test_verify_torrent_uses_injected_checksum(self):
        with tempfile.TemporaryDirectory() as d:
            t = Path(d) / "x.torrent"
            write_torrent(t, "x.iso", length=3)
            (Path(d) / "x.iso").write_bytes(b"abc")
            h = hashlib.sha256(b"abc").hexdigest()
            with mock.patch.object(tv, "official_checksum", side_effect=AssertionError("not used")):
                rows = tv.verify_torrent(str(t), checksum=lambda n: (h, "sha256", "src"))
            self.assertEqual(rows[0][1], "OK")

    def test_ready_images_lists_only_complete_payloads(self):
        with tempfile.TemporaryDirectory() as d:
            done, partial, absent = (Path(d) / f"{n}.torrent" for n in ("done", "part", "gone"))
            write_torrent(done, "done.iso", length=3)
            write_torrent(partial, "part.iso", length=10)
            write_torrent(absent, "gone.iso", length=3)
            (Path(d) / "done.iso").write_bytes(b"abc")
            (Path(d) / "part.iso").write_bytes(b"ab")
            ready = tv.ready_images([str(done), str(partial), str(absent)])
            self.assertEqual(ready, {str(done): [("done.iso", 3)], str(partial): [], str(absent): []})


class ResolverDispatchTests(unittest.TestCase):
    def test_unknown_filename_returns_none(self):
        self.assertIsNone(tv.official_checksum("totally-unknown-distro-1.0-amd64.iso"))

    def test_each_resolver_ignores_other_distros(self):
        # An Arch filename must not be claimed by the nixos/popos/etc. resolvers.
        for resolver in (tv.resolve_nixos, tv.resolve_popos, tv.resolve_clonezilla):
            self.assertIsNone(resolver("archlinux-2026.06.01-x86_64.iso"))


class ResolverParseTests(unittest.TestCase):
    def test_nixos(self):
        h = "a" * 64
        name = "nixos-graphical-26.05.889.b51242d7d436-x86_64-linux.iso"
        with mock.patch.object(tv, "http_get", return_value=f"{h}  {name}\n") as g:
            got = tv.resolve_nixos(name)
        self.assertEqual(got[:2], (h, "sha256"))
        # channel 26.05, full release dir in the URL
        self.assertIn("/nixos/26.05/nixos-26.05.889.b51242d7d436/", g.call_args[0][0])

    def test_nixos_minimal_edition_also_matches(self):
        h = "b" * 64
        name = "nixos-minimal-26.05.889.b51242d7d436-x86_64-linux.iso"
        with mock.patch.object(tv, "http_get", return_value=f"{h}  {name}"):
            self.assertEqual(tv.resolve_nixos(name)[0], h)

    def test_arch_matches_version(self):
        h = "d" * 64
        payload = {"releases": [
            {"version": "2026.05.01", "sha256_sum": "0" * 64},
            {"version": "2026.06.01", "sha256_sum": h},
        ]}
        import json
        with mock.patch.object(tv, "http_get", return_value=json.dumps(payload)):
            got = tv.resolve_arch("archlinux-2026.06.01-x86_64.iso")
        self.assertEqual(got[:2], (h, "sha256"))

    def test_popos_finds_matching_line(self):
        h = "e" * 64
        name = "pop-os_24.04_amd64_nvidia_25.iso"
        body = f"{'1' * 64} *some-other.iso\n{h} *{name}\n"
        with mock.patch.object(tv, "http_get", return_value=body) as g:
            got = tv.resolve_popos(name)
        self.assertEqual(got[:2], (h, "sha256"))
        self.assertIn("/24.04/amd64/nvidia/25/SHA256SUMS", g.call_args[0][0])

    def test_clonezilla_md5_from_rss(self):
        h = "f" * 32
        name = "clonezilla-live-3.3.2-31-amd64.iso"
        rss = (
            "<item>"
            f"<link>https://sourceforge.net/.../{name}/download</link>"
            f'<media:content url="x"><media:hash algo="md5">{h}</media:hash></media:content>'
            "</item>"
        )
        with mock.patch.object(tv, "http_get", return_value=rss):
            got = tv.resolve_clonezilla(name)
        self.assertEqual(got[:2], (h, "md5"))

    def test_9front_routes_through_fetch_and_skips_failed_page(self):
        # Patching _fetch proves resolve_9front routes through it (not http_get); the
        # middle entry (a NoChecksumSource) proves a failed page is skipped, not fatal.
        name = "9front-11554.amd64.iso.gz"
        rss = ("<link>http://9front.org:80/releases/2026/02/01/0/</link>"
               "<link>http://9front.org:80/releases/2026/01/24/0/</link>")
        h = "b" * 64
        with mock.patch.object(tv, "_fetch",
                               side_effect=[rss, tv.NoChecksumSource("503"), f"{h}  {name}"]):
            got = tv.resolve_9front(name)
        self.assertEqual(got[:2], (h, "sha256"))

    def test_9front_detail_distinguishes_absent_vs_unreachable(self):
        name = "9front-11554.amd64.iso.gz"
        rss = "<link>http://9front.org:80/releases/2026/01/24/0/</link>"
        # absent: the page fetched fine, hash just isn't there
        with mock.patch.object(tv, "_fetch", side_effect=[rss, "no hash on this page"]):
            with self.assertRaises(tv.NoChecksumSource) as cm:
                tv.resolve_9front(name)
        self.assertIn("not in fetched", str(cm.exception))
        # unreachable: every page fetch failed transiently
        with mock.patch.object(tv, "_fetch", side_effect=[rss, tv.NoChecksumSource("503")]):
            with self.assertRaises(tv.NoChecksumSource) as cm:
                tv.resolve_9front(name)
        self.assertIn("unreachable", str(cm.exception))

    def test_endeavouros_prefers_sha512sum(self):
        h = "a" * 128
        name = "EndeavourOS_Titan-Nova-2026.08.15.iso"
        with mock.patch.object(tv, "_fetch", return_value=f"{h}  {name}") as f:
            got = tv.resolve_endeavouros(name)
        self.assertEqual(got[:2], (h, "sha512"))
        f.assert_called_once()
        self.assertTrue(f.call_args[0][0].endswith(".sha512sum"))

    def test_endeavouros_falls_back_to_bare_sha512(self):
        # Titan/Titan-Neo (2026) published as .sha512, not .sha512sum — the
        # resolver must fall back rather than give up after the first 404.
        h = "b" * 128
        name = "EndeavourOS_Titan-Neo-2026.04.27.iso"
        with mock.patch.object(tv, "_fetch",
                               side_effect=[tv.NoChecksumSource("404"), f"{h}  {name}"]) as f:
            got = tv.resolve_endeavouros(name)
        self.assertEqual(got[:2], (h, "sha512"))
        self.assertEqual(f.call_count, 2)
        self.assertTrue(f.call_args[0][0].endswith(".sha512"))

    def test_endeavouros_raises_when_both_missing(self):
        name = "EndeavourOS_Titan-Nova-2026.08.15.iso"
        with mock.patch.object(tv, "_fetch",
                               side_effect=[tv.NoChecksumSource("404"), tv.NoChecksumSource("404")]):
            with self.assertRaises(tv.NoChecksumSource):
                tv.resolve_endeavouros(name)

    def test_endeavouros_ignores_other_distros(self):
        self.assertIsNone(tv.resolve_endeavouros("archlinux-2026.06.01-x86_64.iso"))

    def test_recognized_but_missing_raises(self):
        # nixos filename but the .sha256 body has no hash -> NoChecksumSource (NOSRC),
        # which is distinct from "not my distro" (None).
        with mock.patch.object(tv, "http_get", return_value="not a hash"):
            with self.assertRaises(tv.NoChecksumSource):
                tv.resolve_nixos("nixos-graphical-26.05.889.b51242d7d436-x86_64-linux.iso")


class ParserHelperTests(unittest.TestCase):
    def test_matches_any_filter(self):
        self.assertTrue(tv.matches_any_filter("TrueNAS-SCALE-25.10.4.iso", ["truenas"]))
        self.assertTrue(tv.matches_any_filter("systemrescue-13.01-amd64.iso", ["truenas", "rescue"]))
        self.assertFalse(tv.matches_any_filter("archlinux-2026.06.01-x86_64.iso", ["truenas", "rescue"]))
        self.assertTrue(tv.matches_any_filter("archlinux-2026.06.01-x86_64.iso", []))

    def test_hash_bsd(self):
        txt = "SHA256 (other.iso) = " + "1" * 64 + "\nSHA256 (target.iso) = " + "a" * 64 + "\n"
        self.assertEqual(tv._hash_bsd(txt, "target.iso"), "a" * 64)
        self.assertIsNone(tv._hash_bsd(txt, "missing.iso"))

    def test_hash_gnu_plain_and_binary(self):
        self.assertEqual(tv._hash_gnu("b" * 64 + "  f.iso", "f.iso"), "b" * 64)
        self.assertEqual(tv._hash_gnu("c" * 128 + " *f.iso", "f.iso"), "c" * 128)

    def test_hash_gnu_length_filter_selects_algo(self):
        # Qubes DIGESTS-style: several algos for one file, no labels — pick by length.
        body = ("d" * 32 + " *f.iso\n" + "e" * 40 + " *f.iso\n"
                + "1" * 64 + " *f.iso\n" + "2" * 128 + " *f.iso\n")
        self.assertEqual(tv._hash_gnu(body, "f.iso", length=64), "1" * 64)
        self.assertEqual(tv._hash_gnu(body, "f.iso", length=128), "2" * 128)


class RpmFamilyResolverTests(unittest.TestCase):
    def test_fedora_builds_checksum_url_and_dir(self):
        h = "a" * 64
        name = "Fedora-KDE-Desktop-Live-44-1.7.x86_64.iso"
        body = f"SHA256 ({name}) = {h}\n"
        with mock.patch.object(tv, "http_get", return_value=body) as g:
            got = tv.resolve_fedora(name)
        self.assertEqual(got[:2], (h, "sha256"))
        url = g.call_args[0][0]
        self.assertIn("/releases/44/KDE/x86_64/iso/Fedora-KDE-44-1.7-x86_64-CHECKSUM", url)

    def test_fedora_server_naming(self):
        h = "b" * 64
        name = "Fedora-Server-dvd-x86_64-44-1.7.iso"
        with mock.patch.object(tv, "http_get", return_value=f"SHA256 ({name}) = {h}") as g:
            got = tv.resolve_fedora(name)
        self.assertEqual(got[0], h)
        self.assertIn("/Server/x86_64/iso/Fedora-Server-44-1.7-x86_64-CHECKSUM", g.call_args[0][0])

    def test_rocky_major_only_url(self):
        h = "c" * 64
        name = "Rocky-9.8-x86_64-dvd.iso"
        with mock.patch.object(tv, "http_get", return_value=f"SHA256 ({name}) = {h}") as g:
            got = tv.resolve_rocky(name)
        self.assertEqual(got[0], h)
        self.assertIn("/pub/rocky/9/isos/x86_64/CHECKSUM", g.call_args[0][0])

    def test_rocky_build_stamped_names(self):
        # Rocky 9.9/10.3 (2026-11) ISOs carry a build stamp; CHECKSUM lists those names.
        for name, major in (("Rocky-9.9-20261112.0-x86_64-dvd.iso", "9"),
                            ("Rocky-10.3-20261112.0-x86_64-dvd1.iso", "10"),
                            ("Rocky-10.3-20261112.0-aarch64-minimal.iso", "10")):
            arch = "aarch64" if "aarch64" in name else "x86_64"
            h = "d" * 64
            body = f"SHA256 (Rocky-{major}-latest-{arch}-dvd.iso) = {'0' * 64}\nSHA256 ({name}) = {h}\n"
            with self.subTest(name=name), mock.patch.object(tv, "http_get", return_value=body) as g:
                self.assertEqual(tv.resolve_rocky(name)[0], h)
                self.assertIn(f"/pub/rocky/{major}/isos/{arch}/CHECKSUM", g.call_args[0][0])
        self.assertIsNone(tv.resolve_rocky("Rocky-9.9-2026111.0-x86_64-dvd.iso"))  # not a stamp

    def test_qubes_picks_sha256_line(self):
        name = "Qubes-R4.3.0-x86_64.iso"
        body = ("0" * 32 + f" *{name}\n" + "9" * 64 + f" *{name}\n" + "8" * 128 + f" *{name}\n")
        with mock.patch.object(tv, "http_get", return_value=body):
            got = tv.resolve_qubes(name)
        self.assertEqual(got[:2], ("9" * 64, "sha256"))

    def test_mageia_sha512(self):
        h = "f" * 128
        name = "Mageia-9-x86_64.iso"
        with mock.patch.object(tv, "http_get", return_value=f"{h}  {name}\n"):
            got = tv.resolve_mageia(name)
        self.assertEqual(got[:2], (h, "sha512"))

    def test_rpm_resolvers_ignore_other_distros(self):
        for r in (tv.resolve_almalinux, tv.resolve_rocky, tv.resolve_fedora,
                  tv.resolve_mageia, tv.resolve_qubes):
            self.assertIsNone(r("debian-13.5.0-amd64-netinst.iso"))


class FetchRetryTests(unittest.TestCase):
    def test_retries_past_empty_200(self):
        with mock.patch.object(tv, "http_get", side_effect=["", "  \n", "deadbeef  f.iso"]):
            self.assertEqual(tv._fetch("u"), "deadbeef  f.iso")

    def test_all_empty_raises(self):
        with mock.patch.object(tv, "http_get", return_value=""):
            with self.assertRaises(tv.NoChecksumSource):
                tv._fetch("u", retries=2)


class DebFamilyResolverTests(unittest.TestCase):
    def test_debian_medium_selection(self):
        h = "a" * 64
        for fn, medium in [("debian-13.5.0-amd64-DVD-1.iso", "iso-dvd"),
                           ("debian-13.5.0-arm64-netinst.iso", "iso-cd")]:
            with mock.patch.object(tv, "http_get", return_value=f"{h}  {fn}") as g:
                got = tv.resolve_debian(fn)
            self.assertEqual(got[0], h)
            self.assertIn(f"/{medium}/SHA256SUMS", g.call_args[0][0])

    def test_ubuntu_flavor_url(self):
        h = "b" * 64
        name = "ubuntu-budgie-26.04-desktop-amd64.iso"
        with mock.patch.object(tv, "http_get", return_value=f"{h} *{name}") as g:
            got = tv.resolve_ubuntu_flavor(name)
        self.assertEqual(got[0], h)
        self.assertIn("/ubuntu-budgie/releases/26.04/release/SHA256SUMS", g.call_args[0][0])

    def test_parrot_picks_sha256_among_three(self):
        name = "Parrot-security-7.2_amd64.iso"
        body = ("0" * 32 + f"  {name}\n" + "1" * 64 + f"  {name}\n" + "2" * 128 + f"  {name}\n")
        with mock.patch.object(tv, "http_get", return_value=body):
            got = tv.resolve_parrot(name)
        self.assertEqual(got[:2], ("1" * 64, "sha256"))

    def test_neon_url_from_stamp(self):
        h = "c" * 64
        name = "neon-user-20260528-1324.iso"
        with mock.patch.object(tv, "http_get", return_value=f"{h} *{name}") as g:
            got = tv.resolve_neon(name)
        self.assertEqual(got[0], h)
        self.assertIn("/neon/images/user/current/neon-user-20260528-1324.sha256sum", g.call_args[0][0])

    def test_neon_desktop_url_from_stamp(self):
        h = "c" * 64
        name = "neon-user-desktop-20260617-1054.iso"
        with mock.patch.object(tv, "http_get", return_value=f"{h}  {name}") as g:
            got = tv.resolve_neon(name)
        self.assertEqual(got[0], h)
        self.assertIn(
            "/neon/images/desktop/user/20260617-1054/neon-user-desktop-20260617-1054.sha256sum",
            g.call_args[0][0],
        )

    def test_neon_desk_url_from_stamp(self):
        h = "d" * 64
        name = "neon-user-desk-20261016-0658.iso"
        with mock.patch.object(tv, "http_get", return_value=f"{h}  {name}") as g:
            got = tv.resolve_neon(name)
        self.assertEqual(got[0], h)
        self.assertIn(
            "/neon/images/desk/user/20261016-0658/neon-user-desk-20261016-0658.sha256sum",
            g.call_args[0][0],
        )


class MiscResolverTests(unittest.TestCase):
    def test_mx_desktop_dir_mapping(self):
        h = "d" * 64
        for fn, dirseg in [("MX-25.2_KDE_x64.iso", "/Final/KDE/"),
                           ("MX-25.2_Xfce_ahs_x64.iso", "/Final/Xfce/"),
                           ("MX-25.2_fluxbox_x64.iso", "/Final/Fluxbox/")]:
            with mock.patch.object(tv, "http_get", return_value=f"{h}  {fn}") as g:
                got = tv.resolve_mx(fn)
            self.assertEqual(got[0], h)
            self.assertIn(dirseg, g.call_args[0][0])

    def test_antix_major_only_version_uses_major_directory(self):
        h = "a" * 64
        name = "antiX-26_x64-full.iso"
        with mock.patch.object(tv, "http_get", return_value=f"{h}  {name}") as g:
            got = tv.resolve_antix(name)
        self.assertEqual(got[0], h)
        self.assertIn("/Final/antiX-26/", g.call_args[0][0])

    def test_antix_point_release_uses_point_release_directory(self):
        # SourceForge creates a separate top-level dir per point release
        # (antiX-26.1/, not nested under antiX-26/) — regression test for a bug
        # where the resolver's regex dropped the ".1" and always built the
        # major-only URL, 404ing the instant a point release shipped.
        h = "b" * 64
        name = "antiX-26.1_x64-full.iso"
        with mock.patch.object(tv, "http_get", return_value=f"{h}  {name}") as g:
            got = tv.resolve_antix(name)
        self.assertEqual(got[0], h)
        self.assertIn("/Final/antiX-26.1/", g.call_args[0][0])

    def test_freebsd_bsd_format_and_versioned_checksum(self):
        h = "e" * 64
        name = "FreeBSD-15.0-RELEASE-amd64-dvd1.iso"
        with mock.patch.object(tv, "http_get", return_value=f"SHA256 ({name}) = {h}") as g:
            got = tv.resolve_freebsd(name)
        self.assertEqual(got[:2], (h, "sha256"))
        self.assertIn("/ISO-IMAGES/15.0/CHECKSUM.SHA256-FreeBSD-15.0-RELEASE-amd64", g.call_args[0][0])

    def test_netbsd_sha512_bsd(self):
        h = "f" * 128
        name = "NetBSD-10.1-amd64.iso"
        with mock.patch.object(tv, "http_get", return_value=f"SHA512 ({name}) = {h}"):
            got = tv.resolve_netbsd(name)
        self.assertEqual(got[:2], (h, "sha512"))

    def test_netbsd_install_image_sha512_bsd(self):
        h = "e" * 128
        name = "NetBSD-11.0-amd64-install.img.gz"
        with mock.patch.object(tv, "http_get", return_value=f"SHA512 ({name}) = {h}"):
            got = tv.resolve_netbsd(name)
        self.assertEqual(got[:2], (h, "sha512"))

    def test_cachyos_desktop_sha256_gnu(self):
        h = "c" * 64
        name = "cachyos-desktop-linux-260809.iso"
        with mock.patch.object(tv, "http_get", return_value=f"{h}  {name}") as g:
            got = tv.resolve_cachyos(name)
        self.assertEqual(got[:2], (h, "sha256"))
        self.assertIn("/ISO/desktop/260809/", g.call_args[0][0])

    def test_kaos_sha256_from_download_page(self):
        h = "2" * 64
        name = "KaOS-2026.09-x86_64.iso"
        page = f'<span> SHA256SUM KaOS 2026.09 </span> <span class="text-yellow-500">\n{h}\n</span>'
        with mock.patch.object(tv, "http_get", return_value=page) as g:
            got = tv.resolve_kaos(name)
        self.assertEqual(got[:2], (h, "sha256"))
        # kaosx.us 403s urllib's default UA specifically (bare/curl UA is fine) —
        # regression guard for that ua=True requirement.
        self.assertTrue(g.call_args.kwargs.get("ua"))

    def test_kaos_ignores_other_version(self):
        page = '<span> SHA256SUM KaOS 2026.08 </span> <span class="text-yellow-500">\n' + "a" * 64 + '\n</span>'
        with mock.patch.object(tv, "http_get", return_value=page):
            with self.assertRaises(tv.NoChecksumSource):
                tv.resolve_kaos("KaOS-2026.09-x86_64.iso")

    def test_cachyos_ignores_handheld_edition(self):
        # Handheld was dropped 2026-09-30 after a checksum MISMATCH traced to the
        # community torrent's stale piece hashes (confirmed the origin ISO itself
        # was correct via direct HTTP fetch) — the resolver no longer claims to
        # cover it.
        self.assertIsNone(tv.resolve_cachyos("cachyos-handheld-linux-260628.iso"))

    def test_netbsd_dvd_sha512_bsd(self):
        h = "d" * 128
        name = "NetBSD-11.0-amd64-dvd.iso"
        with mock.patch.object(tv, "http_get", return_value=f"SHA512 ({name}) = {h}"):
            got = tv.resolve_netbsd(name)
        self.assertEqual(got[:2], (h, "sha512"))

    def test_netbsd_ignores_unrelated_filename(self):
        self.assertIsNone(tv.resolve_netbsd("NetBSD-11.0-amd64-live.img.gz"))

    def test_is_image_recognizes_img_gz(self):
        self.assertTrue(tv._is_image("NetBSD-11.0-amd64-install.img.gz"))

    def test_systemrescue_star_format(self):
        h = "1" * 64
        name = "systemrescue-13.00-amd64.iso"
        with mock.patch.object(tv, "http_get", return_value=f"{h} *{name}"):
            got = tv.resolve_systemrescue(name)
        self.assertEqual(got[0], h)

    def test_truenas_bare_hash_and_codename(self):
        h = "2" * 64
        name = "TrueNAS-SCALE-25.10.3.1.iso"
        with mock.patch.object(tv, "http_get", return_value=f"{h}\n") as g:
            got = tv.resolve_truenas(name)
        self.assertEqual(got[:2], (h, "sha256"))
        self.assertIn("/TrueNAS-SCALE-Goldeye/25.10.3.1/", g.call_args[0][0])

    def test_truenas_unknown_train_raises(self):
        with self.assertRaises(tv.NoChecksumSource):
            tv.resolve_truenas("TrueNAS-SCALE-99.99.0.iso")

    def test_raspios_variant_repo(self):
        h = "3" * 64
        for fn, repo in [("2026-04-21-raspios-trixie-arm64.img.xz", "raspios_arm64"),
                         ("2026-04-21-raspios-trixie-arm64-full.img.xz", "raspios_full_arm64"),
                         ("2026-04-21-raspios-trixie-arm64-lite.img.xz", "raspios_lite_arm64")]:
            with mock.patch.object(tv, "http_get", return_value=f"{h}  {fn}") as g:
                got = tv.resolve_raspios(fn)
            self.assertEqual(got[0], h)
            self.assertIn(f"/{repo}/images/{repo}-2026-04-21/", g.call_args[0][0])

    def test_raspios_date_plus_one_fallback(self):
        # File is dated 2026-06-18 but the release directory is 2026-06-19.
        fn = "2026-06-18-raspios-trixie-arm64.img.xz"
        h = "a" * 64
        with mock.patch.object(tv, "_fetch",
                side_effect=[tv.NoChecksumSource("404"), f"{h}  {fn}"]) as f:
            got = tv.resolve_raspios(fn)
        self.assertEqual(got[0], h)
        urls = [call[0][0] for call in f.call_args_list]
        self.assertIn("raspios_arm64-2026-06-18/", urls[0])
        self.assertIn("raspios_arm64-2026-06-19/", urls[1])

    def test_zorin_label_through_html(self):
        h = "4" * 64
        page = f"<li><strong>Zorin OS 18.1 Core 64-bit:</strong> <code>{h}</code></li>"
        with mock.patch.object(tv, "http_get", return_value=page):
            got = tv.resolve_zorin("Zorin-OS-18.1-Core-64-bit.iso")
        self.assertEqual(got[:2], (h, "sha256"))

    def test_slackware_md5(self):
        h = "a" * 32
        name = "slackware64-15.0-install-dvd.iso"
        with mock.patch.object(tv, "http_get", return_value=f"{h}  {name}"):
            got = tv.resolve_slackware(name)
        self.assertEqual(got[:2], (h, "md5"))


class UbuntuBaseNoteTests(unittest.TestCase):
    def test_rescuezilla_codename_mapped(self):
        self.assertEqual(tv.ubuntu_base_note("rescuezilla-2.6.2-64bit.resolute.iso"), "Ubuntu 26.04 base")
        self.assertEqual(tv.ubuntu_base_note("rescuezilla-2.6.2-64bit.questing.iso"), "Ubuntu 25.10 base")

    def test_unknown_codename_and_other_distros_blank(self):
        self.assertEqual(tv.ubuntu_base_note("rescuezilla-2.6.2-64bit.zztop.iso"), "")  # unknown codename
        self.assertEqual(tv.ubuntu_base_note("nixos-graphical-26.05.889.b51242d7d436-x86_64-linux.iso"), "")


class VerifyTorrentTests(unittest.TestCase):
    def _setup(self, d, name, content, *, declared_len=None, write_payload=True, files=None):
        tpath = Path(d) / "t.torrent"
        if files is not None:
            write_torrent(tpath, name, files=files)
        else:
            write_torrent(tpath, name, length=declared_len if declared_len is not None else len(content))
        if write_payload:
            (Path(d) / name).write_bytes(content)
        return str(tpath)

    def test_ok_when_hash_matches(self):
        with tempfile.TemporaryDirectory() as d:
            content = b"genuine iso bytes" * 100
            name = "nixos-graphical-26.05.889.b51242d7d436-x86_64-linux.iso"
            t = self._setup(d, name, content)
            h = hashlib.sha256(content).hexdigest()
            with mock.patch.object(tv, "official_checksum", return_value=(h, "sha256", "src")):
                rows = tv.verify_torrent(t)
            self.assertEqual([r[1] for r in rows], ["OK"])

    def test_ok_detail_has_source_but_not_size(self):
        # The size moved to the image-name line (bright white) on 2026-12-06.
        with tempfile.TemporaryDirectory() as d:
            content = b"genuine iso bytes" * 100
            name = "nixos-graphical-26.05.889.b51242d7d436-x86_64-linux.iso"
            t = self._setup(d, name, content)
            h = hashlib.sha256(content).hexdigest()
            with mock.patch.object(tv, "official_checksum", return_value=(h, "sha256", "src")):
                rows = tv.verify_torrent(t)
            self.assertEqual(rows[0][2], "sha256 matches official (src)")

    def test_weak_hash_ok_is_flagged(self):
        # An MD5 match is still OK, but the detail must flag it as weak.
        with tempfile.TemporaryDirectory() as d:
            content = b"clonezilla bytes" * 10
            name = "clonezilla-live-3.3.2-31-amd64.iso"
            t = self._setup(d, name, content)
            h = hashlib.md5(content).hexdigest()
            with mock.patch.object(tv, "official_checksum", return_value=(h, "md5", "src")):
                rows = tv.verify_torrent(t)
            self.assertEqual(rows[0][1], "OK")
            self.assertIn("weak hash", rows[0][2])

    def test_strong_hash_ok_not_flagged(self):
        with tempfile.TemporaryDirectory() as d:
            content = b"genuine" * 10
            name = "nixos-graphical-26.05.889.b51242d7d436-x86_64-linux.iso"
            t = self._setup(d, name, content)
            h = hashlib.sha256(content).hexdigest()
            with mock.patch.object(tv, "official_checksum", return_value=(h, "sha256", "src")):
                rows = tv.verify_torrent(t)
            self.assertEqual(rows[0][1], "OK")
            self.assertNotIn("weak", rows[0][2])

    def test_mismatch_when_hash_differs(self):
        with tempfile.TemporaryDirectory() as d:
            content = b"tampered" * 100
            name = "nixos-graphical-26.05.889.b51242d7d436-x86_64-linux.iso"
            t = self._setup(d, name, content)
            with mock.patch.object(tv, "official_checksum", return_value=("0" * 64, "sha256", "src")):
                rows = tv.verify_torrent(t)
            self.assertEqual(rows[0][1], "MISMATCH")

    def test_pending_when_incomplete(self):
        with tempfile.TemporaryDirectory() as d:
            content = b"half"
            name = "x.iso"
            t = self._setup(d, name, content, declared_len=999999)
            # official_checksum must never be consulted for an incomplete file.
            with mock.patch.object(tv, "official_checksum", side_effect=AssertionError("hashed a partial!")):
                rows = tv.verify_torrent(t)
            self.assertEqual(rows[0][1], "PENDING")
            self.assertIn("incomplete", rows[0][2])

    def test_pending_when_payload_missing(self):
        with tempfile.TemporaryDirectory() as d:
            t = self._setup(d, "x.iso", b"unused", declared_len=10, write_payload=False)
            rows = tv.verify_torrent(t)
            self.assertEqual(rows[0][1], "PENDING")

    def test_skip_when_no_source(self):
        with tempfile.TemporaryDirectory() as d:
            content = b"some distro" * 10
            name = "totally-unknown-distro-1.0-amd64.iso"
            t = self._setup(d, name, content)
            rows = tv.verify_torrent(t)  # real official_checksum -> None
            self.assertEqual(rows[0][1], "SKIP")

    def test_single_file_non_image_skips_as_no_image(self):
        # A single-file non-image payload should report "no disk image", not
        # "no checksum source" — symmetric with multi-file filtering.
        with tempfile.TemporaryDirectory() as d:
            t = self._setup(d, "release-notes.txt", b"hello there")
            rows = tv.verify_torrent(t)
            self.assertEqual(rows[0][1], "SKIP")
            self.assertIn("no disk image", rows[0][2])

    def test_skip_multi_file_no_image(self):
        # A multi-file torrent with no .iso/.img inside (e.g. modarchive music) -> SKIP.
        with tempfile.TemporaryDirectory() as d:
            files = [{b"length": 100, b"path": [b"a.mod.zip"]}, {b"length": 200, b"path": [b"b.mod.zip"]}]
            t = self._setup(d, "modarchive_2020_additions", b"", files=files, write_payload=False)
            rows = tv.verify_torrent(t)
            self.assertEqual(rows[0][1], "SKIP")
            self.assertIn("no disk image", rows[0][2])

    def test_multi_file_verifies_inner_image(self):
        # Multi-file torrent wrapping a real .iso in a directory -> reach inside and verify.
        with tempfile.TemporaryDirectory() as d:
            iso = "Rocky-10.2-x86_64-dvd1.iso"
            dirname = "Rocky-10.2-x86_64-dvd1"
            content = b"rocky bytes" * 50
            files = [{b"length": len(content), b"path": [iso.encode()]}]
            t = self._setup(d, dirname, b"", files=files, write_payload=False)
            payload_dir = Path(d) / dirname
            payload_dir.mkdir()
            (payload_dir / iso).write_bytes(content)
            h = hashlib.sha256(content).hexdigest()
            with mock.patch.object(tv, "official_checksum", return_value=(h, "sha256", "src")):
                rows = tv.verify_torrent(t)
            self.assertEqual(rows, [(iso, "OK", rows[0][2])])

    def test_multi_file_multiple_images_verifies_each_present(self):
        # AlmaLinux-style bundle of several ISOs; only the ones on disk are verified.
        with tempfile.TemporaryDirectory() as d:
            dirname = "AlmaLinux-10.2-x86_64"
            boot, dvd = "AlmaLinux-10.2-x86_64-boot.iso", "AlmaLinux-10.2-x86_64-dvd.iso"
            cb = b"boot" * 30
            files = [{b"length": len(cb), b"path": [boot.encode()]},
                     {b"length": 9999, b"path": [dvd.encode()]}]  # dvd not on disk
            t = self._setup(d, dirname, b"", files=files, write_payload=False)
            (Path(d) / dirname).mkdir()
            (Path(d) / dirname / boot).write_bytes(cb)  # only boot present
            h = hashlib.sha256(cb).hexdigest()
            with mock.patch.object(tv, "official_checksum", return_value=(h, "sha256", "src")):
                rows = tv.verify_torrent(t)
            # Only the present image yields a row; the absent dvd is silently skipped.
            self.assertEqual(rows, [(boot, "OK", rows[0][2])])

    def test_single_file_slash_in_name_matches_client_flattened_name(self):
        # Same sanitization applies to a single-file torrent's name, for
        # symmetry with the multi-file case below (real clients strip `/`
        # from whatever info.name is, single- or multi-file alike).
        with tempfile.TemporaryDirectory() as d:
            name = "weird/name.iso"
            content = b"content" * 20
            t = self._setup(d, name, content, write_payload=False)
            (Path(d) / "weirdname.iso").write_bytes(content)
            h = hashlib.sha256(content).hexdigest()
            with mock.patch.object(tv, "official_checksum", return_value=(h, "sha256", "src")):
                rows = tv.verify_torrent(t)
            self.assertEqual(rows[0][1], "OK")

    def test_multi_file_slash_in_name_matches_client_flattened_dir(self):
        # Real-world case: Haiku's own official torrent names itself
        # "Haiku R1/beta6 (x86_64)". qBittorrent/libtorrent strips the `/`
        # outright when creating the directory (confirmed empirically) rather
        # than nesting "Haiku R1/beta6 (x86_64)/file" as two directory levels —
        # _image_targets must look in the same flattened place the client does.
        with tempfile.TemporaryDirectory() as d:
            name = "Haiku R1/beta6 (x86_64)"
            iso = "haiku-r1beta6-x86_64-anyboot.iso"
            content = b"haiku bytes" * 50
            files = [{b"length": len(content), b"path": [iso.encode()]}]
            t = self._setup(d, name, b"", files=files, write_payload=False)
            flattened_dir = Path(d) / "Haiku R1beta6 (x86_64)"
            flattened_dir.mkdir()
            (flattened_dir / iso).write_bytes(content)
            h = hashlib.sha256(content).hexdigest()
            with mock.patch.object(tv, "official_checksum", return_value=(h, "sha256", "src")):
                rows = tv.verify_torrent(t)
            self.assertEqual(rows, [(iso, "OK", rows[0][2])])

    def test_rejects_traversal_in_name(self):
        # Patch _image_targets — the first step after the guard, where path
        # construction begins — to prove the guard takes the early-return path
        # before any path is built/stat'd/hashed (not merely before checksum lookup).
        with tempfile.TemporaryDirectory() as d:
            t = self._setup(d, "../../etc/shadow", b"x", declared_len=1, write_payload=False)
            with mock.patch.object(tv, "_image_targets",
                                   side_effect=AssertionError("reached path construction")):
                rows = tv.verify_torrent(t)
            self.assertEqual(rows[0][1], "UNSAFE")
            self.assertIn("unsafe", rows[0][2])

    def test_rejects_traversal_in_multifile_segment(self):
        with tempfile.TemporaryDirectory() as d:
            files = [{b"length": 10, b"path": [b"..", b"escape.iso"]}]
            t = self._setup(d, "bundle", b"", files=files, write_payload=False)
            with mock.patch.object(tv, "_image_targets",
                                   side_effect=AssertionError("reached path construction")):
                rows = tv.verify_torrent(t)
            self.assertEqual(rows[0][1], "UNSAFE")
            self.assertIn("unsafe", rows[0][2])

    def test_unparseable_torrent_is_unsafe_not_skip(self):
        # A corrupt .torrent must be surfaced (UNSAFE), not hidden in the SKIP count.
        with tempfile.TemporaryDirectory() as d:
            t = Path(d) / "bad.torrent"
            t.write_bytes(b"not bencode at all")
            rows = tv.verify_torrent(str(t))
            self.assertEqual(rows[0][1], "UNSAFE")

    def test_symlink_payload_refused_before_hashing(self):
        # A safe-looking name that is actually a symlink must be refused (UNSAFE)
        # before official_checksum/hashing — Codex's symlink-hardening point.
        with tempfile.TemporaryDirectory() as d:
            real = Path(d) / "real.bin"
            real.write_bytes(b"data")
            link = Path(d) / "foo.iso"
            link.symlink_to(real)
            write_torrent(Path(d) / "t.torrent", "foo.iso", length=4)
            with mock.patch.object(tv, "official_checksum",
                                   side_effect=AssertionError("reached checksum on a symlink!")):
                rows = tv.verify_torrent(str(Path(d) / "t.torrent"))
            self.assertEqual(rows[0][1], "UNSAFE")
            self.assertIn("symlink", rows[0][2])

    def test_planned_hash_bytes_counts_only_complete(self):
        with tempfile.TemporaryDirectory() as d:
            complete = b"x" * 100
            write_torrent(Path(d) / "a.torrent", "a.iso", length=len(complete))
            (Path(d) / "a.iso").write_bytes(complete)
            write_torrent(Path(d) / "b.torrent", "b.iso", length=999)  # incomplete
            (Path(d) / "b.iso").write_bytes(b"short")
            write_torrent(Path(d) / "c.torrent", "c.iso", length=50)   # missing on disk
            selected = sorted(str(p) for p in Path(d).glob("*.torrent"))
            self.assertEqual(tv.planned_hash_bytes(selected), len(complete))

    def test_dangling_symlink_refused_not_pending(self):
        # Locks the is_symlink()-before-exists() ordering: exists() follows the link, so
        # a dangling symlink must be UNSAFE, not PENDING (missing).
        with tempfile.TemporaryDirectory() as d:
            write_torrent(Path(d) / "t.torrent", "foo.iso", length=4)
            (Path(d) / "foo.iso").symlink_to(Path(d) / "nonexistent-target.bin")  # dangling
            with mock.patch.object(tv, "official_checksum",
                                   side_effect=AssertionError("reached checksum on a symlink!")):
                rows = tv.verify_torrent(str(Path(d) / "t.torrent"))
            self.assertEqual(rows[0][1], "UNSAFE")
            self.assertIn("symlink", rows[0][2])

    def test_directory_payload_refused_not_hashed(self):
        # A directory sharing the payload name, with info.length set to the dir's stat
        # size, must be UNSAFE (not reach open() -> IsADirectoryError). Also excluded
        # from the planned-bytes denominator.
        with tempfile.TemporaryDirectory() as d:
            payload = Path(d) / "x.iso"
            payload.mkdir()
            dir_size = payload.stat().st_size  # match declared length to dodge the size guards
            write_torrent(Path(d) / "t.torrent", "x.iso", length=dir_size)
            with mock.patch.object(tv, "official_checksum",
                                   side_effect=AssertionError("tried to hash a directory!")):
                rows = tv.verify_torrent(str(Path(d) / "t.torrent"))
            self.assertEqual(rows[0][1], "UNSAFE")
            self.assertIn("not a regular file", rows[0][2])
            self.assertEqual(tv.planned_hash_bytes([str(Path(d) / "t.torrent")]), 0)

    def test_oversize_payload_is_unsafe_not_pending(self):
        # A file larger than its declared length is anomalous (appended data / wrong
        # file), not a download-in-progress — must be UNSAFE, not PENDING, and not hashed.
        with tempfile.TemporaryDirectory() as d:
            write_torrent(Path(d) / "t.torrent", "big.iso", length=10)
            (Path(d) / "big.iso").write_bytes(b"x" * 50)  # 50 > declared 10
            with mock.patch.object(tv, "official_checksum",
                                   side_effect=AssertionError("hashed an oversize file!")):
                rows = tv.verify_torrent(str(Path(d) / "t.torrent"))
            self.assertEqual(rows[0][1], "UNSAFE")
            self.assertIn("larger than declared", rows[0][2])

    def test_nonpositive_length_is_unsafe(self):
        # 0/negative declared length (corrupt metadata) must be refused, not divide-by-zero.
        with tempfile.TemporaryDirectory() as d:
            write_torrent(Path(d) / "t.torrent", "z.iso", length=0)
            (Path(d) / "z.iso").write_bytes(b"")  # exists, 0 bytes
            rows = tv.verify_torrent(str(Path(d) / "t.torrent"))
            self.assertEqual(rows[0][1], "UNSAFE")

    def test_planned_hash_bytes_excludes_unsafe_payloads(self):
        # Mirrors the verify-loop refusals: a symlink payload and an unsafe empty path
        # segment must NOT be counted, only the clean complete file.
        with tempfile.TemporaryDirectory() as d:
            clean = b"y" * 64
            write_torrent(Path(d) / "a.torrent", "a.iso", length=len(clean))
            (Path(d) / "a.iso").write_bytes(clean)
            target = Path(d) / "real-b.bin"
            target.write_bytes(b"z" * 64)
            write_torrent(Path(d) / "b.torrent", "b.iso", length=64)
            (Path(d) / "b.iso").symlink_to(target)  # symlink, "complete" by size — excluded
            # multi-file with an empty "" path segment -> unsafe_files_path returns "" (falsy
            # but not None) -> must be excluded; guards the `is not None` fix.
            write_torrent(Path(d) / "c.torrent", "cdir", files=[{b"length": 10, b"path": [b""]}])
            selected = sorted(str(p) for p in Path(d).glob("*.torrent"))
            self.assertEqual(tv.planned_hash_bytes(selected), len(clean))

    def test_planned_hash_bytes_excludes_parent_symlink_escape(self):
        # The image file itself isn't a symlink, but its parent (the torrent root dir)
        # is a symlink pointing outside the torrent dir -> realpath escapes -> excluded.
        with tempfile.TemporaryDirectory() as outside, tempfile.TemporaryDirectory() as d:
            (Path(outside) / "img.iso").write_bytes(b"q" * 32)
            (Path(d) / "bundle").symlink_to(outside)  # torrent root dir -> outside
            write_torrent(Path(d) / "t.torrent", "bundle", files=[{b"length": 32, b"path": [b"img.iso"]}])
            self.assertEqual(tv.planned_hash_bytes([str(Path(d) / "t.torrent")]), 0)

    def test_nosrc_when_recognized_but_unfetchable(self):
        with tempfile.TemporaryDirectory() as d:
            content = b"iso" * 10
            name = "nixos-graphical-26.05.889.b51242d7d436-x86_64-linux.iso"
            t = self._setup(d, name, content)
            with mock.patch.object(tv, "official_checksum",
                                   side_effect=tv.NoChecksumSource("503")):
                rows = tv.verify_torrent(t)
            self.assertEqual(rows[0][1], "NOSRC")


class YamlQuoteTests(unittest.TestCase):
    def test_newline_does_not_break_out_of_scalar(self):
        # A hostile name with a newline must stay a single-line escaped scalar.
        q = tv._yaml_quote("evil\nname\twith\rctrl")
        self.assertNotIn("\n", q)
        self.assertNotIn("\r", q)
        self.assertNotIn("\t", q)
        self.assertEqual(q, r'"evil\nname\twith\rctrl"')

    def test_emit_yaml_hostile_name_stays_one_line(self):
        out = tv.emit_yaml([("a\nb.iso", "UNSAFE", "x")], 1, {"UNSAFE": 1})
        name_lines = [ln for ln in out.splitlines() if ln.lstrip().startswith("- name:")]
        self.assertEqual(len(name_lines), 1)  # the newline didn't spill onto a new line


class MainDisplayTests(unittest.TestCase):
    def test_unsafe_shown_but_benign_skip_hidden(self):
        import contextlib
        import io
        import sys
        with tempfile.TemporaryDirectory() as d:
            write_torrent(Path(d) / "evil.torrent", "../../etc/shadow", length=1)
            content = b"x" * 20
            write_torrent(Path(d) / "benign.torrent", "totally-unknown-distro-1.0-amd64.iso",
                          length=len(content))
            (Path(d) / "totally-unknown-distro-1.0-amd64.iso").write_bytes(content)
            buf = io.StringIO()
            argv = ["torrent_verify.py", "--torrent-dir", d, "--no-color"]
            with mock.patch.object(sys, "argv", argv), contextlib.redirect_stdout(buf):
                rc = tv.main()
            out = buf.getvalue()
        self.assertIn("../../etc/shadow", out)           # UNSAFE row is printed
        self.assertNotIn("totally-unknown-distro", out)  # benign SKIP row is hidden
        self.assertIn("UNSAFE", out)                     # and counted in the summary
        self.assertIn("use --show-skips", out)           # hint shown since a SKIP was hidden
        self.assertEqual(rc, 0)

    def test_show_skips_reveals_benign_skip(self):
        import contextlib
        import io
        import sys
        with tempfile.TemporaryDirectory() as d:
            content = b"x" * 20
            write_torrent(Path(d) / "benign.torrent", "totally-unknown-distro-1.0-amd64.iso",
                          length=len(content))
            (Path(d) / "totally-unknown-distro-1.0-amd64.iso").write_bytes(content)
            buf = io.StringIO()
            argv = ["torrent_verify.py", "--torrent-dir", d, "--no-color", "--show-skips"]
            with mock.patch.object(sys, "argv", argv), contextlib.redirect_stdout(buf):
                tv.main()
            out = buf.getvalue()
        self.assertIn("totally-unknown-distro", out)   # now shown with --show-skips
        self.assertNotIn("use --show-skips", out)      # ...so the hint is suppressed

    def test_multiple_filters_select_union(self):
        import contextlib
        import io
        import sys
        with tempfile.TemporaryDirectory() as d:
            for name in (
                "alpha-linux-1.0-amd64.iso",
                "beta-linux-1.0-amd64.iso",
                "gamma-linux-1.0-amd64.iso",
            ):
                write_torrent(Path(d) / f"{name}.torrent", name, length=4)
                (Path(d) / name).write_bytes(b"data")
            buf = io.StringIO()
            argv = [
                "torrent_verify.py",
                "--torrent-dir",
                d,
                "--no-color",
                "--show-skips",
                "alpha",
                "beta",
            ]
            with mock.patch.object(sys, "argv", argv), contextlib.redirect_stdout(buf):
                rc = tv.main()
            out = buf.getvalue()

        self.assertEqual(rc, 0)
        self.assertIn("Verifying 2 torrent(s)", out)
        self.assertIn("alpha-linux-1.0-amd64.iso", out)
        self.assertIn("beta-linux-1.0-amd64.iso", out)
        self.assertNotIn("gamma-linux-1.0-amd64.iso", out)

    def test_fail_on_flags(self):
        import contextlib
        import io
        import sys
        with tempfile.TemporaryDirectory() as d:
            write_torrent(Path(d) / "evil.torrent", "../../x", length=1)      # -> UNSAFE
            write_torrent(Path(d) / "pend.torrent", "missing.iso", length=10)  # -> PENDING (no file)

            def run(extra):
                argv = ["torrent_verify.py", "--torrent-dir", d, "--no-color", *extra]
                with mock.patch.object(sys, "argv", argv), \
                        contextlib.redirect_stdout(io.StringIO()), \
                        contextlib.redirect_stderr(io.StringIO()):  # keep the FAIL line out of test output
                    return tv.main()

            self.assertEqual(run([]), 0)                    # advisory by default
            self.assertEqual(run(["--fail-on-unsafe"]), 1)  # an UNSAFE is present
            self.assertEqual(run(["--fail-on-pending"]), 1)  # a PENDING is present
            self.assertEqual(run(["--fail-on-nosrc"]), 0)   # no NOSRC -> still passes

    def test_yaml_output(self):
        import contextlib
        import io
        import sys
        with tempfile.TemporaryDirectory() as d:
            write_torrent(Path(d) / "evil.torrent", "../../x", length=1)  # -> UNSAFE
            content = b"x" * 20
            write_torrent(Path(d) / "b.torrent", "totally-unknown-1.0-amd64.iso", length=len(content))
            (Path(d) / "totally-unknown-1.0-amd64.iso").write_bytes(content)  # -> SKIP (no source)
            buf = io.StringIO()
            argv = ["torrent_verify.py", "--torrent-dir", d, "--yaml"]
            with mock.patch.object(sys, "argv", argv), contextlib.redirect_stdout(buf):
                rc = tv.main()
            out = buf.getvalue()
        self.assertIn("results:", out)
        self.assertIn("status: UNSAFE", out)
        self.assertIn("status: SKIP", out)  # YAML includes SKIP rows (machine output is complete)
        self.assertIn("../../x", out)
        self.assertEqual(rc, 0)
        # If PyYAML is available, prove the hand-rolled output is actually valid YAML.
        try:
            import yaml
        except ImportError:
            return
        doc = yaml.safe_load(out)
        self.assertEqual(doc["summary"]["unsafe"], 1)
        self.assertEqual(doc["summary"]["skip"], 1)
        self.assertEqual(len(doc["results"]), 2)

    def test_fail_on_nosrc_positive(self):
        import contextlib
        import io
        import sys
        with tempfile.TemporaryDirectory() as d:
            content = b"x" * 16
            write_torrent(Path(d) / "x.torrent", "img.iso", length=len(content))
            (Path(d) / "img.iso").write_bytes(content)  # complete -> reaches checksum lookup
            argv = ["torrent_verify.py", "--torrent-dir", d, "--no-color", "--fail-on-nosrc"]
            with mock.patch.object(tv, "official_checksum", side_effect=tv.NoChecksumSource("503")), \
                    mock.patch.object(sys, "argv", argv), \
                    contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                rc = tv.main()
            self.assertEqual(rc, 1)  # NOSRC present + opted in -> non-zero


if __name__ == "__main__":
    unittest.main()
