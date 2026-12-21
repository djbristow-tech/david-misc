#!/usr/bin/env python3
import contextlib
import io
import sys
import tempfile
import time
import unittest
from unittest import mock
from pathlib import Path

import torrent_seed_audit as tsa

# Never let a test read the real login file and reach the real qBittorrent: point
# the default at a path that can't exist for the whole module. Tests that want the
# API pass --credentials or mock it explicitly.
_REAL_DEFAULT_CREDENTIALS = tsa.DEFAULT_CREDENTIALS
# Likewise never auto-detect the real Windows BT_backup dir.
_REAL_BACKUP_DIR_GLOB = tsa.BACKUP_DIR_GLOB


def setUpModule() -> None:
    tsa.DEFAULT_CREDENTIALS = "/nonexistent/qbittorrent-audit-test/credentials"
    tsa.BACKUP_DIR_GLOB = "/nonexistent/qbittorrent-audit-test/*/BT_backup"


def tearDownModule() -> None:
    tsa.DEFAULT_CREDENTIALS = _REAL_DEFAULT_CREDENTIALS
    tsa.BACKUP_DIR_GLOB = _REAL_BACKUP_DIR_GLOB


def bencode(obj) -> bytes:
    if isinstance(obj, int):
        return b"i" + str(obj).encode() + b"e"
    if isinstance(obj, bytes):
        return str(len(obj)).encode() + b":" + obj
    if isinstance(obj, list):
        return b"l" + b"".join(bencode(x) for x in obj) + b"e"
    if isinstance(obj, dict):
        out = b"d"
        for k in sorted(obj):
            out += bencode(k) + bencode(obj[k])
        return out + b"e"
    raise TypeError(f"cannot bencode {type(obj)}")


def write_fastresume(directory: Path, infohash: str, uploaded: int, added_time: int,
                     qbt_name: bytes = b"", downloaded: int = 1000) -> None:
    meta = {
        b"total_uploaded": uploaded,
        b"total_downloaded": downloaded,
        b"added_time": added_time,
        b"qBt-name": qbt_name,
    }
    (directory / f"{infohash}.fastresume").write_bytes(bencode(meta))


class SeedAuditTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.now = time.time()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _days_ago(self, days: float) -> int:
        return int(self.now - days * 86400)

    def test_old_zero_upload_is_flagged(self) -> None:
        write_fastresume(self.dir, "a" * 40, uploaded=0, added_time=self._days_ago(45),
                         qbt_name=b"oldzero")
        candidates, total, errors = tsa.scan(str(self.dir), min_age_days=30, now=self.now)
        self.assertEqual(total, 1)
        self.assertEqual(errors, 0)
        self.assertEqual([n for _age, n, _up, _r, _sz in candidates], ["oldzero"])

    def test_recent_zero_upload_is_excused(self) -> None:
        write_fastresume(self.dir, "b" * 40, uploaded=0, added_time=self._days_ago(2),
                         qbt_name=b"recentzero")
        candidates, _total, _errors = tsa.scan(str(self.dir), min_age_days=30, now=self.now)
        self.assertEqual(candidates, [])
        # ...but --all-style min_age=0 surfaces it.
        candidates_all, _t, _e = tsa.scan(str(self.dir), min_age_days=0, now=self.now)
        self.assertEqual([n for _age, n, _up, _r, _sz in candidates_all], ["recentzero"])

    def test_torrent_with_upload_never_flagged(self) -> None:
        write_fastresume(self.dir, "c" * 40, uploaded=123456, added_time=self._days_ago(400),
                         qbt_name=b"goodseed")
        candidates, _total, _errors = tsa.scan(str(self.dir), min_age_days=30, now=self.now)
        self.assertEqual(candidates, [])

    def test_name_and_size_from_paired_torrent(self) -> None:
        ih = "d" * 40
        write_fastresume(self.dir, ih, uploaded=0, added_time=self._days_ago(60), qbt_name=b"")
        # Paired .torrent supplies the real name AND payload size (single-file length).
        info = {b"info": {b"name": b"slackware64-15.0-iso", b"length": 3_500_000_000}}
        (self.dir / f"{ih}.torrent").write_bytes(bencode(info))
        candidates, _total, _errors = tsa.scan(str(self.dir), min_age_days=30, now=self.now)
        self.assertEqual([(n, sz) for _age, n, _up, _r, sz in candidates],
                         [("slackware64-15.0-iso", 3_500_000_000)])

    def test_size_from_multi_file_torrent(self) -> None:
        ih = "m" * 40
        write_fastresume(self.dir, ih, uploaded=0, added_time=self._days_ago(60), qbt_name=b"")
        # Multi-file torrent: size is the sum of file lengths.
        info = {b"info": {b"name": b"multi", b"files": [
            {b"length": 100, b"path": [b"a"]},
            {b"length": 250, b"path": [b"b"]},
        ]}}
        (self.dir / f"{ih}.torrent").write_bytes(bencode(info))
        candidates, _total, _errors = tsa.scan(str(self.dir), min_age_days=30, now=self.now)
        self.assertEqual([(n, sz) for _age, n, _up, _r, sz in candidates], [("multi", 350)])

    def test_sorted_oldest_first(self) -> None:
        write_fastresume(self.dir, "e" * 40, uploaded=0, added_time=self._days_ago(35), qbt_name=b"newer")
        write_fastresume(self.dir, "f" * 40, uploaded=0, added_time=self._days_ago(90), qbt_name=b"older")
        candidates, _total, _errors = tsa.scan(str(self.dir), min_age_days=30, now=self.now)
        self.assertEqual([n for _age, n, _up, _r, _sz in candidates], ["older", "newer"])

    def test_all_mode_tags_within_grace_not_prune_worthy(self) -> None:
        # In --all, a zero-upload torrent younger than the prune threshold is
        # tagged "within grace"; one past the threshold is not (it's prune-worthy).
        write_fastresume(self.dir, "1" * 40, uploaded=0, added_time=self._days_ago(45), qbt_name=b"oldzero")
        write_fastresume(self.dir, "2" * 40, uploaded=0, added_time=self._days_ago(3), qbt_name=b"recentzero")
        argv = ["torrent_seed_audit.py", "--all", "--min-age-days", "30", "--backup-dir", str(self.dir)]
        buf = io.StringIO()
        with mock.patch.object(sys, "argv", argv), contextlib.redirect_stdout(buf):
            rc = tsa.main()
        out = buf.getvalue()
        self.assertEqual(rc, 0)
        recent_line = next(ln for ln in out.splitlines() if "recentzero" in ln)
        old_line = next(ln for ln in out.splitlines() if "oldzero" in ln)
        self.assertIn("(within grace)", recent_line)   # 3d < 30d threshold
        self.assertNotIn("(within grace)", old_line)    # 45d -> prune-worthy

    def test_human_size_changes_unit_at_powers_of_two(self) -> None:
        self.assertEqual(tsa.human_size(0), "0 bytes")
        self.assertEqual(tsa.human_size(1023), "1023 B")
        self.assertEqual(tsa.human_size(1024), "1.0 KiB")
        self.assertEqual(tsa.human_size(int(1011.1 * 1024**2)), "1011.1 MiB")
        self.assertEqual(tsa.human_size(1024**3), "1.0 GiB")

    def test_report_columns_fit_their_widest_entry(self) -> None:
        # Every row's "|" separators line up, and no column is padded past its
        # widest value: 1011.1 MiB (10 chars) sets the upload column, ages top out at 5.
        for ih, up, days, name in (("1", int(982.0 * 1024**2), 37.1, b"popos"),
                                   ("2", int(1011.1 * 1024**2), 3.9, b"bazzite"),
                                   ("3", 0, 0.7, b"nixos")):
            write_fastresume(self.dir, ih * 40, uploaded=up, added_time=self._days_ago(days),
                             qbt_name=name, downloaded=int(3.4 * 1024**3))
        argv = ["torrent_seed_audit.py", "--all", "--min-ratio", "0.5", "--backup-dir", str(self.dir)]
        buf = io.StringIO()
        with mock.patch.object(sys, "argv", argv), contextlib.redirect_stdout(buf):
            self.assertEqual(tsa.main(), 0)
        rows = [ln for ln in buf.getvalue().splitlines() if ln.startswith("  ratio ")]
        self.assertEqual(len(rows), 3)
        self.assertEqual(len({tuple(i for i, c in enumerate(r) if c == "|") for r in rows}), 1, rows)
        popos = next(r for r in rows if "popos" in r)
        self.assertEqual(popos, "  ratio 0.282 |  982.0 MiB up / 0 bytes | 37.1d | popos")  # no .torrent: size 0

    def _report(self, *args: str) -> list[str]:
        argv = ["torrent_seed_audit.py", "--backup-dir", str(self.dir), *args]
        buf = io.StringIO()
        with mock.patch.object(sys, "argv", argv), contextlib.redirect_stdout(buf):
            self.assertEqual(tsa.main(), 0)
        return buf.getvalue().splitlines()

    def test_ratio_column_fits_ratios_of_ten_or_more(self) -> None:
        # --min-ratio 20 flags a torrent at ratio 12; "12.000" must not push its
        # row's separators past those of a "0.250" row.
        write_fastresume(self.dir, "1" * 40, uploaded=12000, added_time=self._days_ago(40),
                         qbt_name=b"busy", downloaded=1000)
        write_fastresume(self.dir, "2" * 40, uploaded=250, added_time=self._days_ago(40),
                         qbt_name=b"quiet", downloaded=1000)
        rows = [ln for ln in self._report("--min-ratio", "20") if ln.startswith("  ratio ")]
        self.assertEqual(len(rows), 2)
        self.assertEqual(len({tuple(i for i, c in enumerate(r) if c == "|") for r in rows}), 1, rows)
        self.assertIn("  ratio 12.000 |", "\n".join(rows))
        self.assertIn("  ratio  0.250 |", "\n".join(rows))

    def test_nothing_flagged_prints_the_ok_summary(self) -> None:
        write_fastresume(self.dir, "1" * 40, uploaded=5000, added_time=self._days_ago(40),
                         qbt_name=b"busy", downloaded=1000)
        out = self._report("--min-ratio", "0.5")
        self.assertEqual(len(out), 1, out)
        self.assertTrue(out[0].startswith("OK | 1 torrents | none below [ratio < 0.5]"), out)

    def test_min_upload_threshold_catches_trickle(self) -> None:
        # A torrent that uploaded a trivial amount (2.1 MiB, like Slackware) is NOT
        # flagged at the default (uploaded <= 0), but IS flagged once --min-upload
        # raises the bar above the nibble.
        trickle = int(2.1 * 1024 * 1024)
        write_fastresume(self.dir, "7" * 40, uploaded=trickle, added_time=self._days_ago(45),
                         qbt_name=b"trickle")
        # Default (min_upload_bytes=0): a 2.1 MiB torrent is not "zero", so not flagged.
        c0, _t, _e = tsa.scan(str(self.dir), min_age_days=30, min_upload_bytes=0, now=self.now)
        self.assertEqual(c0, [])
        # Threshold 10 MiB: now caught, and the upload amount is reported.
        c1, _t, _e = tsa.scan(str(self.dir), min_age_days=30,
                              min_upload_bytes=10 * 1024 * 1024, now=self.now)
        self.assertEqual([(n, up) for _age, n, up, _r, _sz in c1], [("trickle", trickle)])

    def test_min_ratio_is_size_aware(self) -> None:
        # ratio is uploaded/downloaded, so it's fair across torrent sizes regardless
        # of absolute bytes. min_ratio=0.1: ratio 0.05 flagged, ratio 0.30 spared —
        # even though both uploaded a tiny absolute amount.
        write_fastresume(self.dir, "l" * 40, uploaded=50, downloaded=1000,
                         added_time=self._days_ago(45), qbt_name=b"lowratio")    # 0.05
        write_fastresume(self.dir, "o" * 40, uploaded=300, downloaded=1000,
                         added_time=self._days_ago(45), qbt_name=b"okratio")     # 0.30
        c, _t, _e = tsa.scan(str(self.dir), min_age_days=30, min_ratio=0.1, now=self.now)
        self.assertEqual([n for _age, n, _up, _r, _sz in c], ["lowratio"])

    def test_upload_ratio_uses_larger_of_downloaded_and_size(self) -> None:
        # Normal torrent: downloaded ~= size -> plain uploaded/downloaded.
        self.assertAlmostEqual(tsa.upload_ratio(300, 1000, 1000), 0.30)
        # Re-downloaded torrent: downloaded > size -> downloaded still wins.
        self.assertAlmostEqual(tsa.upload_ratio(300, 2000, 1000), 0.15)
        # Filled outside BitTorrent (direct download + force recheck): ~0
        # downloaded, so the payload size is the denominator.
        self.assertAlmostEqual(tsa.upload_ratio(174, 0, 1000), 0.174)
        # No download count and no known size: can't judge.
        self.assertEqual(tsa.upload_ratio(0, 0, 0), 0.0)
        self.assertEqual(tsa.upload_ratio(50, 0, 0), float("inf"))

    def test_direct_download_torrent_is_measured_against_size(self) -> None:
        # Parrot 7.5 case (2026-12-03): ISO fetched from the CDN, then force
        # rechecked, so qBittorrent recorded 0 downloaded. Before the fix any
        # upload made its ratio infinite and it could never be flagged.
        info = {b"info": {b"name": b"bypassed.iso", b"length": 1000}}
        (self.dir / f"{'p' * 40}.torrent").write_bytes(bencode(info))
        write_fastresume(self.dir, "p" * 40, uploaded=174, downloaded=0,
                         added_time=self._days_ago(45))
        c, _t, _e = tsa.scan(str(self.dir), min_age_days=30, min_ratio=0.5, now=self.now)
        self.assertEqual([(n, round(r, 3), sz) for _age, n, _up, r, sz in c],
                         [("bypassed.iso", 0.174, 1000)])

    def test_direct_download_torrent_seeding_well_not_flagged(self) -> None:
        info = {b"info": {b"name": b"popular.iso", b"length": 1000}}
        (self.dir / f"{'q' * 40}.torrent").write_bytes(bencode(info))
        write_fastresume(self.dir, "q" * 40, uploaded=5000, downloaded=0,
                         added_time=self._days_ago(45))
        c, _t, _e = tsa.scan(str(self.dir), min_age_days=30, min_ratio=0.5, now=self.now)
        self.assertEqual(c, [])

    def test_parse_size_suffixes(self) -> None:
        cases = {
            "0": 0,
            "10": 10 * 1024 ** 2,            # bare number = MiB (back-compat)
            "10MiB": 10 * 1024 ** 2,
            "10mib": 10 * 1024 ** 2,         # case-insensitive
            "50MB": 50 * 1000 ** 2,          # decimal
            "500KiB": 500 * 1024,
            "500KB": 500 * 1000,
            "2G": 2 * 1024 ** 3,             # bare letter = binary
            "2GiB": 2 * 1024 ** 3,
            "1024B": 1024,
            "2.5MiB": int(2.5 * 1024 ** 2),
        }
        for text, expected in cases.items():
            self.assertEqual(tsa.parse_size(text), expected, f"parse_size({text!r})")
        for bad in ("abc", "10XB", "10 MiB MiB", ""):
            with self.assertRaises(Exception):
                tsa.parse_size(bad)

    def test_truncated_fastresume_counted_as_error_not_crash(self) -> None:
        (self.dir / ("9" * 40 + ".fastresume")).write_bytes(b"d14:total_uploadedi0")  # truncated
        candidates, total, errors = tsa.scan(str(self.dir), min_age_days=30, now=self.now)
        self.assertEqual(total, 1)
        self.assertEqual(errors, 1)
        self.assertEqual(candidates, [])


    def _write_torrent(self, infohash: str, name: bytes, length: int) -> None:
        info = {b"name": name, b"length": length, b"piece length": 16384, b"pieces": b"x" * 20}
        (self.dir / f"{infohash}.torrent").write_bytes(bencode({b"info": info}))

    def test_parallel_scan_matches_sequential_scan(self) -> None:
        # A mix of flagged, excused, healthy, torrent-less and corrupt entries; the
        # threaded read must give exactly what one-at-a-time reading gives.
        for i in range(40):
            h = f"{i:040x}"
            write_fastresume(self.dir, h, uploaded=(i * 37) % 900, added_time=self._days_ago(i * 2),
                             qbt_name=f"qbt-{i}".encode(), downloaded=(0 if i % 5 == 0 else 1000))
            if i % 3:
                self._write_torrent(h, f"payload-{i}.iso".encode(), 1000 + i)
        (self.dir / ("f" * 40 + ".fastresume")).write_bytes(b"d14:total_uploadedi0")  # truncated
        with mock.patch.object(tsa, "READ_WORKERS", 1):
            sequential = tsa.scan(str(self.dir), min_age_days=10, min_ratio=0.5, now=self.now)
        parallel = tsa.scan(str(self.dir), min_age_days=10, min_ratio=0.5, now=self.now)
        self.assertEqual(parallel, sequential)
        self.assertEqual(parallel[1:], (41, 1))
        self.assertTrue(parallel[0])

    def test_missing_paired_torrent_falls_back_to_qbt_name(self) -> None:
        write_fastresume(self.dir, "a" * 40, uploaded=0, added_time=self._days_ago(60), qbt_name=b"Fallback")
        candidates, _total, errors = tsa.scan(str(self.dir), min_age_days=30, now=self.now)
        self.assertEqual(errors, 0)
        self.assertEqual([(c[1], c[4]) for c in candidates], [("Fallback", 0)])

    def test_unreadable_fastresume_counted_as_error(self) -> None:
        write_fastresume(self.dir, "b" * 40, uploaded=0, added_time=self._days_ago(60))
        with mock.patch.object(tsa, "read_optional", return_value=None):
            candidates, total, errors = tsa.scan(str(self.dir), min_age_days=30, now=self.now)
        self.assertEqual((candidates, total, errors), ([], 1, 1))

    def test_torrent_info_for_still_reads_the_file_itself(self) -> None:
        h = "c" * 40
        write_fastresume(self.dir, h, uploaded=0, added_time=self._days_ago(1))
        self._write_torrent(h, b"direct.iso", 4242)
        fr = str(self.dir / f"{h}.fastresume")
        self.assertEqual(tsa.torrent_info_for(fr, {}), ("direct.iso", 4242))
        self.assertEqual(tsa.torrent_info_for(fr, {b"qBt-name": b"q"}, None), ("q", 0))


class FakeResponse:
    def __init__(self, status=200, text="", data=None, cookie=None):
        self.status_code, self.text, self._data, self.cookie = status, text, data, cookie

    def json(self):
        if self._data is None:
            raise ValueError("not json")
        return self._data


class FakeSession:
    """Stands in for requests.Session; records calls, never touches the network."""
    def __init__(self, login=None, info=None):
        self.login = login or FakeResponse(204, "", cookie="QBT_SID_8080")
        self.info = info or FakeResponse(200, "[]", [])
        self.calls = []
        self.cookies = {}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def post(self, url, timeout=None, data=None):
        self.calls.append(("POST", url.rsplit("/api/v2/", 1)[1]))
        if url.endswith("/auth/login"):
            if self.login.cookie:
                self.cookies[self.login.cookie] = "x"
            return self.login
        return FakeResponse(200, "")

    def get(self, url, timeout=None):
        self.calls.append(("GET", url.rsplit("/api/v2/", 1)[1]))
        return self.info


class WebApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.now = time.time()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _creds_file(self, text: str, mode: int = 0o600) -> str:
        path = self.dir / "credentials"
        path.write_text(text)
        path.chmod(mode)
        return str(path)

    def _torrent(self, name, up, down, days, size):
        return {"name": name, "uploaded": up, "downloaded": down,
                "added_on": int(self.now - days * 86400), "total_size": size, "size": size // 2}

    def test_api_and_files_give_the_same_report(self) -> None:
        cases = [("old-dead.iso", 0, 1000, 60, 1000), ("old-weak.iso", 300, 1000, 45, 1000),
                 ("old-good.iso", 5000, 1000, 90, 1000), ("young.iso", 0, 1000, 3, 1000),
                 ("direct-dl.iso", 100, 0, 50, 4000)]
        api = []
        for i, (name, up, down, days, size) in enumerate(cases):
            h = f"{i:040x}"
            write_fastresume(self.dir, h, uploaded=up, added_time=int(self.now - days * 86400),
                             downloaded=down)
            info = {b"name": name.encode(), b"length": size, b"piece length": 16384, b"pieces": b"x" * 20}
            (self.dir / f"{h}.torrent").write_bytes(bencode({b"info": info}))
            api.append(self._torrent(name, up, down, days, size))
        for kwargs in ({"min_age_days": 30, "min_ratio": 0.5}, {"min_age_days": 0, "min_ratio": 0.1},
                       {"min_age_days": 30, "min_upload_bytes": 500}):
            self.assertEqual(tsa.scan_api(api, now=self.now, **kwargs),
                             tsa.scan(str(self.dir), now=self.now, **kwargs), kwargs)

    def test_api_uses_total_size_not_selected_size(self) -> None:
        c, total, errors = tsa.scan_api([self._torrent("a.iso", 0, 0, 40, 4096)], 30, now=self.now)
        self.assertEqual((total, errors), (1, 0))
        self.assertEqual(c[0][4], 4096)

    def test_api_bad_entries_are_counted_not_fatal(self) -> None:
        good = self._torrent("ok.iso", 0, 10, 40, 10)
        bad = [None, {"name": "x"}, dict(good, uploaded="1"), dict(good, name=None),
               dict(good, uploaded=True)]
        c, total, errors = tsa.scan_api([good] + bad, 30, now=self.now)
        self.assertEqual((len(c), total, errors), (1, 6, 5))

    def test_windows_host_ip_from_route_table(self) -> None:
        route = self.dir / "route"
        route.write_text("Iface\tDestination\tGateway \tFlags\n"
                         "eth0\t0040FFAC\t00000000\t0001\n"
                         "eth0\t00000000\t014014AC\t0003\n")
        self.assertEqual(tsa.windows_host_ip(str(route)), "172.20.64.1")
        route.write_text("Iface\tDestination\tGateway\n")
        self.assertIsNone(tsa.windows_host_ip(str(route)))
        self.assertIsNone(tsa.windows_host_ip(str(self.dir / "missing")))

    def test_wsl_networking_mode(self) -> None:
        def run(stdout: str, rc: int = 0):
            return mock.Mock(stdout=stdout, returncode=rc)
        with mock.patch("subprocess.run", return_value=run("mirrored\n")):
            self.assertEqual(tsa.wsl_networking_mode(), "mirrored")
        with mock.patch("subprocess.run", return_value=run("NAT\n")):
            self.assertEqual(tsa.wsl_networking_mode(), "nat")
        with mock.patch("subprocess.run", return_value=run("", 1)):
            self.assertIsNone(tsa.wsl_networking_mode())
        with mock.patch("subprocess.run", side_effect=FileNotFoundError):
            self.assertIsNone(tsa.wsl_networking_mode())

    def test_load_credentials(self) -> None:
        self.assertIsNone(tsa.load_credentials(str(self.dir / "nope")))
        path = self._creds_file("[webui]\nusername = u\npassword = p%w\nurl = http://h:1/\n")
        with mock.patch.object(tsa, "default_webui_host", return_value="127.0.0.1") as auto:
            self.assertEqual(tsa.load_credentials(path),
                             {"username": "u", "password": "p%w", "url": "http://h:1"})
        auto.assert_not_called()  # an explicit url wins over host detection
        path = self._creds_file("[webui]\nusername = u\npassword = p\n")
        with mock.patch.object(tsa, "wsl_networking_mode", return_value="nat"), \
                mock.patch.object(tsa, "windows_host_ip", return_value="10.0.0.1"):
            self.assertEqual(tsa.load_credentials(path)["url"], "http://10.0.0.1:8080")
        with mock.patch.object(tsa, "wsl_networking_mode", return_value="mirrored"), \
                mock.patch.object(tsa, "windows_host_ip", return_value="192.168.1.1"):
            self.assertEqual(tsa.load_credentials(path)["url"], "http://127.0.0.1:8080")
        with mock.patch.object(tsa, "wsl_networking_mode", return_value=None), \
                mock.patch.object(tsa, "windows_host_ip", return_value=None), \
                self.assertRaises(tsa.ApiError):
            tsa.load_credentials(path)
        for text in ("username = u\n", "[webui]\nusername = u\n", "[webui]\npassword = p\n"):
            with self.assertRaises(tsa.ApiError):
                tsa.load_credentials(self._creds_file(text))

    def test_world_readable_credentials_warn_without_showing_password(self) -> None:
        path = self._creds_file("[webui]\nusername = u\npassword = s3cret\nurl = http://h:1\n", 0o644)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            tsa.load_credentials(path)
        self.assertIn("chmod 600", err.getvalue())
        self.assertNotIn("s3cret", err.getvalue())

    def test_fetch_logs_in_lists_and_logs_out(self) -> None:
        data = [self._torrent("a.iso", 1, 1, 1, 1)]
        fake = FakeSession(info=FakeResponse(200, "[...]", data))
        with mock.patch("requests.Session", return_value=fake):
            got = tsa.fetch_api_torrents({"url": "http://h:1", "username": "u", "password": "p"})
        self.assertEqual(got, data)
        self.assertEqual(fake.calls, [("POST", "auth/login"), ("GET", "torrents/info"),
                                      ("POST", "auth/logout")])

    def test_login_success_on_both_qbittorrent_generations(self) -> None:
        creds = {"url": "http://h:1", "username": "u", "password": "p"}
        for login in (FakeResponse(204, "", cookie="QBT_SID_8080"),   # 5.x
                      FakeResponse(200, "Ok.", cookie="SID")):         # 4.x
            fake = FakeSession(login=login, info=FakeResponse(200, "[]", []))
            with mock.patch("requests.Session", return_value=fake):
                self.assertEqual(tsa.fetch_api_torrents(creds), [])

    def test_fetch_failures_raise_api_error_without_password(self) -> None:
        creds = {"url": "http://h:1", "username": "u", "password": "s3cret"}
        for fake in (FakeSession(login=FakeResponse(200, "Fails.")),
                     FakeSession(login=FakeResponse(200, "Fails.", cookie="SID")),
                     FakeSession(login=FakeResponse(204, "")),          # no session cookie
                     FakeSession(login=FakeResponse(401, "Unauthorized")),
                     FakeSession(login=FakeResponse(403, "Forbidden")),
                     FakeSession(info=FakeResponse(500, "")),
                     FakeSession(info=FakeResponse(200, "<html>"))):
            with mock.patch("requests.Session", return_value=fake):
                with self.assertRaises(tsa.ApiError) as cm:
                    tsa.fetch_api_torrents(creds)
            self.assertNotIn("s3cret", str(cm.exception))

    def test_unreachable_api(self) -> None:
        import requests
        fake = FakeSession()
        fake.post = mock.Mock(side_effect=requests.ConnectionError("refused"))
        with mock.patch("requests.Session", return_value=fake):
            with self.assertRaises(tsa.ApiError):
                tsa.fetch_api_torrents({"url": "http://h:1", "username": "u", "password": "p"})

    def _run_main(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(sys, "argv", ["torrent_seed_audit.py"] + argv), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = tsa.main()
        return rc, out.getvalue(), err.getvalue()

    def test_main_auto_falls_back_to_files_and_says_so(self) -> None:
        write_fastresume(self.dir, "a" * 40, uploaded=0, added_time=int(self.now - 60 * 86400))
        rc, out, err = self._run_main(["--backup-dir", str(self.dir),
                                       "--credentials", str(self.dir / "none")])
        self.assertEqual(rc, 0)
        self.assertIn("1 of 1 torrents below", out)
        self.assertIn("reading BT_backup files instead", err)
        self.assertIn("source: BT_backup files", err)

    def test_main_api_only_fails_instead_of_falling_back(self) -> None:
        rc, out, err = self._run_main(["--source", "api", "--credentials", str(self.dir / "none")])
        self.assertEqual(rc, 1)
        self.assertEqual(out, "")
        self.assertIn("ERROR: Web API", err)

    def test_main_uses_api_when_it_answers(self) -> None:
        path = self._creds_file("[webui]\nusername = u\npassword = p\nurl = http://h:1\n")
        data = [self._torrent("live.iso", 0, 100, 60, 100)]
        with mock.patch.object(tsa, "fetch_api_torrents", return_value=data):
            rc, out, err = self._run_main(["--credentials", path,
                                           "--backup-dir", str(self.dir / "absent")])
        self.assertEqual(rc, 0)
        self.assertIn("live.iso", out)
        self.assertIn("source: qBittorrent Web API at http://h:1 (live)", err)

    def test_tests_cannot_see_the_real_login_file(self) -> None:
        self.assertTrue(tsa.DEFAULT_CREDENTIALS.startswith("/nonexistent/"))
        with mock.patch.object(tsa, "fetch_api_torrents") as fetch:
            self._run_main(["--backup-dir", str(self.dir)])
        fetch.assert_not_called()

    def test_main_files_source_never_touches_api(self) -> None:
        write_fastresume(self.dir, "a" * 40, uploaded=0, added_time=int(self.now - 60 * 86400))
        with mock.patch.object(tsa, "fetch_api_torrents") as fetch:
            rc, _out, _err = self._run_main(["--source", "files", "--backup-dir", str(self.dir)])
        self.assertEqual(rc, 0)
        fetch.assert_not_called()

    def _users_tree(self, *users):
        """Fake /mnt/c/Users: a BT_backup under each named user; returns the glob."""
        for user in users:
            (self.dir / "Users" / user / "BT_backup").mkdir(parents=True)
        (self.dir / "Users" / "Public").mkdir(parents=True, exist_ok=True)  # no BT_backup
        return str(self.dir / "Users" / "*" / "BT_backup")

    def test_find_backup_dirs_ignores_users_without_qbittorrent(self) -> None:
        pattern = self._users_tree("alice")
        self.assertEqual(tsa.find_backup_dirs(pattern),
                         [str(self.dir / "Users" / "alice" / "BT_backup")])

    def test_main_autodetects_single_backup_dir(self) -> None:
        pattern = self._users_tree("alice")
        bt = self.dir / "Users" / "alice" / "BT_backup"
        write_fastresume(bt, "a" * 40, uploaded=0, added_time=int(self.now - 60 * 86400))
        with mock.patch.object(tsa, "BACKUP_DIR_GLOB", pattern):
            rc, out, err = self._run_main(["--source", "files"])
        self.assertEqual(rc, 0)
        self.assertIn("1 of 1 torrents below", out)

    def test_main_no_backup_dir_found_is_an_error(self) -> None:
        pattern = self._users_tree()
        with mock.patch.object(tsa, "BACKUP_DIR_GLOB", pattern):
            rc, out, err = self._run_main(["--source", "files"])
        self.assertEqual(rc, 1)
        self.assertIn("no qBittorrent BT_backup found", err)
        self.assertIn("--backup-dir", err)

    def test_main_ambiguous_backup_dirs_is_an_error(self) -> None:
        pattern = self._users_tree("alice", "bob")
        with mock.patch.object(tsa, "BACKUP_DIR_GLOB", pattern):
            rc, out, err = self._run_main(["--source", "files"])
        self.assertEqual(rc, 1)
        self.assertIn("several qBittorrent BT_backup dirs", err)
        self.assertIn("alice", err)
        self.assertIn("bob", err)

    def test_explicit_backup_dir_skips_autodetect(self) -> None:
        write_fastresume(self.dir, "a" * 40, uploaded=0, added_time=int(self.now - 60 * 86400))
        with mock.patch.object(tsa, "find_backup_dirs") as find:
            rc, _out, _err = self._run_main(["--source", "files", "--backup-dir", str(self.dir)])
        self.assertEqual(rc, 0)
        find.assert_not_called()

    def test_tests_cannot_see_the_real_backup_dir(self) -> None:
        self.assertTrue(tsa.BACKUP_DIR_GLOB.startswith("/nonexistent/"))

if __name__ == "__main__":
    unittest.main()
