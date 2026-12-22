#!/usr/bin/env python3

import hashlib
import threading
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import torrent_freshness as tf


# Keep tests independent of the real cache populated by normal CLI runs.
_TEST_CACHE_DIR = tempfile.TemporaryDirectory()
tf.RESCUEZILLA_CACHE_FILE = tf.Path(_TEST_CACHE_DIR.name) / "cache.json"


def clear_function_caches() -> None:
    tf.compiled_regex.cache_clear()
    tf.lifecycle_release_dates_from_api.cache_clear()
    tf.rocky_eol_by_major.cache_clear()
    tf.mx_upstream_variants.cache_clear()
    tf.debian_current_version.cache_clear()
    tf._ubuntu_latest_supported_codename.cache_clear()
    tf.ubuntu_codename_to_series.cache_clear()
    tf.ubuntu_release_dates_from_meta.cache_clear()
    tf.linuxmint_upstream_editions.cache_clear()
    tf.mageia_upstream.cache_clear()
    tf.lmde_upstream_latest.cache_clear()
    tf.popos_upstream_variants.cache_clear()
    tf.http_session.cache_clear()


def reset_test_state() -> None:
    tf._CACHE_DATA = None
    tf._CACHE_DIRTY = False
    clear_function_caches()
    with tf._SINGLEFLIGHT_LOCK:
        tf._SINGLEFLIGHT_INFLIGHT.clear()
    with tf.HTTP_TEXT_CACHE_LOCK:
        tf.HTTP_TEXT_CACHE.clear()
        tf.HTTP_TEXT_INFLIGHT.clear()
        tf.HTTP_TEXT_FAILED.clear()


class CompareTests(unittest.TestCase):
    def test_compare_reports_update_when_upstream_is_newer(self) -> None:
        status, detail = tf.compare("1.2", "1.3")
        self.assertEqual(status, "UPDATE")
        self.assertIn("1.2 -> 1.3", detail)

    def test_compare_reports_unknown_when_local_is_newer(self) -> None:
        status, detail = tf.compare("2.0", "1.9")
        self.assertEqual(status, "UNKNOWN")
        self.assertIn("Local appears newer than upstream", detail)


class SingleflightTests(unittest.TestCase):
    def tearDown(self) -> None:
        reset_test_state()

    def test_singleflight_runs_shared_work_once(self) -> None:
        started = threading.Event()
        release = threading.Event()
        call_count = 0
        call_lock = threading.Lock()
        results: list[int] = []

        def work() -> int:
            nonlocal call_count
            with call_lock:
                call_count += 1
            started.set()
            release.wait(timeout=1.0)
            return 42

        def runner() -> None:
            results.append(tf.singleflight("unit-test-key", work))

        t1 = threading.Thread(target=runner)
        t2 = threading.Thread(target=runner)
        t1.start()
        started.wait(timeout=1.0)
        t2.start()
        time.sleep(0.05)
        release.set()
        t1.join(timeout=1.0)
        t2.join(timeout=1.0)

        self.assertEqual(call_count, 1)
        self.assertEqual(sorted(results), [42, 42])


class CountedLruCacheTests(unittest.TestCase):
    def test_records_hit_on_repeat_call(self) -> None:
        call_count = 0

        @tf.counted_lru_cache(maxsize=4)
        def helper(x: int) -> int:
            nonlocal call_count
            call_count += 1
            return x * 2

        collector = tf.TimingCollector()
        with tf.configured_timing(collector):
            self.assertEqual(helper(3), 6)  # miss
            self.assertEqual(helper(3), 6)  # hit
            self.assertEqual(helper(4), 8)  # miss
            self.assertEqual(helper(3), 6)  # hit

        self.assertEqual(call_count, 2)
        self.assertEqual(collector.python_cache_hits, 2)

    def test_no_record_when_no_collector(self) -> None:
        @tf.counted_lru_cache(maxsize=4)
        def helper(x: int) -> int:
            return x

        # No collector configured; should not crash.
        helper(1)
        helper(1)


class MakeChecksTests(unittest.TestCase):
    def test_make_checks_includes_generated_specs(self) -> None:
        with mock.patch.object(tf, "ubuntu_supported_series", return_value=["24.04"]):
            checks = tf.make_checks([])

        names = {check.name for check in checks}
        expected = {
            "Debian amd64 DVD-1",
            "Fedora KDE aarch64",
            "Linux Mint XFCE",
            "MX Linux XFCE AHS",
            "Pop!_OS Generic",
            "Solus Plasma",
            "Ubuntu 24.04 Desktop",
            "Ubuntu 24.04 Live Server",
        }
        self.assertTrue(expected.issubset(names))

    def test_make_checks_local_only_uses_local_ubuntu_series(self) -> None:
        checks = tf.make_checks(
            ["ubuntu-24.04-desktop-amd64.iso.torrent"],
            resolve_ubuntu_series=False,
        )

        names = {check.name for check in checks}
        self.assertIn("Ubuntu 24.04 Desktop", names)
        self.assertIn("Ubuntu 24.04 Live Server", names)

    def test_make_checks_ubuntu_desktop_spec_accepts_corrected_point_release(self) -> None:
        # Ubuntu 24.04.5 desktop was withdrawn and reissued as 24.04.5.1
        # (server stayed at 24.04.5); the local/upstream patterns must accept
        # an extra point-release segment, not just one.
        checks = tf.make_checks([], resolve_ubuntu_series=False)
        with mock.patch.object(tf, "ubuntu_series_from_local", return_value=["24.04"]):
            checks = tf.make_checks(["ubuntu-24.04.5.1-desktop-amd64.iso.torrent"])
        desktop = next(c for c in checks if c.name == "Ubuntu 24.04 Desktop")

        self.assertEqual(
            desktop.local_get(["ubuntu-24.04.5.1-desktop-amd64.iso.torrent"]),
            "24.04.5.1",
        )

        html = '<a href="ubuntu-24.04.5.1-desktop-amd64.iso.torrent">torrent</a>'
        with mock.patch.object(tf, "ubuntu_release_page_text", return_value=html):
            self.assertEqual(desktop.upstream_get(), "24.04.5.1")

    def test_ubuntu_checks_report_unknown_when_listing_has_no_matching_iso(self) -> None:
        # A listing that loads but has no ISO for the series (empty, error page,
        # or only other series' files) must surface as UNKNOWN, never OK.
        with mock.patch.object(tf, "ubuntu_series_from_local", return_value=["24.04"]):
            checks = tf.make_checks(["ubuntu-24.04.5-desktop-amd64.iso.torrent"])
        listings = {
            "empty": "",
            "error page": "<html><body>503 Service Unavailable</body></html>",
            "other series only": '<a href="ubuntu-22.04.5-desktop-amd64.iso.torrent">x</a>',
        }
        for name in ("Ubuntu 24.04 Desktop", "Ubuntu 24.04 Live Server"):
            spec = next(c for c in checks if c.name == name)
            for label, html in listings.items():
                with self.subTest(check=name, listing=label), \
                     mock.patch.object(tf, "ubuntu_release_page_text", return_value=html):
                    upstream = spec.upstream_get()
                    self.assertIsNone(upstream)
                    status, detail = tf.compare("24.04.5", upstream, spec.key_func)
                    self.assertEqual(status, "UNKNOWN")
                    self.assertIn("Could not determine upstream version", detail)

    def test_make_checks_antix_spec_accepts_point_and_major_releases(self) -> None:
        checks = tf.make_checks([])
        antix = next(check for check in checks if check.name == "antiX Full x64")

        self.assertEqual(
            antix.local_get(["antiX-23.2_x64-full.iso.torrent"]),
            "23.2",
        )
        self.assertEqual(
            antix.local_get(["antiX-26_x64-full.iso.torrent"]),
            "26",
        )

        html_point = """
        <a href="https://l2.mxrepo.com/torrents/antiX-23.2_x64-full.iso.torrent">
          antiX-23.2_x64-full
        </a>
        """
        html_major = """
        <a href="https://l2.mxrepo.com/torrents/antiX-26_x64-full.iso.torrent">
          antiX-26_x64-full
        </a>
        """

        with mock.patch.object(tf, "fetch_text_cached", return_value=html_point):
            self.assertEqual(antix.upstream_get(), "23.2")

        with mock.patch.object(tf, "fetch_text_cached", return_value=html_major):
            self.assertEqual(antix.upstream_get(), "26")


    def test_make_checks_netbsd_iso_install_and_dvd_specs_are_distinct(self) -> None:
        checks = tf.make_checks([])
        iso_spec = next(c for c in checks if c.name == "NetBSD amd64 ISO")
        install_spec = next(c for c in checks if c.name == "NetBSD amd64 Install")
        dvd_spec = next(c for c in checks if c.name == "NetBSD amd64 DVD")

        filenames = [
            "NetBSD-11.0-amd64.iso.torrent",
            "NetBSD-11.0-amd64-install.img.gz.torrent",
            "NetBSD-11.0-amd64-dvd.iso.torrent",
        ]
        self.assertEqual(iso_spec.local_get(filenames), "11.0")
        self.assertEqual(install_spec.local_get(filenames), "11.0")
        self.assertEqual(dvd_spec.local_get(filenames), "11.0")

        # Each check only recognizes its own filename shape, not the others'.
        self.assertIsNone(iso_spec.local_get(["NetBSD-11.0-amd64-install.img.gz.torrent"]))
        self.assertIsNone(iso_spec.local_get(["NetBSD-11.0-amd64-dvd.iso.torrent"]))
        self.assertIsNone(install_spec.local_get(["NetBSD-11.0-amd64.iso.torrent"]))
        self.assertIsNone(dvd_spec.local_get(["NetBSD-11.0-amd64.iso.torrent"]))

    def test_make_checks_kde_neon_user_spec(self) -> None:
        checks = tf.make_checks([])
        spec = next(c for c in checks if c.name == "KDE neon User")

        self.assertEqual(
            spec.local_get(["neon-user-20260507-1322.iso.torrent"]),
            "20260507-1322",
        )
        self.assertEqual(
            spec.local_get([
                "neon-user-20260507-1322.iso.torrent",
                "neon-user-desktop-20260512-0432.iso.torrent",
            ]),
            "20260512-0432",
        )
        self.assertEqual(
            spec.local_get(["neon-user-desktop-20260513-1054.iso.torrent"]),
            "20260513-1054",
        )

        html = (
            '<a href="neon-user-desktop-20260507-1322.iso">'
            'neon-user-desktop-20260507-1322.iso</a>'
            '<a href="neon-user-desktop-20260507-1322.iso.torrent">'
            'neon-user-desktop-20260507-1322.iso.torrent</a>'
        )
        with mock.patch.object(tf, "fetch_text_cached", return_value=html):
            self.assertEqual(spec.upstream_get(), "20260507-1322")

        self.assertEqual(
            spec.local_get(["neon-user-desk-20261016-0658.iso.torrent"]),
            "20261016-0658",
        )
        desk_html = '<a href="neon-user-desk-20261016-0658.iso.torrent">x</a>'
        with mock.patch.object(tf, "fetch_text_cached", return_value=desk_html):
            self.assertEqual(spec.upstream_get(), "20261016-0658")
        self.assertIn("/neon/images/desk/user/current/", tf.KDE_NEON_USER_CURRENT_URL)

        release_dt = tf.release_date_for_check_value("KDE neon User", "20260507-1322")
        self.assertIsNotNone(release_dt)
        self.assertEqual(release_dt.strftime("%Y-%m-%d"), "2026-05-07")

    def test_make_checks_fedora_uses_stale_cache_on_upstream_error(self) -> None:
        checks = tf.make_checks([])
        spec = next(c for c in checks if c.name == "Fedora KDE x86_64")
        calls: list[tuple[str, dict[str, object]]] = []

        def fake_fetch(url: str, **kwargs: object) -> str:
            calls.append((url, kwargs))
            return '"Fedora-KDE-Desktop-Live-x86_64-44.torrent"'

        with mock.patch.object(tf, "fetch_text_cached", side_effect=fake_fetch):
            self.assertEqual(spec.upstream_get(), "44")

        self.assertEqual(calls[0][0], tf.FEDORA_TORRENTS_URL)
        self.assertFalse(calls[0][1]["stale_on_error"])

    def setUp(self) -> None:  # noqa: D401 - fresh Fedora page memo per test
        tf._FEDORA_PAGE_MEMO.clear()

    def test_fedora_release_page_probe_is_shared_across_checks(self) -> None:
        specs = [c for c in tf.make_checks([]) if c.name.startswith("Fedora ")]
        fetched: list[str] = []

        def fake_cached(url: str, **kwargs: object) -> str:
            fetched.append(url)
            if url == tf.FEDORA_TORRENTS_URL:
                raise tf.UpstreamUnavailable("down")
            raise RuntimeError("404")

        with mock.patch.object(tf, "fetch_text_cached", side_effect=fake_cached), \
             mock.patch.object(tf, "fedora_release_dates", return_value={45: None}):
            for spec in specs:
                try:
                    spec.upstream_get()
                except Exception:
                    pass
        self.assertEqual(fetched.count("https://fedoraproject.org/torrents/46/"), 1)

    def test_fedora_falls_back_to_release_page_when_manifest_unreachable(self) -> None:
        spec = next(c for c in tf.make_checks([]) if c.name == "Fedora KDE x86_64")
        page = '<li>Fedora-KDE-Desktop-Live-x86_64-45.torrent</li>'
        fetched: list[str] = []

        def fake_cached(url: str, **kwargs: object) -> str:
            fetched.append(url)
            if url == tf.FEDORA_TORRENTS_URL:
                raise tf.UpstreamUnavailable("down")
            if url == "https://fedoraproject.org/torrents/45/":
                return page
            raise RuntimeError("404")

        with mock.patch.object(tf, "fetch_text_cached", side_effect=fake_cached), \
             mock.patch.object(tf, "fedora_release_dates", return_value={44: None, 45: None}):
            self.assertEqual(spec.upstream_get(), "45")
        # 46 probed first (404), then 45 hit; stale cache never needed.
        self.assertIn("https://fedoraproject.org/torrents/46/", fetched)
        self.assertEqual(fetched[-1], "https://fedoraproject.org/torrents/45/")

    def test_fedora_uses_stale_cache_when_manifest_and_pages_fail(self) -> None:
        spec = next(c for c in tf.make_checks([]) if c.name == "Fedora KDE x86_64")

        def fake_cached(url: str, **kwargs: object) -> str:
            if url == tf.FEDORA_TORRENTS_URL and kwargs.get("stale_on_error"):
                return '"Fedora-KDE-Desktop-Live-x86_64-44.torrent"'
            raise RuntimeError("down")

        with mock.patch.object(tf, "fetch_text_cached", side_effect=fake_cached), \
             mock.patch.object(tf, "fedora_release_dates", return_value={44: None}):
            self.assertEqual(spec.upstream_get(), "44")

    def test_make_checks_alpine_standard_spec(self) -> None:
        checks = tf.make_checks([])
        spec = next(c for c in checks if c.name == "Alpine Standard x86_64")

        self.assertEqual(
            spec.local_get(["alpine-standard-3.23.3-x86_64.iso.torrent"]),
            "3.23.3",
        )
        self.assertEqual(
            spec.local_get([
                "alpine-standard-3.23.0-x86_64.iso.torrent",
                "alpine-standard-3.23.3-x86_64.iso.torrent",
            ]),
            "3.23.3",
        )

        # FossTorrents page advertises multiple arches; only x86_64 should be picked.
        html = (
            '<a href="...">alpine-standard-3.23.3-aarch64.iso</a>'
            '<a href="...">alpine-standard-3.23.3-x86_64.iso</a>'
            '<a href="...">alpine-standard-3.23.3-x86.iso</a>'
        )
        with mock.patch.object(tf, "fetch_text_cached", return_value=html):
            self.assertEqual(spec.upstream_get(), "3.23.3")

    def test_make_checks_lmde_cinnamon_spec(self) -> None:
        checks = tf.make_checks([])
        spec = next(c for c in checks if c.name == "LMDE Cinnamon 64-bit")

        self.assertEqual(
            spec.local_get(["lmde-7-cinnamon-64bit.iso.torrent"]),
            "7",
        )
        self.assertEqual(
            spec.local_get([
                "lmde-6-cinnamon-64bit.iso.torrent",
                "lmde-7-cinnamon-64bit.iso.torrent",
            ]),
            "7",
        )

        # Mirror autoindex lists every historical LMDE ISO; the regex must pick the highest
        # 64-bit cinnamon entry and ignore 32-bit / other-edition rows.
        html = (
            '<a href="lmde-5-cinnamon-32bit.iso">lmde-5-cinnamon-32bit.iso</a>'
            '<a href="lmde-6-cinnamon-64bit.iso">lmde-6-cinnamon-64bit.iso</a>'
            '<a href="lmde-7-cinnamon-64bit.iso">lmde-7-cinnamon-64bit.iso</a>'
            '<a href="lmde-7-cinnamon-32bit.iso">lmde-7-cinnamon-32bit.iso</a>'
        )
        with mock.patch.object(tf, "fetch_text_cached", return_value=html), \
             mock.patch.object(tf, "singleflight", side_effect=lambda _key, fn: fn()):
            self.assertEqual(spec.upstream_get(), "7")

    def test_make_checks_ubuntu_flavor_specs(self) -> None:
        with mock.patch.object(tf, "ubuntu_supported_series", return_value=["26.04"]):
            checks = tf.make_checks([])
        flavors = (
            ("Kubuntu 26.04 Desktop", "kubuntu"),
            ("Xubuntu 26.04 Desktop", "xubuntu"),
            ("Lubuntu 26.04 Desktop", "lubuntu"),
            ("Ubuntu Studio 26.04 Desktop", "ubuntustudio"),
            ("Ubuntu Budgie 26.04 Desktop", "ubuntu-budgie"),
        )
        for name, slug in flavors:
            with self.subTest(name=name):
                spec = next(c for c in checks if c.name == name)

                self.assertEqual(
                    spec.local_get([f"{slug}-26.04-desktop-amd64.iso.torrent"]),
                    "26.04",
                )
                self.assertEqual(
                    spec.local_get([
                        f"{slug}-26.04-desktop-amd64.iso.torrent",
                        f"{slug}-26.04.1-desktop-amd64.iso.torrent",
                    ]),
                    "26.04.1",
                )

                html = (
                    f'<a href="{slug}-26.04-desktop-amd64.iso.torrent">torrent</a>'
                )
                with mock.patch.object(tf, "fetch_text_cached", return_value=html):
                    self.assertEqual(spec.upstream_get(), "26.04")

    def test_make_checks_proxmox_mail_gateway_spec(self) -> None:
        checks = tf.make_checks([])
        spec = next(c for c in checks if c.name == "Proxmox Mail Gateway")

        self.assertEqual(
            spec.local_get(["proxmox-mail-gateway_9.0-1.torrent"]),
            "9.0-1",
        )
        # Upstream renamed to `_X.Y-Z.iso.torrent`; legacy local files without
        # the .iso infix must still parse.
        self.assertEqual(
            spec.local_get(["proxmox-mail-gateway_9.1-1.iso.torrent"]),
            "9.1-1",
        )

        html = '<a href="/images/download/pmg/iso/proxmox-mail-gateway_9.0-1.torrent">PMG</a>'
        with mock.patch.object(tf, "fetch_text_cached", return_value=html):
            self.assertEqual(spec.upstream_get(), "9.0-1")

        html_new = '<a href="https://enterprise.proxmox.com/iso/proxmox-mail-gateway_9.1-1.iso.torrent">PMG</a>'
        with mock.patch.object(tf, "fetch_text_cached", return_value=html_new):
            self.assertEqual(spec.upstream_get(), "9.1-1")

    def test_make_checks_proxmox_datacenter_manager_spec(self) -> None:
        checks = tf.make_checks([])
        spec = next(c for c in checks if c.name == "Proxmox Datacenter Manager")

        self.assertEqual(
            spec.local_get(["proxmox-datacenter-manager_1.0-2.torrent"]),
            "1.0-2",
        )
        # Upstream renamed to `_X.Y-Z.iso.torrent` at 1.1; legacy local files
        # without the .iso infix must still parse.
        self.assertEqual(
            spec.local_get(["proxmox-datacenter-manager_1.1-1.iso.torrent"]),
            "1.1-1",
        )

        html = '<a href="/images/download/pdm/iso/proxmox-datacenter-manager_1.0-2.torrent">PDM</a>'
        with mock.patch.object(tf, "fetch_text_cached", return_value=html):
            self.assertEqual(spec.upstream_get(), "1.0-2")

        html_new = '<a href="/images/download/pdm/iso/proxmox-datacenter-manager_1.1-1.iso.torrent">PDM</a>'
        with mock.patch.object(tf, "fetch_text_cached", return_value=html_new):
            self.assertEqual(spec.upstream_get(), "1.1-1")

    def test_make_checks_proxmox_ve_spec(self) -> None:
        checks = tf.make_checks([])
        spec = next(c for c in checks if c.name == "Proxmox VE")

        self.assertEqual(
            spec.local_get(["proxmox-ve_9.2-1.iso.torrent"]),
            "9.2-1",
        )
        html = '<a href="/images/download/iso/proxmox-ve_9.2-1.iso.torrent">PVE</a>'
        with mock.patch.object(tf, "fetch_text_cached", return_value=html):
            self.assertEqual(spec.upstream_get(), "9.2-1")

        # Regression: an arm64 build alongside amd64 must not shadow or break
        # the amd64 match — the arm64 filename's "-arm64" segment breaks the
        # regex's expected "<version><.iso>?.torrent" contiguity, so it's
        # naturally skipped and the amd64 entry still resolves.
        html_dual_arch = (
            '<a href="https://enterprise.proxmox.com/iso/proxmox-ve_9.2-1-arm64.iso.torrent">arm64</a>'
            '<a href="https://enterprise.proxmox.com/iso/proxmox-ve_9.2-1.iso.torrent">amd64</a>'
        )
        with mock.patch.object(tf, "fetch_text_cached", return_value=html_dual_arch):
            self.assertEqual(spec.upstream_get(), "9.2-1")

    def test_make_checks_proxmox_backup_server_spec(self) -> None:
        checks = tf.make_checks([])
        spec = next(c for c in checks if c.name == "Proxmox Backup Server")

        self.assertEqual(
            spec.local_get(["proxmox-backup-server_4.2-1.iso.torrent"]),
            "4.2-1",
        )
        html = '<a href="/images/download/iso/proxmox-backup-server_4.2-1.iso.torrent">PBS</a>'
        with mock.patch.object(tf, "fetch_text_cached", return_value=html):
            self.assertEqual(spec.upstream_get(), "4.2-1")

    def test_make_checks_slackware_64bit_spec(self) -> None:
        checks = tf.make_checks([])
        spec = next(c for c in checks if c.name == "Slackware 64-bit")

        self.assertEqual(
            spec.local_get(["slackware64-15.0-install-dvd.torrent"]),
            "15.0",
        )
        # 32-bit variant must NOT match (policy: 64-bit only).
        self.assertIsNone(spec.local_get(["slackware-15.0-install-dvd.torrent"]))

        # Seedbox root lists several versions; newest 64-bit wins.
        html = (
            '<a href="/torrents/slackware64-15.0-install-dvd.torrent">x</a>'
            '<a href="/torrents/slackware64-14.2-install-dvd.torrent">y</a>'
            '<a href="/torrents/slackware-15.0-install-dvd.torrent">32bit</a>'
        )
        with mock.patch.object(tf, "fetch_text_cached", return_value=html):
            self.assertEqual(spec.upstream_get(), "15.0")

    def test_make_checks_clonezilla_resolves_from_fosstorrents(self) -> None:
        checks = tf.make_checks([])
        spec = next(c for c in checks if c.name == "Clonezilla Live amd64")

        self.assertEqual(
            spec.local_get(["clonezilla-live-3.3.1-35-amd64.iso.torrent"]),
            "3.3.1-35",
        )
        # Upstream comparison target is the latest version with an actual torrent
        # (FossTorrents), newest wins — NOT clonezilla.org's official version.
        html = (
            '<a>clonezilla-live-3.3.1-35-amd64.iso</a>'
            '<a>clonezilla-live-3.3.0-33-amd64.iso</a>'
        )
        with mock.patch.object(tf, "fetch_text_cached", return_value=html):
            self.assertEqual(spec.upstream_get(), "3.3.1-35")

    def test_clonezilla_pending_detail_when_official_leads_torrent(self) -> None:
        # Official ahead of the available torrent -> informational pending note.
        with mock.patch.object(tf, "clonezilla_official_version", return_value="3.3.2-31"):
            detail = tf.clonezilla_pending_detail("Clonezilla Live amd64", "3.3.1-35")
        self.assertIsNotNone(detail)
        self.assertIn("3.3.2-31", detail)
        self.assertIn("pending", detail.lower())
        # Official equal to torrent -> no note.
        with mock.patch.object(tf, "clonezilla_official_version", return_value="3.3.1-35"):
            self.assertIsNone(tf.clonezilla_pending_detail("Clonezilla Live amd64", "3.3.1-35"))
        # Non-Clonezilla check -> no note (and never fetches the official version).
        self.assertIsNone(tf.clonezilla_pending_detail("Arch Linux ISO", "2026.06.01"))

    def test_clonezilla_official_version_uses_stale_on_error(self) -> None:
        # clonezilla.org is annotation-only; a transient failure should return the
        # stale cached value rather than burning time on retries or long timeouts.
        # A 6-hour TTL means the cache expires far less often than the 30-min default.
        with mock.patch.object(tf, "fetch_text_cached", return_value="") as mock_ftc:
            with mock.patch.object(tf, "latest_value_from_text", return_value="3.3.1-35"):
                tf.clonezilla_official_version()
        kw = mock_ftc.call_args.kwargs
        self.assertTrue(kw.get("stale_on_error"),
                        "clonezilla_official_version must pass stale_on_error=True")
        self.assertEqual(kw.get("retries"), 0,
                         "clonezilla_official_version must pass retries=0")
        self.assertIsNotNone(kw.get("timeout"),
                             "clonezilla_official_version must pass an explicit timeout")
        self.assertLessEqual(kw.get("timeout"), 4,
                             "clonezilla_official_version timeout must be <=4s for annotation-only fetch")
        self.assertGreaterEqual(kw.get("max_age_seconds", 0), 6 * 60 * 60,
                                "clonezilla_official_version must use >=6h cache TTL")

    def test_make_checks_truenas_scale_spec(self) -> None:
        checks = tf.make_checks([])
        spec = next(c for c in checks if c.name == "TrueNAS SCALE")

        self.assertEqual(
            spec.local_get(["TrueNAS-SCALE-25.10.3.1.iso.torrent"]),
            "25.10.3.1",
        )
        self.assertEqual(
            spec.local_get([
                "TrueNAS-SCALE-25.10.2.iso.torrent",
                "TrueNAS-SCALE-25.10.3.1.iso.torrent",
            ]),
            "25.10.3.1",
        )

        # FossTorrents page text exposes the version in title/meta — torrent filename
        # itself isn't visible in the rendered HTML (thankyou-page indirection).
        html = (
            '<title>TrueNAS 25.10.3.1 Torrents</title>'
            '<meta name="description" content="Get the latest torrents for TrueNAS 25.10.3.1." />'
        )
        with mock.patch.object(tf, "fetch_text_cached", return_value=html):
            self.assertEqual(spec.upstream_get(), "25.10.3.1")

    def test_make_checks_systemrescue_spec(self) -> None:
        checks = tf.make_checks([])
        spec = next(c for c in checks if c.name == "SystemRescue amd64")

        self.assertEqual(
            spec.local_get(["systemrescue-13.00-amd64.iso.torrent"]),
            "13.00",
        )
        self.assertEqual(
            spec.local_get([
                "systemrescue-12.01-amd64.iso.torrent",
                "systemrescue-13.00-amd64.iso.torrent",
            ]),
            "13.00",
        )

        html = (
            '<a href="...">systemrescue-13.00-amd64.iso</a>'
            '<a href="...">systemrescue-13.00-amd64.iso.torrent</a>'
        )
        with mock.patch.object(tf, "fetch_text_cached", return_value=html):
            self.assertEqual(spec.upstream_get(), "13.00")

    def test_make_checks_cachyos_desktop_spec(self) -> None:
        checks = tf.make_checks([])
        desktop = next(c for c in checks if c.name == "CachyOS Desktop")
        self.assertNotIn("CachyOS Handheld", {c.name for c in checks})

        self.assertEqual(
            desktop.local_get(["cachyos-desktop-linux-260809.torrent"]),
            "260809",
        )
        # Doesn't pick up a different edition's filename shape.
        self.assertIsNone(desktop.local_get(["cachyos-handheld-linux-260628.torrent"]))

        html = '<a href="...">cachyos-desktop-linux-260907.iso</a>'
        with mock.patch.object(tf, "fetch_text_cached", return_value=html):
            self.assertEqual(desktop.upstream_get(), "260907")

    def test_make_checks_ninefront_spec(self) -> None:
        checks = tf.make_checks([])
        spec = next(c for c in checks if c.name == "9front amd64")

        self.assertEqual(
            spec.local_get(["9front-11554.amd64.iso.gz.torrent"]),
            "11554",
        )
        self.assertEqual(
            spec.local_get([
                "9front-11000.amd64.iso.gz.torrent",
                "9front-11554.amd64.iso.gz.torrent",
            ]),
            "11554",
        )

        # 9front dir listing pairs each .iso.gz with a .iso.gz.torrent; only
        # amd64 torrents should match (386 and arm64 entries must be ignored).
        html = (
            '<a href="9front-11554.386.iso.gz.torrent">386</a>'
            '<a href="9front-11554.amd64.iso.gz.torrent">amd64</a>'
            '<a href="9front-11554.arm64.qcow2.gz.torrent">arm64</a>'
        )
        with mock.patch.object(tf, "fetch_text_cached", return_value=html):
            self.assertEqual(spec.upstream_get(), "11554")

    def test_make_checks_ninefront_uses_stale_cache_on_fetch_error(self) -> None:
        reset_test_state()
        try:
            checks = tf.make_checks([])
            spec = next(c for c in checks if c.name == "9front amd64")
            html = '<a href="9front-11554.amd64.iso.gz.torrent">amd64</a>'
            text_key, ts_key = tf.http_text_cache_keys(tf.NINEFRONT_ISO_URL)
            tf.cache_set(text_key, html)
            tf.cache_set(ts_key, "1")

            with mock.patch.object(tf, "fetch_text", side_effect=RuntimeError("reset")) as fetch_mock:
                self.assertEqual(spec.upstream_get(), "11554")

            fetch_mock.assert_called_once()
        finally:
            reset_test_state()

    def test_make_checks_ninefront_fetch_error_is_upstream_unavailable(self) -> None:
        reset_test_state()
        try:
            checks = tf.make_checks([])
            spec = next(c for c in checks if c.name == "9front amd64")

            with mock.patch.object(tf, "fetch_text", side_effect=RuntimeError("reset")):
                result = tf.run_single_check(
                    spec,
                    ["9front-11554.amd64.iso.gz.torrent"],
                    strict_foss=False,
                    config=tf.RuntimeConfig(http_workers=1),
                )

            self.assertEqual(result.status, "UNKNOWN")
            self.assertEqual(result.local, "11554")
            self.assertIsNone(result.upstream)
            self.assertIn("Upstream unavailable", result.detail)
        finally:
            reset_test_state()

    def test_make_checks_nixos_graphical_spec(self) -> None:
        checks = tf.make_checks([])
        spec = next(c for c in checks if c.name == "NixOS Graphical x86_64")

        self.assertEqual(
            spec.local_get(["nixos-graphical-25.11.10470.0c88e1f2bdb9-x86_64-linux.iso.torrent"]),
            "25.11.10470.0c88e1f2bdb9",
        )
        # Build numbers monotonically increase, so the higher one wins regardless of hash.
        self.assertEqual(
            spec.local_get([
                "nixos-graphical-25.11.10134.26ef669cffa9-x86_64-linux.iso.torrent",
                "nixos-graphical-25.11.10470.0c88e1f2bdb9-x86_64-linux.iso.torrent",
            ]),
            "25.11.10470.0c88e1f2bdb9",
        )

        with mock.patch.object(
            tf,
            "fetch_redirect_location_cached",
            return_value="https://github.com/AnimMouse/NixOS-ISO-Torrents/releases/tag/v25.11.10470.0c88e1f2bdb9",
        ):
            self.assertEqual(spec.upstream_get(), "25.11.10470.0c88e1f2bdb9")

        # Atom feed entries embed the tag inside <id> URIs, and remain the fallback
        # if the lightweight latest-release redirect is unavailable or unparseable.
        atom = (
            '<id>tag:github.com,2008:Repository/493723127/v25.11.10134.26ef669cffa9</id>'
            '<id>tag:github.com,2008:Repository/493723127/v25.11.10470.0c88e1f2bdb9</id>'
        )
        with (
            mock.patch.object(tf, "fetch_redirect_location_cached", return_value=None),
            mock.patch.object(tf, "fetch_text_cached", return_value=atom),
        ):
            self.assertEqual(spec.upstream_get(), "25.11.10470.0c88e1f2bdb9")

    def test_make_checks_parrot_os_security_spec(self) -> None:
        checks = tf.make_checks([])
        spec = next(c for c in checks if c.name == "Parrot OS Security amd64")

        self.assertEqual(
            spec.local_get(["Parrot-security-7.2_amd64.iso.torrent"]),
            "7.2",
        )
        self.assertEqual(
            spec.local_get([
                "Parrot-security-7.1_amd64.iso.torrent",
                "Parrot-security-7.2_amd64.iso.torrent",
            ]),
            "7.2",
        )

        # Parent ISO dir lists version subdirectories alongside non-version entries.
        html = (
            '<a href="../">../</a>'
            '<a href="6.3.2/">6.3.2/</a>'
            '<a href="7.1/">7.1/</a>'
            '<a href="7.2/">7.2/</a>'
            '<a href="caine/">caine/</a>'
            '<a href="latest/">latest/</a>'
        )
        def fake_fetch_72(url, *args, **kwargs):
            if url == tf.PARROT_ISO_ROOT_URL:
                return html
            return 'Parrot-security-7.2_amd64.iso.torrent'  # version dir contains torrent

        with mock.patch.object(tf, "fetch_text_cached", side_effect=fake_fetch_72):
            self.assertEqual(spec.upstream_get(), "7.2")

    def test_make_checks_parrot_dir_listing_suppressed_when_torrent_missing(self) -> None:
        # Directory lists 7.3 but torrent not yet in the version dir — should not report 7.3.
        reset_test_state()
        try:
            checks = tf.make_checks([])
            spec = next(c for c in checks if c.name == "Parrot OS Security amd64")
            root_html = '<a href="7.2/">7.2/</a><a href="7.3/">7.3/</a>'

            def fake_fetch(url, *args, **kwargs):
                # Version dir for 7.3 exists but has no .torrent yet; download page has no version info
                return root_html

            with mock.patch.object(tf, "fetch_text_cached", side_effect=fake_fetch):
                result = spec.upstream_get()

            self.assertNotEqual(result, "7.3")
        finally:
            reset_test_state()

    def test_make_checks_parrot_dir_listing_accepted_when_torrent_present(self) -> None:
        # Directory lists 7.3 and torrent is in the version dir — should report 7.3.
        reset_test_state()
        try:
            checks = tf.make_checks([])
            spec = next(c for c in checks if c.name == "Parrot OS Security amd64")
            root_html = '<a href="7.2/">7.2/</a><a href="7.3/">7.3/</a>'

            def fake_fetch(url, *args, **kwargs):
                if url == tf.PARROT_ISO_ROOT_URL:
                    return root_html
                return 'Parrot-security-7.3_amd64.iso.torrent'  # version dir contains torrent

            with mock.patch.object(tf, "fetch_text_cached", side_effect=fake_fetch):
                result = spec.upstream_get()

            self.assertEqual(result, "7.3")
        finally:
            reset_test_state()

    def test_make_checks_parrot_uses_stale_cache_on_http_502(self) -> None:
        reset_test_state()
        try:
            checks = tf.make_checks([])
            spec = next(c for c in checks if c.name == "Parrot OS Security amd64")
            html = '<a href="7.2/">7.2/</a>'
            text_key, ts_key = tf.http_text_cache_keys(tf.PARROT_ISO_ROOT_URL)
            tf.cache_set(text_key, html)
            tf.cache_set(ts_key, "1")

            with mock.patch.object(tf, "fetch_text", side_effect=RuntimeError("HTTP 502")) as fetch_mock:
                self.assertEqual(spec.upstream_get(), "7.2")

            # called at least once (root dir stale hit + version dir miss)
            fetch_mock.assert_called()
        finally:
            reset_test_state()

    def test_make_checks_parrot_falls_back_to_download_page_on_http_502(self) -> None:
        reset_test_state()
        try:
            checks = tf.make_checks([])
            spec = next(c for c in checks if c.name == "Parrot OS Security amd64")
            page = (
                "<h1>Download ParrotOS</h1>"
                "<p>Latest: v7.2</p>"
                '<a href="https://deb.parrot.sh/parrot/iso/7.2/signed-hashes.txt">Check Hashes</a>'
            )

            ver_dir_72 = 'Parrot-security-7.2_amd64.iso.torrent'

            def fake_fetch(url: str, *args, **kwargs) -> str:
                if url == tf.PARROT_ISO_ROOT_URL:
                    raise RuntimeError("HTTP 502")
                if url == tf.PARROT_DOWNLOAD_URL:
                    return page
                if url == f"{tf.PARROT_ISO_ROOT_URL}7.2/":
                    return ver_dir_72
                raise AssertionError(f"unexpected URL: {url}")

            with mock.patch.object(tf, "fetch_text_cached", side_effect=fake_fetch):
                self.assertEqual(spec.upstream_get(), "7.2")
        finally:
            reset_test_state()

    def test_make_checks_parrot_http_502_is_upstream_unavailable(self) -> None:
        reset_test_state()
        try:
            checks = tf.make_checks([])
            spec = next(c for c in checks if c.name == "Parrot OS Security amd64")

            with mock.patch.object(tf, "fetch_text", side_effect=RuntimeError("HTTP 502")):
                result = tf.run_single_check(
                    spec,
                    ["Parrot-security-7.2_amd64.iso.torrent"],
                    strict_foss=False,
                    config=tf.RuntimeConfig(http_workers=1),
                )

            self.assertEqual(result.status, "UNKNOWN")
            self.assertEqual(result.local, "7.2")
            self.assertIsNone(result.upstream)
            self.assertIn("Upstream unavailable", result.detail)
        finally:
            reset_test_state()

    def test_make_checks_bazzite_editions_resolve_independently(self) -> None:
        # Bazzite's 10 edition/GPU/form-factor variants build independently and
        # can genuinely sit on different versions at once — each check must only
        # pick up its own <h3> label's version, not a neighboring edition's.
        checks = tf.make_checks([])
        desktop = next(c for c in checks if c.name == "Bazzite Desktop")
        nvidia_open_gnome = next(c for c in checks if c.name == "Bazzite Desktop Nvidia Open GNOME")
        deck_nvidia_gnome = next(c for c in checks if c.name == "Bazzite Deck Nvidia GNOME")

        self.assertEqual(
            desktop.local_get(["bazzite-44.20260929-stable-amd64.iso.torrent"]),
            "44.20260929",
        )
        # Doesn't pick up a different edition's filename shape.
        self.assertIsNone(desktop.local_get(["bazzite-44.20260929-gnome-stable-amd64.iso.torrent"]))

        html = (
            '<h3><span class="bold">Bazzite</span> - 44.20260929</h3>'
            '<h3><span class="bold">Nvidia Open - GNOME</span> - 44.20260921</h3>'
            '<h3><span class="bold">Deck - Nvidia Stable - GNOME</span> - 44.20260929</h3>'
        )
        with mock.patch.object(tf, "fetch_text_cached", return_value=html):
            self.assertEqual(desktop.upstream_get(), "44.20260929")
            self.assertEqual(nvidia_open_gnome.upstream_get(), "44.20260921")
            self.assertEqual(deck_nvidia_gnome.upstream_get(), "44.20260929")

    def test_make_checks_bazzite_deck_nvidia_accepts_home_theater_heading(self) -> None:
        # FossTorrents relabeled the Deck Nvidia builds as "Home Theater - Nvidia
        # Stable" (filenames stayed deck-nvidia-*); either heading must resolve,
        # and "Nvidia Stable" (PC) must not be confused with the Home Theater one.
        checks = tf.make_checks([])
        deck_nvidia = next(c for c in checks if c.name == "Bazzite Deck Nvidia")
        deck_nvidia_gnome = next(c for c in checks if c.name == "Bazzite Deck Nvidia GNOME")
        pc_nvidia = next(c for c in checks if c.name == "Bazzite Desktop Nvidia")

        new_html = (
            '<h3><span class="bold">Home Theater - Nvidia Stable</span> - 45.20261117.1</h3>'
            '<h3><span class="bold">Home Theater - Nvidia Stable - GNOME</span> - 45.20261118</h3>'
            '<h3><span class="bold">Nvidia Stable</span> - 45.20261101</h3>'
        )
        old_html = '<h3><span class="bold">Deck - Nvidia Stable</span> - 44.20260929</h3>'
        with mock.patch.object(tf, "fetch_text_cached", return_value=new_html):
            self.assertEqual(deck_nvidia.upstream_get(), "45.20261117.1")
            self.assertEqual(deck_nvidia_gnome.upstream_get(), "45.20261118")
            self.assertEqual(pc_nvidia.upstream_get(), "45.20261101")
        with mock.patch.object(tf, "fetch_text_cached", return_value=old_html):
            self.assertEqual(deck_nvidia.upstream_get(), "44.20260929")

    def test_make_checks_bazzite_local_accepts_live_infix(self) -> None:
        # From 45.20261123 FossTorrents filenames carry a "-live" infix; old-style
        # names (e.g. a not-yet-rebuilt edition) must still match, and the newest wins.
        checks = tf.make_checks([])
        deck_nvidia_gnome = next(c for c in checks if c.name == "Bazzite Deck Nvidia GNOME")
        desktop = next(c for c in checks if c.name == "Bazzite Desktop")
        self.assertEqual(
            deck_nvidia_gnome.local_get([
                "bazzite-45.20261117.1-deck-nvidia-gnome-stable-amd64.iso.torrent",
                "bazzite-45.20261123-deck-nvidia-gnome-stable-live-amd64.iso.torrent",
            ]),
            "45.20261123",
        )
        self.assertEqual(
            desktop.local_get(["bazzite-45.20261123-stable-live-amd64.iso.torrent"]),
            "45.20261123",
        )
        # "-live" infix must not let a different edition's file match.
        self.assertIsNone(desktop.local_get(["bazzite-45.20261123-gnome-stable-live-amd64.iso.torrent"]))

    def test_make_checks_kaos_spec(self) -> None:
        checks = tf.make_checks([])
        spec = next(c for c in checks if c.name == "KaOS x86_64")

        self.assertEqual(
            spec.local_get(["KaOS-2026.09-x86_64.iso.torrent"]),
            "2026.09",
        )
        self.assertEqual(
            spec.local_get([
                "KaOS-2026.06-x86_64.iso.torrent",
                "KaOS-2026.09-x86_64.iso.torrent",
            ]),
            "2026.09",
        )

        html = '<a href="...">KaOS-2026.12-x86_64.iso</a>'
        with mock.patch.object(tf, "fetch_text_cached", return_value=html):
            self.assertEqual(spec.upstream_get(), "2026.12")

    def test_make_checks_zorin_os_core_spec(self) -> None:
        checks = tf.make_checks([])
        spec = next(c for c in checks if c.name == "Zorin OS Core 64-bit")

        self.assertEqual(
            spec.local_get(["Zorin-OS-18.1-Core-64-bit.iso.torrent"]),
            "18.1",
        )
        self.assertEqual(
            spec.local_get([
                "Zorin-OS-18-Core-64-bit.iso.torrent",
                "Zorin-OS-18.1-Core-64-bit.iso.torrent",
            ]),
            "18.1",
        )

        # FossTorrents page snippet — magnet dn= and ws= entries embed the version.
        html = (
            'magnet:?xt=urn:btih:abc&dn=Zorin-OS-18.1-Core-64-bit.iso&tr=udp://example'
            '&ws=http://mirror.example/zorinos/18/Zorin-OS-18.1-Core-64-bit.iso'
            '&ws=http://mirror.example/zorinos/18/Zorin-OS-18.1-Education-64-bit.iso'
        )
        with mock.patch.object(tf, "fetch_text_cached", return_value=html):
            self.assertEqual(spec.upstream_get(), "18.1")

    def test_make_checks_includes_modarchive_additions(self) -> None:
        checks = tf.make_checks([])
        names = [c.name for c in checks]
        self.assertIn("modarchive additions", names)

    def test_modarchive_additions_local_get_parses_year(self) -> None:
        checks = tf.make_checks([])
        spec = next(c for c in checks if c.name == "modarchive additions")
        self.assertEqual(spec.local_get(["modarchive_2024_additions.torrent"]), "2024")
        self.assertEqual(spec.local_get(["modarchive_2023_additions.torrent"]), "2023")
        self.assertIsNone(spec.local_get(["modarchive_2007_official_snapshot_120000_modules.torrent"]))

    def test_rescuezilla_specs_pick_per_policy_codename(self) -> None:
        filenames = [
            "rescuezilla-2.6.2-64bit.resolute.iso.torrent",
            "rescuezilla-2.6.2-64bit.questing.iso.torrent",
        ]
        with mock.patch.object(tf, "ubuntu_latest_supported_lts_codename", return_value="resolute"), \
             mock.patch.object(tf, "ubuntu_latest_supported_interim_codename", return_value="questing"):
            checks = tf.make_checks(filenames)
            lts = next(c for c in checks if c.name == "Rescuezilla 64-bit")
            interim = next(c for c in checks if c.name == "Rescuezilla 64-bit Interim")
            self.assertEqual(lts.local_get(filenames), "2.6.2-64bit.resolute")
            self.assertEqual(interim.local_get(filenames), "2.6.2-64bit.questing")

    def test_rescuezilla_local_for_codename_falls_back_when_codename_missing(self) -> None:
        filenames = ["rescuezilla-2.6.2-64bit.resolute.iso.torrent"]
        # Codename resolution failed (None) — pick any rescuezilla file rather than nothing.
        self.assertEqual(
            tf.rescuezilla_local_for_codename(filenames, None),
            "2.6.2-64bit.resolute",
        )
        # Policy codename has no matching local file — fall back to any rescuezilla file.
        self.assertEqual(
            tf.rescuezilla_local_for_codename(filenames, "questing"),
            "2.6.2-64bit.resolute",
        )


class ResultHelperTests(unittest.TestCase):
    def setUp(self) -> None:
        self.spec = tf.CheckSpec(
            "Demo Check",
            lambda _: None,
            lambda: None,
            tf.numeric_key,
        )

    def test_finalize_standard_result_merges_unknown_details(self) -> None:
        with mock.patch.object(tf, "annotate_result", side_effect=lambda result: result), \
             mock.patch.object(tf, "upstream_activity_detail", return_value="activity stale"), \
             mock.patch.object(tf, "stale_detail_if_unmaintained", return_value="source may be stale"), \
             mock.patch.object(tf, "distro_eol_detail_if_unsupported", return_value="support ended"):
            result = tf.finalize_standard_result(
                self.spec,
                "Official",
                ["https://example.invalid/releases"],
                "1.0",
                "1.0",
            )

        self.assertEqual(result.status, "UNKNOWN")
        self.assertIn("activity stale", result.detail)
        self.assertIn("support ended", result.detail)
        self.assertIn("source: https://example.invalid/releases", result.detail)

    def test_build_unknown_result_appends_stale_and_eol_detail(self) -> None:
        with mock.patch.object(tf, "annotate_result", side_effect=lambda result: result), \
             mock.patch.object(tf, "stale_detail_if_unmaintained", return_value="source may be stale"), \
             mock.patch.object(tf, "distro_eol_detail_if_unsupported", return_value="support ended"):
            result = tf.build_unknown_result(
                self.spec,
                "Official",
                "1.0",
                "upstream unavailable",
            )

        self.assertEqual(result.status, "UNKNOWN")
        self.assertEqual(result.source, "Official")
        self.assertIn("support ended", result.detail)
        self.assertIn("upstream unavailable", result.detail)
        self.assertIn("source may be stale", result.detail)

    def test_format_timing_summary_includes_totals_and_checks(self) -> None:
        summary = tf.RunTimingSummary(
            total_seconds=1.5,
            checks=[tf.CheckTiming("Demo Check", "OK", 0.25)],
            fetch_calls=4,
            cache_hits=2,
            disk_cache_hits=10,
            inflight_waits=1,
            live_fetches=2,
            live_fetch_seconds=0.8,
            fetches=[tf.FetchTiming("https://example.invalid/releases", 0.5, 1)],
            python_cache_hits=7,
        )

        lines = tf.format_timing_summary(summary)

        self.assertIn("TIMINGS | total=1.500s", lines[0])
        self.assertIn("fetches=4", lines[0])
        self.assertIn("disk=10", lines[0])
        self.assertIn("mem=2", lines[0])
        self.assertIn("py_cache=7", lines[0])
        self.assertIn("TIMING |   0.25s | OK", lines[1])
        self.assertIn("FETCH  |   0.50s | x1", lines[2])
        self.assertNotIn("parallelism", lines[0])

    def test_format_timing_summary_shows_parallelism_when_fetches_exceed_wall_time(self) -> None:
        summary = tf.RunTimingSummary(
            total_seconds=20.0,
            checks=[tf.CheckTiming("Demo Check", "OK", 7.0)],
            fetch_calls=83,
            cache_hits=30,
            disk_cache_hits=0,
            inflight_waits=34,
            live_fetches=53,
            live_fetch_seconds=78.0,
            fetches=[],
        )
        lines = tf.format_timing_summary(summary)
        self.assertIn("par=3.9x", lines[0])

    def test_format_timing_summary_respects_top_n(self) -> None:
        summary = tf.RunTimingSummary(
            total_seconds=2.0,
            checks=[
                tf.CheckTiming("Fast", "OK", 0.10),
                tf.CheckTiming("Slow", "OK", 0.50),
            ],
            fetch_calls=0,
            cache_hits=0,
            disk_cache_hits=0,
            inflight_waits=0,
            live_fetches=0,
            live_fetch_seconds=0.0,
            fetches=[],
        )

        lines = tf.format_timing_summary(summary, top_n=1)

        self.assertEqual(len(lines), 2)
        self.assertIn("Slow", lines[1])

    def test_format_timing_summary_can_show_all(self) -> None:
        summary = tf.RunTimingSummary(
            total_seconds=2.0,
            checks=[
                tf.CheckTiming("Fast", "OK", 0.10),
                tf.CheckTiming("Slow", "OK", 0.50),
            ],
            fetch_calls=0,
            cache_hits=0,
            disk_cache_hits=0,
            inflight_waits=0,
            live_fetches=0,
            live_fetch_seconds=0.0,
            fetches=[
                tf.FetchTiming("https://slow.example", 0.9, 2),
                tf.FetchTiming("https://fast.example", 0.1, 1),
            ],
        )

        lines = tf.format_timing_summary(summary, top_n=1, show_all=True)

        self.assertEqual(len(lines), 5)
        self.assertIn("Slow", lines[1])
        self.assertIn("Fast", lines[2])
        self.assertIn("https://slow.example", lines[3])
        self.assertIn("https://fast.example", lines[4])

    def test_format_timing_summary_tags_prewarm_urls_in_fetch_and_retry(self) -> None:
        prewarm_url = tf.PREWARM_SHARED_URLS[0]
        series_url = f"{tf.UBUNTU_RELEASES_BASE}/noble/"
        summary = tf.RunTimingSummary(
            total_seconds=2.0,
            checks=[],
            fetch_calls=0,
            cache_hits=0,
            disk_cache_hits=0,
            inflight_waits=0,
            live_fetches=0,
            live_fetch_seconds=0.0,
            fetches=[
                tf.FetchTiming(prewarm_url, 0.9, 1),
                tf.FetchTiming(series_url, 0.5, 1),
                tf.FetchTiming("https://example.invalid/not-prewarmed", 0.1, 1),
            ],
            retried_fetches=[tf.FetchTiming(prewarm_url, 1.2, 1)],
        )

        lines = tf.format_timing_summary(summary, show_all=True)

        fetch_lines = {line for line in lines if line.startswith("FETCH")}
        retry_lines = {line for line in lines if line.startswith("RETRY")}
        self.assertTrue(any(prewarm_url in line and "[prewarm]" in line for line in fetch_lines))
        self.assertTrue(any(series_url in line and "[prewarm]" in line for line in fetch_lines))
        self.assertTrue(
            any("not-prewarmed" in line and "[prewarm]" not in line for line in fetch_lines)
        )
        self.assertTrue(any(prewarm_url in line and "[prewarm]" in line for line in retry_lines))

    def test_format_timing_summary_shows_prewarm_wave_phases(self) -> None:
        summary = tf.RunTimingSummary(
            total_seconds=5.0,
            checks=[],
            fetch_calls=0,
            cache_hits=0,
            disk_cache_hits=0,
            inflight_waits=0,
            live_fetches=0,
            live_fetch_seconds=0.0,
            fetches=[],
            phases=[("prewarm_shared", 4.5), ("prewarm_shared:wave1", 4.0), ("prewarm_shared:wave2", 0.5)],
        )

        lines = tf.format_timing_summary(summary, show_phases=True)

        self.assertIn("PHASE  |  4.500s | prewarm_shared", lines)
        self.assertIn("PHASE  |  4.000s | prewarm_shared:wave1", lines)
        self.assertIn("PHASE  |  0.500s | prewarm_shared:wave2", lines)

    def test_finalize_standard_result_does_not_double_annotate(self) -> None:
        with mock.patch.object(tf, "release_age_detail", return_value="AGE_MARK"), \
             mock.patch.object(tf, "unchanged_info_detail", return_value="UNCHANGED_MARK"), \
             mock.patch.object(tf, "expiring_soon_detail", return_value=None), \
             mock.patch.object(tf, "upstream_activity_detail", return_value=None), \
             mock.patch.object(tf, "stale_detail_if_unmaintained", return_value=None), \
             mock.patch.object(tf, "distro_eol_detail_if_unsupported", return_value=None):
            result = tf.finalize_standard_result(
                self.spec,
                "Official",
                [],
                "1.0",
                "1.0",
            )

        self.assertEqual(result.detail.count("AGE_MARK"), 1)
        self.assertEqual(result.detail.count("UNCHANGED_MARK"), 1)

    def test_build_unknown_result_does_not_double_annotate(self) -> None:
        with mock.patch.object(tf, "release_age_detail", return_value="AGE_MARK"), \
             mock.patch.object(tf, "unchanged_info_detail", return_value="UNCHANGED_MARK"), \
             mock.patch.object(tf, "expiring_soon_detail", return_value=None), \
             mock.patch.object(tf, "stale_detail_if_unmaintained", return_value=None), \
             mock.patch.object(tf, "distro_eol_detail_if_unsupported", return_value=None):
            result = tf.build_unknown_result(
                self.spec,
                "Official",
                "1.0",
                "upstream unavailable",
            )

        self.assertEqual(result.detail.count("AGE_MARK"), 1)
        self.assertEqual(result.detail.count("UNCHANGED_MARK"), 0)


class RescuezillaHelperTests(unittest.TestCase):
    def setUp(self) -> None:
        self.spec = tf.CheckSpec(
            "Rescuezilla 64-bit",
            lambda _: None,
            lambda: None,
            tf.rescuezilla_key,
        )

    def test_run_rescuezilla_check_marks_policy_mismatch_as_update(self) -> None:
        with mock.patch.object(tf, "ubuntu_latest_supported_lts_codename", return_value="noble"), \
             mock.patch.object(tf, "annotate_result", side_effect=lambda result: result), \
             mock.patch.object(tf, "upstream_activity_detail", return_value=None):
            result = tf.run_rescuezilla_check(
                self.spec,
                "Official",
                [],
                "2.6.1-64bit.jammy",
            )

        self.assertEqual(result.status, "UPDATE")
        self.assertEqual(result.source, "Official")
        self.assertIn("target codename: noble", result.detail)

    def test_run_rescuezilla_check_uses_upstream_source_for_matching_codename(self) -> None:
        with mock.patch.object(tf, "ubuntu_latest_supported_lts_codename", return_value="noble"), \
             mock.patch.object(tf, "rescuezilla_upstream_for_codename", return_value="2.6.2-64bit.noble"), \
             mock.patch.object(tf, "rescuezilla_upstream_source_for_codename", return_value="FOSS Torrents"), \
             mock.patch.object(tf, "source_urls_for_spec", return_value=["https://rescuezilla.example", "https://ubuntu.example"]), \
             mock.patch.object(tf, "annotate_result", side_effect=lambda result: result), \
             mock.patch.object(tf, "upstream_activity_detail", return_value=None):
            result = tf.run_rescuezilla_check(
                self.spec,
                "Official",
                [],
                "2.6.1-64bit.noble",
            )

        self.assertEqual(result.status, "UPDATE")
        self.assertEqual(result.source, "FOSS Torrents")
        self.assertEqual(result.upstream, "2.6.2-64bit.noble")

    def test_run_rescuezilla_check_does_not_double_annotate(self) -> None:
        with mock.patch.object(tf, "ubuntu_latest_supported_lts_codename", return_value="noble"), \
             mock.patch.object(tf, "rescuezilla_upstream_for_codename", return_value="2.6.2-64bit.noble"), \
             mock.patch.object(tf, "rescuezilla_upstream_source_for_codename", return_value="Official"), \
             mock.patch.object(tf, "source_urls_for_spec", return_value=["https://rescuezilla.example"]), \
             mock.patch.object(tf, "release_age_detail", return_value="AGE_MARK"), \
             mock.patch.object(tf, "unchanged_info_detail", return_value="UNCHANGED_MARK"), \
             mock.patch.object(tf, "expiring_soon_detail", return_value=None), \
             mock.patch.object(tf, "upstream_activity_detail", return_value=None):
            result = tf.run_rescuezilla_check(
                self.spec,
                "Official",
                [],
                "2.6.2-64bit.noble",
            )

        self.assertEqual(result.detail.count("AGE_MARK"), 1)
        self.assertEqual(result.detail.count("UNCHANGED_MARK"), 1)


class CacheTests(unittest.TestCase):
    def tearDown(self) -> None:
        reset_test_state()

    def test_cache_load_accepts_legacy_unversioned_payload(self) -> None:
        legacy_payload = {"alpha": "1", "beta": "2"}
        fake_file = mock.Mock()
        fake_file.exists.return_value = True
        fake_file.read_text.return_value = tf.json.dumps(legacy_payload)

        with mock.patch.object(tf, "RESCUEZILLA_CACHE_FILE", fake_file):
            loaded = tf.cache_load()

        self.assertEqual(loaded, legacy_payload)

    def test_cache_load_reads_versioned_payload(self) -> None:
        versioned_payload = {
            "version": tf.CACHE_SCHEMA_VERSION,
            "data": {"alpha": "1"},
        }
        fake_file = mock.Mock()
        fake_file.exists.return_value = True
        fake_file.read_text.return_value = tf.json.dumps(versioned_payload)

        with mock.patch.object(tf, "RESCUEZILLA_CACHE_FILE", fake_file):
            loaded = tf.cache_load()

        self.assertEqual(loaded, {"alpha": "1"})

    def test_cache_set_marks_dirty_only_on_change(self) -> None:
        tf._CACHE_DATA = {"alpha": "1"}
        tf._CACHE_DIRTY = False

        tf.cache_set("alpha", "1")
        self.assertFalse(tf._CACHE_DIRTY)

        tf.cache_set("alpha", "2")
        self.assertTrue(tf._CACHE_DIRTY)
        self.assertEqual(tf._CACHE_DATA, {"alpha": "2"})

    def test_cache_flush_saves_and_clears_dirty_flag(self) -> None:
        tf._CACHE_DATA = {"alpha": "2"}
        tf._CACHE_DIRTY = True

        with mock.patch.object(tf, "cache_save") as save_mock:
            tf.cache_flush()

        save_mock.assert_called_once_with({"alpha": "2"})
        self.assertFalse(tf._CACHE_DIRTY)

    def test_cache_save_writes_versioned_payload_via_temp_file(self) -> None:
        temp_file = mock.Mock()
        cache_file = mock.Mock()
        cache_file.name = ".torrent_freshness_cache.json"
        cache_file.with_name.return_value = temp_file

        with mock.patch.object(tf, "RESCUEZILLA_CACHE_FILE", cache_file):
            tf.cache_save({"alpha": "1"})

        temp_file.write_text.assert_called_once()
        written_payload = tf.json.loads(temp_file.write_text.call_args.args[0])
        self.assertEqual(
            written_payload,
            {"version": tf.CACHE_SCHEMA_VERSION, "data": {"alpha": "1"}},
        )
        temp_file.replace.assert_called_once_with(cache_file)

    def test_cache_refresh_preserves_lifecycle_and_stale_fallback_texts(self) -> None:
        lifecycle_text_key, lifecycle_ts_key = tf.http_text_cache_keys(tf.LIFECYCLE_DEBIAN_URL)
        fedora_text_key, fedora_ts_key = tf.http_text_cache_keys(tf.FEDORA_TORRENTS_URL)
        other_text_key, other_ts_key = tf.http_text_cache_keys("https://example.invalid/other")
        payload = {
            "version": tf.CACHE_SCHEMA_VERSION,
            "data": {
                lifecycle_text_key: '[{"cycle":"12","releaseDate":"2023-06-10"}]',
                lifecycle_ts_key: "123",
                fedora_text_key: '"Fedora-KDE-Desktop-Live-x86_64-44.torrent"',
                fedora_ts_key: "234",
                other_text_key: "other",
                other_ts_key: "456",
                "activity.demo.value": "1",
            },
        }

        with tempfile.TemporaryDirectory() as d:
            cache_path = tf.Path(d) / "cache.json"
            cache_path.write_text(tf.json.dumps(payload), encoding="utf-8")
            with mock.patch.object(tf, "RESCUEZILLA_CACHE_FILE", cache_path):
                tf.cache_refresh_preserving_lifecycle()
                written = tf.json.loads(cache_path.read_text(encoding="utf-8"))

        self.assertEqual(
            written["data"],
            {
                lifecycle_text_key: '[{"cycle":"12","releaseDate":"2023-06-10"}]',
                lifecycle_ts_key: "123",
                fedora_text_key: '"Fedora-KDE-Desktop-Live-x86_64-44.torrent"',
            },
        )
        self.assertEqual(tf._CACHE_DATA, written["data"])
        self.assertFalse(tf._CACHE_DIRTY)

    def test_fetch_text_deduplicates_inflight_requests(self) -> None:
        response = mock.Mock()
        response.status_code = 200
        response.text = "ok"
        response.raise_for_status.return_value = None

        session = mock.Mock()
        call_count = 0
        call_lock = threading.Lock()
        started = threading.Event()

        def fake_get(url: str, timeout: int, headers=None):
            nonlocal call_count
            with call_lock:
                call_count += 1
                started.set()
            time.sleep(0.05)
            return response

        session.get.side_effect = fake_get
        results: list[str] = []

        def worker() -> None:
            results.append(tf.fetch_text("https://example.invalid/releases"))

        with mock.patch.object(tf, "http_session", return_value=session):
            t1 = threading.Thread(target=worker)
            t2 = threading.Thread(target=worker)
            t1.start()
            started.wait(timeout=1)
            t2.start()
            t1.join()
            t2.join()

        self.assertEqual(results, ["ok", "ok"])
        self.assertEqual(call_count, 1)

    def test_cache_get_reads_current_value(self) -> None:
        tf._CACHE_DATA = {"alpha": "1"}
        self.assertEqual(tf.cache_get("alpha"), "1")

    def test_rescuezilla_upstream_entries_returns_stale_cache_when_live_fails(self) -> None:
        stale_values = ["2.6.1-64bit.noble"]
        stale_sources = {"2.6.1-64bit.noble": "Official"}
        stale_ts = str(int(tf.time.time()) - tf.RESCUEZILLA_CACHE_MAX_AGE_SECONDS - 1)
        tf._CACHE_DATA = {
            "rescuezilla.values": tf.json.dumps(stale_values),
            "rescuezilla.value_sources": tf.json.dumps(stale_sources),
            "rescuezilla.values.ts": stale_ts,
        }

        with mock.patch.object(tf, "fetch_text", side_effect=tf.UpstreamUnavailable("all sources down")), \
             mock.patch.object(tf, "ubuntu_latest_supported_lts_codename", return_value="noble"), \
             mock.patch.object(tf, "rz_warn"):
            entries = tf.rescuezilla_upstream_entries()

        self.assertEqual(entries, {"2.6.1-64bit.noble": "Official"})

    def test_rescuezilla_upstream_entries_stale_fallback_reads_fresh_timestamp(self) -> None:
        # Verify that the stale fallback re-reads cached_ts_raw from the cache
        # rather than reusing the value captured at function entry.
        #
        # Setup: no timestamp initially, so the fresh-cache check is skipped.
        # During live resolution a concurrent caller installs the timestamp.
        # After the fix the re-read picks it up and the stale-age warning fires.
        # Before the fix cached_ts_raw was still None, the if-branch was skipped,
        # and the warning was silently suppressed.
        stale_values = ["2.6.1-64bit.noble"]
        stale_sources = {"2.6.1-64bit.noble": "Official"}
        tf._CACHE_DATA = {
            "rescuezilla.values": tf.json.dumps(stale_values),
            "rescuezilla.value_sources": tf.json.dumps(stale_sources),
            # No "rescuezilla.values.ts" yet.
        }

        def install_timestamp_then_fail(url: str) -> str:
            tf._CACHE_DATA["rescuezilla.values.ts"] = str(int(tf.time.time()))
            raise tf.UpstreamUnavailable("down")

        with mock.patch.object(tf, "fetch_text", side_effect=install_timestamp_then_fail), \
             mock.patch.object(tf, "ubuntu_latest_supported_lts_codename", return_value="noble"), \
             mock.patch.object(tf, "rz_warn") as warn_mock:
            entries = tf.rescuezilla_upstream_entries()

        self.assertEqual(entries, {"2.6.1-64bit.noble": "Official"})
        # The re-read found the freshly-installed timestamp, so the warning fires.
        # Before the fix (no re-read) cached_ts_raw was None and warn was never called.
        warn_mock.assert_called_once()

    def test_prune_stale_activity_entries_removes_old_entries(self) -> None:
        now = int(tf.time.time())
        old_ts = str(now - (tf.ACTIVITY_CACHE_PRUNE_DAYS + 1) * 86400)
        fresh_ts = str(now - 3600)
        data: dict = {
            "activity.aaa.value": "1.0",
            "activity.aaa.changed_ts": old_ts,
            "activity.aaa.seen_ts": old_ts,       # stale — should be pruned
            "activity.bbb.value": "2.0",
            "activity.bbb.changed_ts": fresh_ts,
            "activity.bbb.seen_ts": fresh_ts,      # fresh — should survive
            "rescuezilla.values": "[]",            # unrelated key — should survive
        }
        removed = tf._prune_stale_activity_entries(data)
        self.assertEqual(removed, 1)
        self.assertNotIn("activity.aaa.value", data)
        self.assertNotIn("activity.aaa.changed_ts", data)
        self.assertNotIn("activity.aaa.seen_ts", data)
        self.assertIn("activity.bbb.value", data)
        self.assertIn("rescuezilla.values", data)

    def test_prune_stale_activity_entries_marks_cache_dirty_on_flush(self) -> None:
        now = int(tf.time.time())
        old_ts = str(now - (tf.ACTIVITY_CACHE_PRUNE_DAYS + 1) * 86400)
        tf._CACHE_DATA = {
            "activity.zzz.value": "old",
            "activity.zzz.changed_ts": old_ts,
            "activity.zzz.seen_ts": old_ts,
        }
        tf._CACHE_DIRTY = False
        saved: list[dict] = []
        with mock.patch.object(tf, "cache_save", side_effect=lambda d: saved.append(dict(d))):
            tf.cache_flush()
        self.assertEqual(len(saved), 1, "cache_save should have been called once")
        self.assertNotIn("activity.zzz.seen_ts", saved[0])


class ParserFixtureTests(unittest.TestCase):
    def tearDown(self) -> None:
        reset_test_state()

    def test_latest_upstream_match_accepts_current_antix_link_text(self) -> None:
        html = """
        <a href="https://l2.mxrepo.com/torrents/antiX-23.2_x64-full.iso.torrent">
          antiX-23.2_x64-full
        </a>
        """

        with mock.patch.object(tf, "fetch_text", return_value=html):
            value = tf.latest_upstream_match(
                tf.ANTIX_TORRENT_FILES_URL,
                r"antiX-(\d+\.\d+)_x64-full(?:\.iso)?(?:\.torrent)?\b",
            )

        self.assertEqual(value, "23.2")

    def test_latest_upstream_match_accepts_antix_major_only_link_text(self) -> None:
        html = """
        <a href="https://l2.mxrepo.com/torrents/antiX-26_x64-full.iso.torrent">
          antiX-26_x64-full
        </a>
        """

        with mock.patch.object(tf, "fetch_text", return_value=html):
            value = tf.latest_upstream_match(
                tf.ANTIX_TORRENT_FILES_URL,
                r"antiX-(\d+(?:\.\d+)?)_x64-full(?:\.iso)?(?:\.torrent)?\b",
            )

        self.assertEqual(value, "26")

    def test_latest_local_match_accepts_antix_major_only_filename(self) -> None:
        value = tf.latest_local_match(
            ["antiX-26_x64-full.iso.torrent"],
            r"^antiX-(\d+(?:\.\d+)?)_x64-full\.iso\.torrent$",
        )

        self.assertEqual(value, "26")

    def test_mageia_upstream_stops_after_newest_batch_with_match(self) -> None:
        fetched: list[str] = []

        def fake_fetch(url: str, **kwargs: object) -> str:
            fetched.append(url)
            if url == tf.MAGEIA_ISO_PRINCETON_URL:
                return '<a href="10/">10</a><a href="9/">9</a><a href="8/">8</a>'
            if url == f"{tf.MAGEIA_ISO_PRINCETON_URL}10/torrents/":
                return "no torrent yet"
            if url == f"{tf.MAGEIA_ISO_PRINCETON_URL}9/torrents/":
                return '<a href="Mageia-9-x86_64.torrent">Mageia 9</a>'
            if url == f"{tf.MAGEIA_ISO_PRINCETON_URL}8/torrents/":
                raise AssertionError("old Mageia major should not be fetched when 9 matches")
            raise AssertionError(f"unexpected fetch: {url}")

        with mock.patch.object(tf, "fetch_text_cached", side_effect=fake_fetch):
            self.assertEqual(tf.mageia_upstream(), "9")

        self.assertNotIn(f"{tf.MAGEIA_ISO_PRINCETON_URL}8/torrents/", fetched)

    def test_mageia_upstream_prefers_newest_major_in_batch(self) -> None:
        fetched: list[str] = []

        def fake_fetch(url: str, **kwargs: object) -> str:
            fetched.append(url)
            if url == tf.MAGEIA_ISO_PRINCETON_URL:
                return '<a href="10/">10</a><a href="9/">9</a><a href="8/">8</a>'
            if url == f"{tf.MAGEIA_ISO_PRINCETON_URL}10/torrents/":
                return '<a href="Mageia-10-x86_64.torrent">Mageia 10</a>'
            if url == f"{tf.MAGEIA_ISO_PRINCETON_URL}9/torrents/":
                return '<a href="Mageia-9-x86_64.torrent">Mageia 9</a>'
            if url == f"{tf.MAGEIA_ISO_PRINCETON_URL}8/torrents/":
                raise AssertionError("old Mageia major should not be fetched when 10 matches")
            raise AssertionError(f"unexpected fetch: {url}")

        with mock.patch.object(tf, "fetch_text_cached", side_effect=fake_fetch):
            self.assertEqual(tf.mageia_upstream(), "10")

        self.assertNotIn(f"{tf.MAGEIA_ISO_PRINCETON_URL}8/torrents/", fetched)

    def test_solus_local_pattern_matches_iso_torrent_filename(self) -> None:
        checks = tf.make_checks([])
        budgie = next(c for c in checks if c.name == "Solus Budgie")

        self.assertEqual(
            budgie.local_get(["Solus-Budgie-Release-2026-04-18.iso.torrent"]),
            "2026-04-18",
        )

    def test_solus_local_pattern_rejects_plain_torrent_filename(self) -> None:
        checks = tf.make_checks([])
        budgie = next(c for c in checks if c.name == "Solus Budgie")

        self.assertIsNone(budgie.local_get(["Solus-Budgie-Release-2026-04-18.torrent"]))

    def test_solus_upstream_pattern_matches_iso_torrent_link(self) -> None:
        html = '<a href="https://downloads.getsol.us/torrents/Solus-Budgie-Release-2026-04-18.iso.torrent">Torrent</a>'

        with mock.patch.object(tf, "fetch_text_cached", return_value=html):
            checks = tf.make_checks([])
            budgie = next(c for c in checks if c.name == "Solus Budgie")
            self.assertEqual(budgie.upstream_get(), "2026-04-18")

    def test_antix_upstream_uses_mxrepo_first(self) -> None:
        mxrepo_html = '<a href="antiX-26_x64-full.iso.torrent">antiX-26_x64-full.iso.torrent</a>'
        tried: list[str] = []
        mxrepo_timeout: list[object] = []

        def side_effect(url: str, **kwargs: object) -> str:
            tried.append(url)
            if url == tf.MXREPO_TORRENTS_URL:
                mxrepo_timeout.append(kwargs.get("timeout"))
                return mxrepo_html
            raise AssertionError(f"Should not fall back when mxrepo succeeds, but tried {url}")

        with mock.patch.object(tf, "fetch_text_cached", side_effect=side_effect):
            self.assertEqual(tf.antix_upstream_full_x64(), "26")
        self.assertEqual(tried, [tf.MXREPO_TORRENTS_URL])
        # mxrepo l2 must get the short fail-fast budget so a stall can't hang the suite.
        self.assertEqual(mxrepo_timeout, [tf.MXREPO_PROBE_TIMEOUT])

    def test_antix_upstream_falls_back_to_antixlinux_when_mxrepo_fails(self) -> None:
        antix_html = '<a href="antiX-26_x64-full.iso.torrent">antiX-26_x64-full</a>'

        def side_effect(url: str, **kwargs: object) -> str:
            if url == tf.MXREPO_TORRENTS_URL:
                raise tf.UpstreamUnavailable("mxrepo l2 down")
            if "sourceforge" in url:
                raise AssertionError("SourceForge should not be tried when antixlinux succeeds")
            return antix_html

        with mock.patch.object(tf, "fetch_text_cached", side_effect=side_effect):
            self.assertEqual(tf.antix_upstream_full_x64(), "26")

    def test_antix_upstream_falls_back_to_sourceforge(self) -> None:
        sf_html = '<a href="/projects/antix-linux/files/Final/antiX-26/">antiX-26</a>'

        def side_effect(url: str, **kwargs: object) -> str:
            if "sourceforge" in url:
                return sf_html
            return "<html>no match here</html>"

        with mock.patch.object(tf, "fetch_text_cached", side_effect=side_effect):
            self.assertEqual(tf.antix_upstream_full_x64(), "26")

    def test_make_checks_list_mode_does_no_network(self) -> None:
        # --list-checks calls make_checks(resolve_ubuntu_series=False); the README
        # promises it runs without upstream fetches. Any network call (including the
        # Rocky EOL lookup, which must fall back to the static map) is a regression.
        def boom(*args: object, **kwargs: object) -> str:
            raise AssertionError("make_checks(resolve_ubuntu_series=False) hit the network")

        with mock.patch.object(tf, "fetch_text", side_effect=boom), \
             mock.patch.object(tf, "fetch_text_cached", side_effect=boom):
            checks = tf.make_checks([], resolve_ubuntu_series=False)
        # Rocky checks are still enumerated (from the static EOL map), just offline.
        self.assertTrue(any(c.name.startswith("Rocky Linux") for c in checks))

    def test_rocky_majors_offline_uses_static_eol(self) -> None:
        def boom(*args: object, **kwargs: object) -> str:
            raise AssertionError("rocky_major_versions_to_check fetched while offline")

        with mock.patch.object(tf, "fetch_text_cached", side_effect=boom):
            majors = tf.rocky_major_versions_to_check([], allow_network=False)
        self.assertTrue(majors)  # non-empty from the static fallback map

    def test_disk_cache_hit_seeds_in_memory_cache(self) -> None:
        # A fresh disk-cache hit must also seed HTTP_TEXT_CACHE, so a subsequent
        # plain fetch_text(url) for the same URL is served from memory rather than
        # going to the network (prewarm warms the disk layer; plain consumers like
        # Ubuntu meta-release read the in-memory layer).
        url = "https://example.test/listing/"

        def fake_cache_get(key: str):
            if key.endswith(".text"):
                return "DISK CONTENT"
            if key.endswith(".ts"):
                return str(int(time.time()))
            return None

        with tf.HTTP_TEXT_CACHE_LOCK:
            tf.HTTP_TEXT_CACHE.clear()
        with mock.patch.object(tf, "cache_get", side_effect=fake_cache_get), \
             mock.patch.object(tf, "http_session",
                               side_effect=AssertionError("no network expected on a warm disk hit")):
            first = tf.fetch_text_cached(url)
            second = tf.fetch_text(url)  # served from the seeded in-memory cache
        self.assertEqual(first, "DISK CONTENT")
        self.assertEqual(second, "DISK CONTENT")

    def test_make_checks_only_antix_does_no_unrelated_network(self) -> None:
        # --only antix must build without resolving Ubuntu series, Rocky EOL, or
        # Rescuezilla policy — the eager dynamic-family network calls.
        def boom(*args: object, **kwargs: object) -> str:
            raise AssertionError("--only antix resolved an unrelated upstream during construction")

        with mock.patch.object(tf, "fetch_text", side_effect=boom), \
             mock.patch.object(tf, "fetch_text_cached", side_effect=boom):
            checks = tf.make_checks([], only_filters={"antix"})
        self.assertIn("antiX Full x64", [c.name for c in checks])

    def test_only_arch_selects_exactly_arch_linux_iso(self) -> None:
        # Regression: "arch" must match only the Arch check as a whole word, not the
        # substring inside "aarch64" (Fedora) or "modarchive". (--only arch is also
        # construction-aware, so this builds with no network.)
        def boom(*args: object, **kwargs: object) -> str:
            raise AssertionError("--only arch hit the network")

        with mock.patch.object(tf, "fetch_text", side_effect=boom), \
             mock.patch.object(tf, "fetch_text_cached", side_effect=boom):
            checks = tf.make_checks([], only_filters={"arch"})
            selected = [c.name for c in checks if tf.check_selected(c.name, {"arch"})]
        self.assertEqual(selected, ["Arch Linux ISO"])
        self.assertFalse(tf.check_selected("Fedora Server aarch64", {"arch"}))
        self.assertFalse(tf.check_selected("modarchive additions", {"arch"}))

    def test_make_checks_selected_family_still_generated(self) -> None:
        # Guardrail: when the filter selects a dynamic family, its checks are still
        # generated (here Rocky, via the network resolver — mocked so no real fetch).
        future = tf.datetime(2099, 1, 1, tzinfo=tf.timezone.utc)

        def boom(*args: object, **kwargs: object) -> str:
            raise AssertionError("--only rocky made an unrelated network call")

        with mock.patch.object(tf, "rocky_eol_by_major", return_value={9: future, 10: future}), \
             mock.patch.object(tf, "fetch_text", side_effect=boom), \
             mock.patch.object(tf, "fetch_text_cached", side_effect=boom):
            checks = tf.make_checks([], only_filters={"rocky"})
        self.assertTrue([c.name for c in checks if c.name.startswith("Rocky Linux")])

    def test_eol_interim_torrents_become_removal_candidates(self) -> None:
        # An EOL'd Ubuntu interim (25.10) and the Rescuezilla build based on it must
        # flip to REMOVE candidates once past EOL, and must NOT be flagged while still
        # supported. Date + codename mapping are mocked so the logic is deterministic
        # and offline; the lifecycle is the point: WARN (in-window) -> REMOVE (past EOL).
        filenames = [
            "ubuntu-25.10-desktop-amd64.iso.torrent",
            "ubuntu-25.10-live-server-amd64.iso.torrent",
            "rescuezilla-2.6.2-64bit.questing.iso.torrent",
        ]
        eol = tf.datetime(2026, 7, 9, tzinfo=tf.timezone.utc)
        before = tf.datetime(2026, 6, 1, tzinfo=tf.timezone.utc)
        after = tf.datetime(2026, 8, 1, tzinfo=tf.timezone.utc)

        def eol_for(series: str):
            return eol if series == "25.10" else None

        with mock.patch.object(tf, "ubuntu_standard_support_end_date", side_effect=eol_for), \
             mock.patch.object(tf, "ubuntu_series_for_codename", return_value="25.10"):
            self.assertEqual(tf.collect_removal_candidates(filenames, [], now=before), [])
            flagged = {c.filename for c in tf.collect_removal_candidates(filenames, [], now=after)}
        self.assertEqual(flagged, set(filenames))

    def test_latest_value_from_text_returns_highest_match(self) -> None:
        text = "MX-24.1_Xfce_x64.iso MX-25.1_Xfce_x64.iso"

        value = tf.latest_value_from_text(
            text,
            r"MX-(\d+\.\d+)_Xfce_x64\.iso",
            tf.numeric_key,
        )

        self.assertEqual(value, "25.1")

    def test_summarize_non_ok_results_counts_waiting_separately_from_update(self) -> None:
        non_ok = [
            tf.CheckResult("A", "Official", "1", "2", "UPDATE"),
            tf.CheckResult("B", "Official", "Build35.8", "Build37.2", "WAITING"),
            tf.CheckResult("C", "Official", "1", "1", "WARN"),
        ]

        summary_status, update_count, warn_count, waiting_count, unknown_count, error_count, _identical = (
            tf.summarize_non_ok_results(non_ok)
        )

        self.assertEqual(summary_status, "UPDATE")
        self.assertEqual((update_count, warn_count, waiting_count, unknown_count, error_count), (1, 1, 1, 0, 0))

    def test_summarize_non_ok_results_counts_identical(self) -> None:
        non_ok = [
            tf.CheckResult("A", "FOSS Torrents", "1", "2", "IDENTICAL"),
            tf.CheckResult("B", "Official", "Build35.8", "Build37.2", "WAITING"),
        ]
        summary = tf.summarize_non_ok_results(non_ok)
        self.assertEqual(summary[0], "IDENTICAL")
        self.assertEqual(summary[6], 1)
        self.assertEqual(summary[1], 0)
        with_update = tf.summarize_non_ok_results(non_ok + [tf.CheckResult("C", "Official", "1", "2", "UPDATE")])
        self.assertEqual(with_update[0], "UPDATE")

    def test_torrent_info_hash_ignores_outer_metadata(self) -> None:
        info = b"d6:lengthi5e4:name5:a.iso12:piece lengthi16384e6:pieces20:" + b"x" * 20 + b"e"
        a = b"d8:announce3:foo13:creation datei1e4:info" + info + b"e"
        b = b"d8:announce3:bar13:creation datei2e4:info" + info + b"e"
        self.assertEqual(tf.torrent_info_hash(a), tf.torrent_info_hash(b))
        self.assertEqual(tf.torrent_info_hash(a), hashlib.sha1(info).hexdigest())
        self.assertIsNone(tf.torrent_info_hash(b"<html>404</html>"))
        self.assertIsNone(tf.torrent_info_hash(b"d8:announce3:fooe"))  # no info dict
        self.assertIsNone(tf.torrent_info_hash(b"d4:info"))  # truncated

    def test_torrent_info_hash_uses_raw_info_bytes(self) -> None:
        # Same decoded values, different bytes (keys out of order): a re-encoding
        # hash would call these equal; the raw-bytes hash must not.
        sorted_info = b"d6:lengthi5e4:name5:a.isoe"
        unsorted_info = b"d4:name5:a.iso6:lengthi5ee"
        a = tf.torrent_info_hash(b"d4:info" + sorted_info + b"e")
        b = tf.torrent_info_hash(b"d4:info" + unsorted_info + b"e")
        self.assertIsNotNone(a)
        self.assertIsNotNone(b)
        self.assertNotEqual(a, b)
        self.assertEqual(b, hashlib.sha1(unsorted_info).hexdigest())

    def test_apply_identical_relabels_only_touches_foss_updates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            spec, result, names, new_bytes = self._relabel_setup(tmp)
            ok = tf.CheckResult("Other", "FOSS Torrents", "1", "1", "OK")
            official = tf.CheckResult("Off", "Official", "1", "2", "UPDATE")
            with mock.patch.object(tf, "fetch_torrent_bytes", return_value=new_bytes) as fetch:
                out = tf.apply_identical_relabels([spec, spec, spec], [ok, result, official], names, Path(tmp))
            self.assertEqual([r.status for r in out], ["OK", "IDENTICAL", "UPDATE"])
            self.assertEqual(fetch.call_count, 1)
            with mock.patch.object(tf, "fetch_torrent_bytes") as fetch:
                self.assertEqual(tf.apply_identical_relabels([spec], [ok], names, Path(tmp)), [ok])
            fetch.assert_not_called()

    def _relabel_setup(self, tmp: str, new_info_suffix: bytes = b""):
        info = b"d6:lengthi5e4:name5:a.iso12:piece lengthi16384e6:pieces20:" + b"x" * 20 + b"e"
        new_info = info[:-1] + new_info_suffix + b"e" if new_info_suffix else info
        local_name = "bazzite-45.20261216-deck-stable-live-amd64.iso.torrent"
        (Path(tmp) / local_name).write_bytes(b"d7:comment3:old4:info" + info + b"e")
        new_bytes = b"d7:comment3:new4:info" + new_info + b"e"
        spec = tf.regex_check(
            "Bazzite Deck",
            r"^bazzite-(\d+\.\d{8}(?:\.\d+)?)-deck-stable(?:-live)?-amd64\.iso\.torrent$",
            tf.FOSSTORRENTS_BAZZITE_URL,
            r"x",
        )
        other = "bazzite-45.20261216-deck-gnome-stable-live-amd64.iso.torrent"
        (Path(tmp) / other).write_bytes(b"d4:info" + info + b"e")
        result = tf.CheckResult("Bazzite Deck", "FOSS Torrents", "45.20261216", "45.20261217", "UPDATE",
                                detail="Update available: 45.20261216 -> 45.20261217")
        return spec, result, [local_name, other], new_bytes

    def test_identical_relabel_marks_same_info_hash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            spec, result, names, new_bytes = self._relabel_setup(tmp)
            urls: list[str] = []
            def fetch(url: str):
                urls.append(url)
                return new_bytes
            out = tf.identical_relabel_result(spec, result, names, Path(tmp), fetch=fetch)
        self.assertEqual(out.status, "IDENTICAL")
        self.assertIn("relabeled 45.20261216 as 45.20261217", out.detail)
        self.assertIn("nothing to change in qBittorrent", out.detail)
        self.assertEqual(urls, [tf.FOSSTORRENTS_DOWNLOAD_URL
                                + "bazzite-45.20261217-deck-stable-live-amd64.iso.torrent"])

    def test_identical_relabel_keeps_update_when_image_changed_or_unknown(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            spec, result, names, new_bytes = self._relabel_setup(tmp, new_info_suffix=b"7:private" + b"i1e")
            self.assertEqual(tf.identical_relabel_result(spec, result, names, Path(tmp),
                                                         fetch=lambda u: new_bytes), result)
            # fetch failure (404 / network) leaves the UPDATE alone
            self.assertEqual(tf.identical_relabel_result(spec, result, names, Path(tmp),
                                                         fetch=lambda u: None), result)
            # official sources and non-UPDATE rows are never fetched
            def boom(url: str):
                raise AssertionError("should not fetch")
            official = tf.CheckResult(result.name, "Official", result.local, result.upstream, "UPDATE")
            self.assertEqual(tf.identical_relabel_result(spec, official, names, Path(tmp), fetch=boom), official)
            ok = tf.CheckResult(result.name, "FOSS Torrents", "1", "1", "OK")
            self.assertEqual(tf.identical_relabel_result(spec, ok, names, Path(tmp), fetch=boom), ok)
            # no local file for this check -> unchanged
            self.assertEqual(tf.identical_relabel_result(spec, result, names[1:], Path(tmp), fetch=boom), result)

    def test_summarize_non_ok_results_waiting_only_reports_waiting(self) -> None:
        non_ok = [tf.CheckResult("B", "Official", "Build35.8", "Build37.2", "WAITING")]

        summary_status, update_count, warn_count, waiting_count, unknown_count, error_count, _identical = (
            tf.summarize_non_ok_results(non_ok)
        )

        self.assertEqual(summary_status, "WAITING")
        self.assertEqual((update_count, warn_count, waiting_count, unknown_count, error_count), (0, 0, 1, 0, 0))

    def test_summarize_non_ok_results_unknown_outranks_waiting(self) -> None:
        non_ok = [
            tf.CheckResult("B", "Official", "Build35.8", "Build37.2", "WAITING"),
            tf.CheckResult("C", "Official", "1", None, "UNKNOWN"),
        ]

        summary_status, update_count, warn_count, waiting_count, unknown_count, error_count, _identical = (
            tf.summarize_non_ok_results(non_ok)
        )

        self.assertEqual(summary_status, "UNKNOWN")
        self.assertEqual((update_count, warn_count, waiting_count, unknown_count, error_count), (0, 0, 1, 1, 0))

    def test_mx_upstream_variants_parses_listing_once_for_all_variants(self) -> None:
        html = """
        MX-25.1_fluxbox_x64.iso
        MX-25.1_KDE_x64.iso
        MX-25.1_Xfce_ahs_x64.iso
        MX-25.1_Xfce_x64.iso
        """

        with mock.patch.object(tf, "fetch_text_cached", return_value=html) as fetch_mock:
            self.assertEqual(tf.mx_upstream_variant("fluxbox"), "25.1")
            self.assertEqual(tf.mx_upstream_variant("kde"), "25.1")
            self.assertEqual(tf.mx_upstream_variant("xfce_ahs"), "25.1")
            self.assertEqual(tf.mx_upstream_variant("xfce"), "25.1")

        self.assertEqual(fetch_mock.call_count, 1)

    def test_mx_upstream_variants_uses_sourceforge_rss_first(self) -> None:
        rss = """<?xml version="1.0" encoding="utf-8"?>
        <rss version="2.0"><channel>
          <item><title><![CDATA[/Final/Fluxbox/MX-25.1_fluxbox_x64.iso]]></title></item>
          <item><title><![CDATA[/Final/KDE/MX-25.1_KDE_x64.iso]]></title></item>
          <item><title><![CDATA[/Final/Xfce/MX-25.1_Xfce_ahs_x64.iso]]></title></item>
          <item><title><![CDATA[/Final/Xfce/MX-25.1_Xfce_x64.iso]]></title></item>
        </channel></rss>"""
        tried: list[str] = []

        def side_effect(url: str, **_: object) -> str:
            tried.append(url)
            if url == tf.MX_SOURCEFORGE_RSS_URL:
                return rss
            raise AssertionError(f"Should not fall back when SF-RSS succeeds, but tried {url}")

        with mock.patch.object(tf, "fetch_text_cached", side_effect=side_effect):
            self.assertEqual(tf.mx_upstream_variant("fluxbox"), "25.1")
            self.assertEqual(tf.mx_upstream_variant("kde"), "25.1")
            self.assertEqual(tf.mx_upstream_variant("xfce_ahs"), "25.1")
            self.assertEqual(tf.mx_upstream_variant("xfce"), "25.1")
        self.assertEqual(tried, [tf.MX_SOURCEFORGE_RSS_URL])

    def test_mx_upstream_variants_falls_back_to_mxrepo_when_rss_blocked(self) -> None:
        listing = """
        <a href="MX-25.1_fluxbox_x64.iso.torrent">MX-25.1_fluxbox_x64.iso.torrent</a>
        <a href="MX-25.1_KDE_x64.iso.torrent">MX-25.1_KDE_x64.iso.torrent</a>
        <a href="MX-25.1_Xfce_ahs_x64.iso.torrent">MX-25.1_Xfce_ahs_x64.iso.torrent</a>
        <a href="MX-25.1_Xfce_x64.iso.torrent">MX-25.1_Xfce_x64.iso.torrent</a>
        """

        def side_effect(url: str, **_: object) -> str:
            if url in (tf.MX_SOURCEFORGE_RSS_URL, tf.MX_TORRENT_FILES_URL):
                raise tf.UpstreamUnavailable("blocked")
            if url == tf.MXREPO_TORRENTS_URL:
                return listing
            raise AssertionError(f"unexpected URL: {url}")

        with mock.patch.object(tf, "fetch_text_cached", side_effect=side_effect):
            self.assertEqual(tf.mx_upstream_variant("fluxbox"), "25.1")
            self.assertEqual(tf.mx_upstream_variant("kde"), "25.1")
            self.assertEqual(tf.mx_upstream_variant("xfce_ahs"), "25.1")
            self.assertEqual(tf.mx_upstream_variant("xfce"), "25.1")

    def test_manjaro_upstream_uses_payload_json_first(self) -> None:
        payload = (
            '{"image":"https://download.manjaro.org/xfce/26.0.4/manjaro-xfce-26.0.4-260327-linux618.iso",'
            '"image":"https://download.manjaro.org/kde/26.0.4/manjaro-kde-26.0.4-260327-linux618.iso"}'
        )
        tried: list[str] = []

        def side_effect(url: str, **_: object) -> str:
            tried.append(url)
            if url == tf.MANJARO_PRODUCTS_X86_PAYLOAD_URL:
                return payload
            raise AssertionError(f"Should not fall back when payload succeeds, but tried {url}")

        with mock.patch.object(tf, "fetch_text_cached", side_effect=side_effect):
            self.assertEqual(tf.manjaro_upstream_variant("xfce"), "26.0.4-260327-linux618")
            self.assertEqual(tf.manjaro_upstream_variant("kde"), "26.0.4-260327-linux618")
        self.assertEqual(tried, [tf.MANJARO_PRODUCTS_X86_PAYLOAD_URL, tf.MANJARO_PRODUCTS_X86_PAYLOAD_URL])

    def test_manjaro_upstream_falls_back_to_html_page(self) -> None:
        html = '<a href="https://download.manjaro.org/xfce/26.0.4/manjaro-xfce-26.0.4-260327-linux618.iso">xfce</a>'

        def side_effect(url: str, **_: object) -> str:
            if url == tf.MANJARO_PRODUCTS_X86_PAYLOAD_URL:
                raise tf.UpstreamUnavailable("payload removed")
            if url == tf.MANJARO_PRODUCTS_X86_URL:
                return html
            raise AssertionError(f"unexpected URL: {url}")

        with mock.patch.object(tf, "fetch_text_cached", side_effect=side_effect):
            self.assertEqual(tf.manjaro_upstream_variant("xfce"), "26.0.4-260327-linux618")

    def test_debian_current_version_parses_netinst_page(self) -> None:
        html = """
        <a href="debian-13.0.0-amd64-netinst.iso.torrent">debian-13.0.0-amd64-netinst.iso.torrent</a>
        <a href="debian-13.0.0-amd64-netinst.iso.torrent">debian-13.0.0-amd64-netinst.iso.torrent</a>
        """

        with mock.patch.object(tf, "fetch_text_cached", return_value=html):
            self.assertEqual(tf.debian_current_version(), "13.0.0")

    def test_debian_current_version_returns_highest_when_multiple_present(self) -> None:
        html = """
        <a href="debian-12.9.0-amd64-netinst.iso.torrent">old</a>
        <a href="debian-13.0.0-amd64-netinst.iso.torrent">current</a>
        """

        with mock.patch.object(tf, "fetch_text_cached", return_value=html):
            self.assertEqual(tf.debian_current_version(), "13.0.0")

    def test_debian_current_version_uses_short_timeout_on_primary(self) -> None:
        # cdimage.debian.org has shown recurring slow-but-successful spikes that
        # a plain error-only fallback never catches (a slow 200 never raises), so
        # the primary gets a short explicit timeout. No match in the primary's
        # response forces the loop to also reach the mirror, whose call should
        # keep the default (no explicit) timeout.
        no_match_html = "<a href=\"nothing-here\">nope</a>"
        mirror_html = '<a href="debian-13.0.0-amd64-netinst.iso.torrent">current</a>'
        seen_timeouts = {}

        def side_effect(url: str, **kwargs: object) -> str:
            seen_timeouts[url] = kwargs.get("timeout")
            return no_match_html if url == tf.DEBIAN_NETINST_TORRENTS_URL else mirror_html

        with mock.patch.object(tf, "fetch_text_cached", side_effect=side_effect):
            self.assertEqual(tf.debian_current_version(), "13.0.0")

        self.assertEqual(seen_timeouts[tf.DEBIAN_NETINST_TORRENTS_URL], tf.DEBIAN_PRIMARY_TIMEOUT_SECONDS)
        self.assertIsNone(seen_timeouts[tf.DEBIAN_NETINST_TORRENTS_MIRROR_URL])

    def test_debian_current_version_falls_back_to_mirror_on_primary_timeout(self) -> None:
        mirror_html = '<a href="debian-13.0.0-amd64-netinst.iso.torrent">current</a>'

        def side_effect(url: str, **_: object) -> str:
            if url == tf.DEBIAN_NETINST_TORRENTS_URL:
                raise RuntimeError("simulated timeout on primary")
            return mirror_html

        with mock.patch.object(tf, "fetch_text_cached", side_effect=side_effect):
            self.assertEqual(tf.debian_current_version(), "13.0.0")

    def test_fetch_text_cached_returns_stale_entry_on_error_when_flag_set(self) -> None:
        stale_html = "<a href='debian-13.0.0-amd64-netinst.iso.torrent'>old</a>"
        url_hash = __import__("hashlib").sha256(tf.DEBIAN_NETINST_TORRENTS_URL.encode()).hexdigest()[:24]
        tf.cache_set(f"http_dir_listing.{url_hash}.text", stale_html)
        tf.cache_set(f"http_dir_listing.{url_hash}.ts", "1")  # ancient timestamp

        with mock.patch.object(tf, "fetch_text", side_effect=RuntimeError("timeout")):
            result = tf.fetch_text_cached(tf.DEBIAN_NETINST_TORRENTS_URL, stale_on_error=True)

        self.assertEqual(result, stale_html)

    def test_fetch_text_cached_raises_when_stale_flag_not_set(self) -> None:
        url_hash = __import__("hashlib").sha256(tf.DEBIAN_NETINST_TORRENTS_URL.encode()).hexdigest()[:24]
        tf.cache_set(f"http_dir_listing.{url_hash}.text", "stale")
        tf.cache_set(f"http_dir_listing.{url_hash}.ts", "1")

        with mock.patch.object(tf, "fetch_text", side_effect=RuntimeError("timeout")):
            with self.assertRaises(RuntimeError):
                tf.fetch_text_cached(tf.DEBIAN_NETINST_TORRENTS_URL, stale_on_error=False)

    def test_normalized_page_text_strips_tags_and_decodes_entities(self) -> None:
        raw_html = """
        <html>
          <head>
            <style>.hidden { display: none; }</style>
            <script>window.bad = true;</script>
          </head>
          <body>
            <h1>Release&nbsp;Notes</h1>
            <p>Line one<br>Line two &amp; more</p>
          </body>
        </html>
        """

        text = tf.normalized_page_text(raw_html)
        normalized = text.replace("\xa0", " ")

        self.assertIn("Release Notes", normalized)
        self.assertIn("Line one", normalized)
        self.assertIn("Line two & more", normalized)
        self.assertNotIn("window.bad", text)
        self.assertNotIn("display: none", text)

    def test_parse_ubuntu_meta_release_splits_blocks(self) -> None:
        fixture = """
Dist: noble
Version: 24.04 LTS
Date: Thu, 25 Apr 2024 12:00:00 UTC
Supported: 1

Dist: oracular
Version: 24.10
Date: Thu, 10 Oct 2024 12:00:00 UTC
Supported: 1
"""

        releases = tf.parse_ubuntu_meta_release(fixture)

        self.assertEqual(len(releases), 2)
        self.assertEqual(releases[0]["Dist"], "noble")
        self.assertEqual(releases[1]["Version"], "24.10")

    def test_ubuntu_latest_supported_lts_codename_returns_none_for_empty_parse(self) -> None:
        with mock.patch.object(tf, "ubuntu_meta_release_texts", return_value=("ignored", "ignored")), \
             mock.patch.object(tf, "parse_ubuntu_meta_release", return_value=[]):
            self.assertIsNone(tf.ubuntu_latest_supported_lts_codename())

    def test_parse_ubuntu_version_prefix_extracts_version(self) -> None:
        self.assertEqual(tf.parse_ubuntu_version_prefix("Ubuntu 24.04.1 LTS"), "24.04.1")
        self.assertEqual(tf.parse_ubuntu_version_prefix("24.10 Beta"), "24.10")
        self.assertIsNone(tf.parse_ubuntu_version_prefix("No version here"))

    def test_release_family_extractors_parse_expected_tokens(self) -> None:
        self.assertEqual(tf.popos_release_from_build("24.04_amd64_intel_12"), "24.04")
        self.assertEqual(tf.popos_release_from_build("24.04_amd64_generic_23"), "24.04")
        self.assertEqual(tf.popos_series_from_value("24.04_amd64_generic_23"), "24.04")
        self.assertEqual(tf.rescuezilla_codename_from_value("2.6.1-64bit.noble"), "noble")
        self.assertIsNone(tf.rescuezilla_codename_from_value("2.6.1"))

    def test_ubuntu_codename_to_series_skips_partial_release_metadata(self) -> None:
        releases = [
            {"Dist": "noble", "Version": "24.04 LTS"},
            {"Dist": "oracular"},
            {"Version": "25.04"},
        ]

        with mock.patch.object(tf, "ubuntu_meta_release_texts", return_value=("ignored", "ignored")), \
             mock.patch.object(tf, "parse_ubuntu_meta_release", return_value=releases):
            mapping = tf.ubuntu_codename_to_series()

        self.assertEqual(mapping, {"noble": "24.04"})

    def test_popos_variant_values_from_text_extracts_both_variants(self) -> None:
        text = """
        href="pop-os_24.04_amd64_generic_23.iso"
        href="pop-os_24.04_amd64_nvidia_13.iso"
        """

        values = tf.popos_variant_values_from_text(text)

        self.assertEqual(values["intel"], "24.04_amd64_generic_23")
        self.assertEqual(values["nvidia"], "24.04_amd64_nvidia_13")

    def test_popos_variant_values_from_titles_extracts_both_variants(self) -> None:
        text = """
        Intel 24.04 revision 12
        Nvidia 24.04 revision 13
        """

        values = tf.popos_variant_values_from_titles(text)

        self.assertEqual(values["intel"], "24.04_amd64_generic_12")
        self.assertEqual(values["nvidia"], "24.04_amd64_nvidia_13")


class NetBSDMirrorFailoverTests(unittest.TestCase):
    def tearDown(self) -> None:
        reset_test_state()

    def test_freebsd_upstream_release_uses_official_production_release_gate(self) -> None:
        releases = (
            'Production Release: <a href=https://www.FreeBSD.org/releases/15.0R/announce/>15.0</a>'
            'Upcoming Release: <a href=https://www.FreeBSD.org/releases/15.1R/schedule/>15.1</a>'
        )
        iso_15_0 = '<a href="FreeBSD-15.0-RELEASE-amd64-dvd1.iso.torrent">torrent</a>'

        def fake_fetch(url: str, **_: object) -> str:
            if url == tf.FREEBSD_RELEASES_URL:
                return releases
            if url == f"{tf.FREEBSD_AMD64_ISO_ROOT_URL}15.0/":
                return iso_15_0
            raise AssertionError(f"unexpected URL: {url}")

        with mock.patch.object(tf, "fetch_text_cached", side_effect=fake_fetch):
            self.assertEqual(tf.freebsd_upstream_release(), "15.0")

    def test_freebsd_upstream_release_returns_new_release_after_announcement(self) -> None:
        releases = (
            'Production Release: <a href=https://www.FreeBSD.org/releases/15.1R/announce/>15.1</a>'
            'Production Release: <a href=https://www.FreeBSD.org/releases/15.0R/announce/>15.0</a>'
        )
        iso_15_1 = '<a href="FreeBSD-15.1-RELEASE-amd64-dvd1.iso.torrent">torrent</a>'

        def fake_fetch(url: str, **_: object) -> str:
            if url == tf.FREEBSD_RELEASES_URL:
                return releases
            if url == f"{tf.FREEBSD_AMD64_ISO_ROOT_URL}15.1/":
                return iso_15_1
            raise AssertionError(f"unexpected URL: {url}")

        with mock.patch.object(tf, "fetch_text_cached", side_effect=fake_fetch):
            self.assertEqual(tf.freebsd_upstream_release(), "15.1")

    def test_netbsd_upstream_release_falls_back_to_mirror_when_primary_fails(self) -> None:
        fallback_root = '<a href="./10.1/">10.1/</a>'
        fallback_version = 'NetBSD-10.1-amd64-install.img.gz'

        def fake_fetch(url: str, **kwargs: object) -> str:
            if "mirrors.mit.edu" in url:
                raise RuntimeError("primary MIT unreachable")
            if "cdn.netbsd.org" in url and url == tf.NETBSD_ISO_MIRRORS[1]:
                return fallback_root
            if "10.1" in url:
                return fallback_version
            return ""

        with mock.patch.object(tf, "fetch_text_cached", side_effect=fake_fetch):
            result = tf.netbsd_upstream_release()

        self.assertEqual(result, "10.1")

    def test_netbsd_upstream_release_returns_highest_version_from_root_listing(self) -> None:
        # Multiple version directories exist; the highest should be returned.
        root = '<a href="9.4/">9.4/</a> <a href="10.0/">10.0/</a> <a href="10.1/">10.1/</a>'

        with mock.patch.object(tf, "fetch_text_cached", return_value=root):
            result = tf.netbsd_upstream_release()

        self.assertEqual(result, "10.1")

    def test_netbsd_upstream_release_returns_none_when_all_mirrors_fail(self) -> None:
        with mock.patch.object(tf, "fetch_text_cached", side_effect=RuntimeError("all down")):
            result = tf.netbsd_upstream_release()

        self.assertIsNone(result)

    def test_qubes_upstream_release_returns_highest_stable(self) -> None:
        html = (
            '<a href="Qubes-R4.3.0-x86_64.torrent">Qubes-R4.3.0-x86_64.torrent</a>'
            '<a href="Qubes-R4.2.4-x86_64.torrent">Qubes-R4.2.4-x86_64.torrent</a>'
            '<a href="Qubes-R4.3.0-rc4-x86_64.torrent">Qubes-R4.3.0-rc4-x86_64.torrent</a>'
        )
        with mock.patch.object(tf, "fetch_text_cached", return_value=html):
            self.assertEqual(tf.qubes_upstream_release(), "R4.3.0")

    def test_qubes_upstream_ignores_rc_only(self) -> None:
        html = '<a href="Qubes-R4.3.0-rc4-x86_64.torrent">Qubes-R4.3.0-rc4-x86_64.torrent</a>'
        with mock.patch.object(tf, "fetch_text_cached", return_value=html):
            self.assertIsNone(tf.qubes_upstream_release())

    def test_qubes_upstream_falls_back_to_mirror(self) -> None:
        html = '<a href="Qubes-R4.3.0-x86_64.torrent">Qubes-R4.3.0-x86_64.torrent</a>'

        def side_effect(url: str, **_: object) -> str:
            if "qubes-os.org" in url:
                raise RuntimeError("primary down")
            return html

        with mock.patch.object(tf, "fetch_text_cached", side_effect=side_effect):
            self.assertEqual(tf.qubes_upstream_release(), "R4.3.0")


class ListChecksCommandTests(unittest.TestCase):
    def test_list_checks_command_prints_filtered_names(self) -> None:
        fake_checks = [
            tf.CheckSpec("Ubuntu 24.04 Desktop", lambda _: None, lambda: None, tf.numeric_key),
            tf.CheckSpec("Fedora KDE x86_64", lambda _: None, lambda: None, tf.int_key),
        ]

        with mock.patch.object(tf, "list_torrent_filenames", return_value=[]), \
             mock.patch.object(tf, "make_checks", return_value=fake_checks), \
             mock.patch("builtins.print") as print_mock:
            rc = tf.list_checks_command(tf.Path("/tmp/missing"), {"ubuntu"})

        self.assertEqual(rc, 0)
        printed = [call.args[0] for call in print_mock.call_args_list]
        self.assertEqual(printed, ["Ubuntu 24.04 Desktop"])


class MainCliTests(unittest.TestCase):
    def tearDown(self) -> None:
        reset_test_state()

    def test_main_json_outputs_serialized_results(self) -> None:
        fake_results = [
            tf.CheckResult(
                name="Demo Check",
                source="Official",
                local="1.0",
                upstream="1.1",
                status="UPDATE",
                expires="2029-04-25",
                detail="Update available: 1.0 -> 1.1",
            )
        ]

        with mock.patch("sys.argv", ["torrent_freshness.py", "--json", "--no-log", "--torrent-dir", "/tmp/demo"]), \
             mock.patch.object(tf, "_run_checks_internal", return_value=(fake_results, [], None)), \
             mock.patch.object(tf, "collect_removal_candidates", return_value=[]), \
             mock.patch.object(tf, "list_torrent_filenames", return_value=[]), \
             mock.patch("builtins.print") as print_mock:
            rc = tf.main()

        self.assertEqual(rc, 2)
        payload = tf.json.loads(print_mock.call_args.args[0])
        self.assertIn("results", payload)
        self.assertIn("removal_candidates", payload)
        self.assertEqual(payload["results"][0]["name"], "Demo Check")
        self.assertEqual(payload["results"][0]["status"], "UPDATE")
        self.assertEqual(payload["results"][0]["source"], tf.source_short("Official"))
        self.assertEqual(payload["results"][0]["expires"], "2029-04-25")
        self.assertEqual(payload["removal_candidates"], [])

    def test_main_waiting_status_is_informational_not_exit_2(self) -> None:
        # WAITING (known new upstream version, no torrent published yet) is
        # nothing to act on — unlike UPDATE it must not trip the "updates
        # available" exit code.
        fake_results = [
            tf.CheckResult(
                name="Demo Check", source="Official", local="1",
                upstream="2", status="WAITING", expires=None,
                detail="no .torrent published yet for 2",
            )
        ]

        with mock.patch("sys.argv", ["torrent_freshness.py", "--json", "--no-log", "--torrent-dir", "/tmp/demo"]), \
             mock.patch.object(tf, "_run_checks_internal", return_value=(fake_results, [], None)), \
             mock.patch.object(tf, "collect_removal_candidates", return_value=[]), \
             mock.patch.object(tf, "list_torrent_filenames", return_value=[]), \
             mock.patch("builtins.print") as print_mock:
            rc = tf.main()

        self.assertEqual(rc, 0)
        payload = tf.json.loads(print_mock.call_args.args[0])
        self.assertEqual(payload["results"][0]["status"], "WAITING")

    def test_main_list_checks_delegates_and_returns_code(self) -> None:
        with mock.patch("sys.argv", ["torrent_freshness.py", "--list-checks", "--only", "ubuntu"]), \
             mock.patch.object(tf, "list_checks_command", return_value=0) as list_mock:
            rc = tf.main()

        self.assertEqual(rc, 0)
        args = list_mock.call_args.args
        self.assertIsInstance(args[0], tf.Path)
        self.assertEqual(args[1], {"ubuntu"})

    def test_main_refresh_preserves_lifecycle_cache(self) -> None:
        with mock.patch("sys.argv", ["torrent_freshness.py", "--refresh", "--list-checks"]), \
             mock.patch.object(tf, "cache_refresh_preserving_lifecycle") as refresh_mock, \
             mock.patch.object(tf, "list_checks_command", return_value=0):
            rc = tf.main()

        self.assertEqual(rc, 0)
        refresh_mock.assert_called_once_with()

    def test_main_json_runs_real_check_pipeline(self) -> None:
        spec = tf.CheckSpec(
            "Demo Check",
            lambda filenames: "1.0" if filenames else None,
            lambda: "1.0",
            tf.numeric_key,
        )

        with mock.patch("sys.argv", ["torrent_freshness.py", "--json", "--no-log", "--no-progress", "--torrent-dir", "/tmp/demo"]), \
             mock.patch.object(tf, "list_torrent_filenames", return_value=["demo-1.0.iso.torrent"]), \
             mock.patch.object(tf, "make_checks", return_value=[spec]), \
             mock.patch.object(tf, "collect_removal_candidates", return_value=[]), \
             mock.patch.object(tf, "prewarm_shared_upstream"), \
             mock.patch("builtins.print") as print_mock:
            rc = tf.main()

        self.assertEqual(rc, 0)
        payload = tf.json.loads(print_mock.call_args.args[0])
        self.assertEqual(len(payload["results"]), 1)
        self.assertEqual(payload["results"][0]["name"], "Demo Check")
        self.assertEqual(payload["results"][0]["status"], "OK")
        self.assertEqual(payload["results"][0]["local"], "1.0")
        self.assertEqual(payload["results"][0]["upstream"], "1.0")
        self.assertEqual(payload["removal_candidates"], [])

    def test_main_json_includes_removal_candidates(self) -> None:
        fake_results = [
            tf.CheckResult(
                name="Demo Check", source="Official", local="1.0",
                upstream="1.0", status="OK", expires=None, detail="Up to date",
            )
        ]
        fake_removals = [
            tf.RemovalCandidate(filename="dead-distro.iso.torrent", reason="Superseded by Foo 2.0"),
        ]

        with mock.patch("sys.argv", ["torrent_freshness.py", "--json", "--no-log", "--torrent-dir", "/tmp/demo"]), \
             mock.patch.object(tf, "_run_checks_internal", return_value=(fake_results, [], None)), \
             mock.patch.object(tf, "collect_removal_candidates", return_value=fake_removals), \
             mock.patch.object(tf, "list_torrent_filenames", return_value=[]), \
             mock.patch("builtins.print") as print_mock:
            rc = tf.main()

        self.assertEqual(rc, 0)
        payload = tf.json.loads(print_mock.call_args.args[0])
        self.assertEqual(len(payload["removal_candidates"]), 1)
        self.assertEqual(payload["removal_candidates"][0]["filename"], "dead-distro.iso.torrent")
        self.assertEqual(payload["removal_candidates"][0]["reason"], "Superseded by Foo 2.0")


class RunTuneJobsTests(unittest.TestCase):
    def _args(self, no_log: bool = False) -> SimpleNamespace:
        return SimpleNamespace(
            tune_reps=1,
            torrent_dir=tf.Path("/tmp/demo"),
            timeout=10,
            only=None,
            strict_foss=False,
            activity_stale_days=None,
            no_log=no_log,
        )

    def test_child_runs_always_get_no_log_regardless_of_parent_flag(self) -> None:
        fake_proc = mock.Mock(stderr="TIMINGS | total=1.00s\n")
        for no_log in (False, True):
            with self.subTest(no_log=no_log), \
                 mock.patch.object(tf.subprocess, "run", return_value=fake_proc) as run_mock, \
                 mock.patch.object(tf.tempfile, "mkstemp", return_value=(0, "/tmp/fake_cache.json")), \
                 mock.patch.object(tf.os, "close"), \
                 mock.patch.object(tf.os, "unlink"), \
                 mock.patch("builtins.print"):
                tf.run_tune_jobs(self._args(no_log=no_log))

            self.assertTrue(run_mock.call_args_list)
            for call in run_mock.call_args_list:
                cmd = call.args[0]
                self.assertIn("--no-log", cmd)


class PrewarmSharedUpstreamTests(unittest.TestCase):
    def test_records_wave1_and_wave2_seconds_on_collector(self) -> None:
        collector = tf.TimingCollector()
        with mock.patch.object(tf, "fetch_text_cached", return_value=""), \
             mock.patch.object(tf, "ubuntu_supported_series", return_value=["24.04", "26.04"]), \
             tf.configured_timing(collector):
            tf.prewarm_shared_upstream()

        self.assertIsNotNone(collector.prewarm_wave1_seconds)
        self.assertIsNotNone(collector.prewarm_wave2_seconds)
        assert collector.prewarm_wave1_seconds is not None
        assert collector.prewarm_wave2_seconds is not None
        self.assertGreaterEqual(collector.prewarm_wave1_seconds, 0.0)
        self.assertGreaterEqual(collector.prewarm_wave2_seconds, 0.0)

    def test_wave2_unset_when_no_supported_series(self) -> None:
        collector = tf.TimingCollector()
        with mock.patch.object(tf, "fetch_text_cached", return_value=""), \
             mock.patch.object(tf, "ubuntu_supported_series", return_value=[]), \
             tf.configured_timing(collector):
            tf.prewarm_shared_upstream()

        self.assertIsNotNone(collector.prewarm_wave1_seconds)
        self.assertIsNone(collector.prewarm_wave2_seconds)

    def test_no_crash_without_collector(self) -> None:
        with mock.patch.object(tf, "fetch_text_cached", return_value=""), \
             mock.patch.object(tf, "ubuntu_supported_series", return_value=["24.04"]):
            tf.prewarm_shared_upstream()


class LinuxMintPrimaryTimeoutTests(unittest.TestCase):
    def setUp(self) -> None:
        tf.linuxmint_upstream_editions.cache_clear()

    def tearDown(self) -> None:
        tf.linuxmint_upstream_editions.cache_clear()

    def _fake_fetch(self, calls: list):
        def fake(url, retries=None, timeout=None, **_kw):
            calls.append((url, retries, timeout))
            if url.startswith(tf.LINUXMINT_STABLE_MIRRORS[0]):
                raise RuntimeError("stalled")
            if url == tf.LINUXMINT_STABLE_MIRRORS[1]:
                return '<a href="22.3/">22.3/</a>'
            return "linuxmint-22.3-cinnamon-64bit.iso linuxmint-22.3-mate-64bit.iso"
        return fake

    def test_primary_gets_short_timeout_and_falls_back_to_aarnet(self) -> None:
        calls: list = []
        with mock.patch.object(tf, "fetch_text_cached", side_effect=self._fake_fetch(calls)):
            editions = tf.linuxmint_upstream_editions()
        self.assertEqual(editions, {"cinnamon": "22.3", "mate": "22.3"})
        self.assertEqual(calls[0][2], tf.LINUXMINT_PRIMARY_TIMEOUT_SECONDS)
        self.assertIsNone(calls[1][2])

    def test_bare_major_series_is_newest(self) -> None:
        # Mint 27 (2026-12-18) shipped as "27/", alongside "22/" (22.0) and 22.3.
        def fake(url, retries=None, timeout=None, **_kw):
            if url == tf.LINUXMINT_STABLE_MIRRORS[0]:
                return '<a href="22.3/">22.3/</a><a href="22/">22/</a><a href="27/">27/</a>'
            self.assertEqual(url, f"{tf.LINUXMINT_STABLE_MIRRORS[0]}27/")
            return "linuxmint-27-cinnamon-64bit.iso linuxmint-27-mate-64bit.iso linuxmint-27-xfce-64bit.iso"
        with mock.patch.object(tf, "fetch_text_cached", side_effect=fake):
            editions = tf.linuxmint_upstream_editions()
        self.assertEqual(editions, {"cinnamon": "27", "mate": "27", "xfce": "27"})

    def test_local_bare_major_filename_matches(self) -> None:
        check = next(c for c in tf.make_checks([], resolve_ubuntu_series=False) if c.name == "Linux Mint Cinnamon")
        fns = ["linuxmint-22.3-cinnamon-64bit.iso.torrent", "linuxmint-27-cinnamon-64bit.iso.torrent"]
        self.assertEqual(check.local_get(fns), "27")

    def test_prewarm_warms_through_resolver_so_workers_hit_memo(self) -> None:
        calls: list = []
        with mock.patch.object(tf, "fetch_text_cached", side_effect=self._fake_fetch(calls)), \
             mock.patch.object(tf, "PREWARM_SHARED_URLS", (tf.LINUXMINT_STABLE_MIRRORS[0],)), \
             mock.patch.object(tf, "ubuntu_supported_series", return_value=[]):
            tf.prewarm_shared_upstream()
            n = len(calls)
            tf.linuxmint_upstream_editions()
        self.assertEqual(len(calls), n)
        self.assertEqual(calls[0][2], tf.LINUXMINT_PRIMARY_TIMEOUT_SECONDS)


class MageiaPrimaryTimeoutTests(unittest.TestCase):
    def setUp(self) -> None:
        tf.mageia_upstream.cache_clear()

    def tearDown(self) -> None:
        tf.mageia_upstream.cache_clear()

    def _fake(self, calls: list):
        def fake(url, retries=None, timeout=None, **_kw):
            calls.append((url, retries, timeout))
            if url.startswith(tf.MAGEIA_ISO_MIRRORS[0]):
                raise RuntimeError("stalled")
            if url == tf.MAGEIA_ISO_MIRRORS[1]:
                return '<a href="10/">10/</a>'
            return "Mageia-10-x86_64.torrent"
        return fake

    def test_primary_short_timeout_then_fallback(self) -> None:
        calls: list = []
        with mock.patch.object(tf, "fetch_text_cached", side_effect=self._fake(calls)):
            self.assertEqual(tf.mageia_upstream(), "10")
        self.assertEqual(calls[0][2], tf.MAGEIA_PRIMARY_TIMEOUT_SECONDS)
        self.assertEqual(calls[0][1], 0)

    def test_prewarm_memoizes_for_worker_and_does_not_retry(self) -> None:
        calls: list = []
        with mock.patch.object(tf, "fetch_text_cached", side_effect=self._fake(calls)), \
             mock.patch.object(tf, "PREWARM_SHARED_URLS", (tf.MAGEIA_ISO_MIRRORS[0], tf.FEDORA_TORRENTS_URL)), \
             mock.patch.object(tf, "ubuntu_supported_series", return_value=[]):
            tf.prewarm_shared_upstream()
            n = len(calls)
            tf.mageia_upstream()
        self.assertEqual(len(calls), n)
        generic = [c for c in calls if c[0] == tf.FEDORA_TORRENTS_URL]
        self.assertEqual(generic[0][1], 0)


class UbuntuMetaReleaseResilienceTests(unittest.TestCase):
    """A transient DNS failure must not abort the whole run."""

    def setUp(self) -> None:
        reset_test_state()
        tf._CACHE_DATA = {}  # never read or leak the shared on-disk test cache

    def tearDown(self) -> None:
        reset_test_state()

    def test_retries_transient_failure_then_succeeds(self) -> None:
        attempts = {"n": 0}

        def flaky(url, **_kw):
            attempts["n"] += 1
            if attempts["n"] <= 2:
                raise RuntimeError(f"Failed to fetch {url}: name resolution")
            return "feed text"

        with mock.patch.object(tf, "fetch_text", side_effect=flaky), \
             mock.patch.object(tf.time, "sleep") as slept:
            self.assertEqual(tf._fetch_ubuntu_meta_release("https://x/meta"), "feed text")
        self.assertEqual(attempts["n"], 3)
        self.assertEqual(slept.call_count, 2)

    def test_clears_remembered_prewarm_failure_before_retrying(self) -> None:
        url = "https://x/meta"
        tf.HTTP_TEXT_FAILED[(url, 5)] = (time.monotonic() + 100, RuntimeError, "poisoned")
        seen: list = []

        def fake(u, **_kw):
            seen.append(any(k[0] == u for k in tf.HTTP_TEXT_FAILED))
            return "ok"

        with mock.patch.object(tf, "fetch_text", side_effect=fake):
            self.assertEqual(tf._fetch_ubuntu_meta_release(url), "ok")
        self.assertEqual(seen, [False])

    def test_raises_after_all_attempts_fail(self) -> None:
        with mock.patch.object(tf, "fetch_text", side_effect=RuntimeError("down")) as ft, \
             mock.patch.object(tf.time, "sleep"):
            with self.assertRaises(RuntimeError):
                tf._fetch_ubuntu_meta_release("https://x/meta")
        self.assertEqual(ft.call_count, tf.UBUNTU_META_FETCH_ATTEMPTS)

    def test_expired_cache_is_used_when_refresh_fails(self) -> None:
        tf.cache_set("ubuntu.meta_release.text", "old A")
        tf.cache_set("ubuntu.meta_release.text.ts", "1")
        tf.cache_set("ubuntu.meta_release_lts.text", "old B")
        tf.cache_set("ubuntu.meta_release_lts.text.ts", "1")
        with mock.patch.object(tf, "fetch_text", side_effect=RuntimeError("down")), \
             mock.patch.object(tf.time, "sleep"):
            self.assertEqual(tf.ubuntu_meta_release_texts(), ("old A", "old B", ""))

    def test_no_cache_and_failed_refresh_still_raises(self) -> None:
        with mock.patch.object(tf, "fetch_text", side_effect=RuntimeError("down")), \
             mock.patch.object(tf.time, "sleep"):
            with self.assertRaises(RuntimeError):
                tf.ubuntu_meta_release_texts()

    def test_development_feed_failure_without_cache_is_skipped(self) -> None:
        def fake(url, **_kw):
            if url == tf.UBUNTU_META_RELEASE_DEVEL_URL:
                raise RuntimeError("down")
            return f"text for {url}"

        with mock.patch.object(tf, "fetch_text", side_effect=fake), \
             mock.patch.object(tf.time, "sleep"):
            texts = tf.ubuntu_meta_release_texts()
        self.assertEqual(texts, (f"text for {tf.UBUNTU_META_RELEASE_URL}",
                                 f"text for {tf.UBUNTU_META_RELEASE_LTS_URL}", ""))


UBUNTU_MAIN_FEED_WITHOUT_2610 = """Dist: questing
Version: 25.10
Date: Thu, 09 October 2025 00:25:10 UTC
Supported: 0

Dist: resolute
Version: 26.04.1 LTS
Date: Thu, 23 April 2026 00:26:04 UTC
Supported: 1
"""

UBUNTU_DEVEL_FEED = """Dist: stonking
Version: 26.10
Date: Thu, 15 October 2026 00:26:10 UTC
Supported: 1

Dist: tenacious
Version: 27.04
Date: Thu, 22 April 2027 00:27:04 UTC
Supported: 0
"""


class UbuntuDevelopmentFeedTests(unittest.TestCase):
    """26.10 shipped 2026-10-15 but Canonical only ever listed it in
    meta-release-development; the checker missed it for 7 weeks."""

    def setUp(self) -> None:
        reset_test_state()

    def tearDown(self) -> None:
        reset_test_state()

    def test_supported_blocks_only_drops_unreleased_series(self) -> None:
        kept = tf.parse_ubuntu_meta_release(tf.ubuntu_supported_blocks_only(UBUNTU_DEVEL_FEED))
        self.assertEqual([b["Dist"] for b in kept], ["stonking"])
        self.assertEqual(kept[0]["Date"], "Thu, 15 October 2026 00:26:10 UTC")

    def test_texts_return_only_released_development_entries(self) -> None:
        feeds = {
            tf.UBUNTU_META_RELEASE_URL: UBUNTU_MAIN_FEED_WITHOUT_2610,
            tf.UBUNTU_META_RELEASE_LTS_URL: UBUNTU_MAIN_FEED_WITHOUT_2610,
            tf.UBUNTU_META_RELEASE_DEVEL_URL: UBUNTU_DEVEL_FEED,
        }
        with mock.patch.object(tf, "fetch_text", side_effect=lambda url, **_kw: feeds[url]):
            texts = tf.ubuntu_meta_release_texts()
        self.assertIn("stonking", texts[2])
        self.assertNotIn("tenacious", texts[2])
        # The cache keeps the raw feed; filtering happens on read.
        self.assertIn("tenacious", tf.cache_get("ubuntu.meta_release_devel.text"))

    def test_interim_listed_only_in_development_feed_is_supported(self) -> None:
        texts = (UBUNTU_MAIN_FEED_WITHOUT_2610, UBUNTU_MAIN_FEED_WITHOUT_2610,
                 tf.ubuntu_supported_blocks_only(UBUNTU_DEVEL_FEED))
        now = tf.datetime(2026, 12, 4, tzinfo=tf.timezone.utc)
        with mock.patch.object(tf, "ubuntu_meta_release_texts", return_value=texts):
            self.assertEqual(tf.ubuntu_codename_to_series()["stonking"], "26.10")
            self.assertTrue(tf.ubuntu_is_standard_supported("26.10", now))
            self.assertEqual(tf.ubuntu_standard_support_end_date("26.10"),
                             tf.datetime(2027, 7, 15, 0, 26, 10, tzinfo=tf.timezone.utc))
            self.assertNotIn("tenacious", tf.ubuntu_codename_to_series())



UBUNTU_SITE_INDEX = 'href="24.04/" href="25.10/" href="26.04/" href="26.04.1/" href="26.10/"'
UBUNTU_2610_FINAL_PAGE = (
    'href="ubuntu-26.10-beta-desktop-amd64.iso.torrent" '
    'href="ubuntu-26.10-desktop-amd64.iso.torrent" '
    'href="ubuntu-26.10-live-server-amd64.iso.torrent"'
)
UBUNTU_2610_BETA_PAGE = (
    'href="ubuntu-26.10-beta-desktop-amd64.iso.torrent" '
    'href="ubuntu-26.10-beta-live-server-amd64.iso.torrent"'
)


class UbuntuReleaseFeedsCheckTests(unittest.TestCase):
    """The 'Ubuntu Release Feeds' row WARNs when releases.ubuntu.com has final
    torrents for a series no meta-release feed lists (the 26.10 miss)."""

    NOW = tf.datetime(2026, 12, 4, tzinfo=tf.timezone.utc)

    def setUp(self) -> None:
        reset_test_state()

    def tearDown(self) -> None:
        reset_test_state()

    def _spec(self) -> "tf.CheckSpec":
        checks = tf.make_checks([], resolve_ubuntu_series=False, only_filters={"ubuntu"})
        return next(c for c in checks if c.name == tf.UBUNTU_FEED_CHECK_NAME)

    def _run(self, feed_dates: dict, page: str) -> "tf.CheckResult":
        pages_opened: list[str] = []

        def fake_page(series: str) -> str:
            pages_opened.append(series)
            return page

        with mock.patch.object(tf, "ubuntu_release_dates_from_meta", return_value=feed_dates), \
             mock.patch.object(tf, "ubuntu_releases_index_text", return_value=UBUNTU_SITE_INDEX), \
             mock.patch.object(tf, "ubuntu_release_page_text", side_effect=fake_page), \
             mock.patch.object(tf, "datetime", wraps=tf.datetime) as dt:
            dt.now.return_value = self.NOW
            result = tf.run_single_check(
                self._spec(), [], strict_foss=False, config=tf.RuntimeConfig(http_workers=1),
            )
        self.pages_opened = pages_opened
        return result

    def test_warns_when_site_has_final_torrents_feeds_do_not_list(self) -> None:
        result = self._run({"26.04": tf.datetime(2026, 4, 23, tzinfo=tf.timezone.utc)}, UBUNTU_2610_FINAL_PAGE)
        self.assertEqual(result.status, "WARN")
        self.assertEqual((result.local, result.upstream), ("26.04", "26.10"))
        self.assertIn("no meta-release feed lists it as released", result.detail)
        self.assertEqual(self.pages_opened, ["26.10"])

    def test_beta_only_folder_is_not_a_release(self) -> None:
        result = self._run({"26.04": tf.datetime(2026, 4, 23, tzinfo=tf.timezone.utc)}, UBUNTU_2610_BETA_PAGE)
        self.assertEqual(result.status, "OK")

    def test_ok_without_opening_any_folder_when_feeds_are_current(self) -> None:
        dates = {
            "26.04": tf.datetime(2026, 4, 23, tzinfo=tf.timezone.utc),
            "26.10": tf.datetime(2026, 10, 15, tzinfo=tf.timezone.utc),
        }
        result = self._run(dates, UBUNTU_2610_FINAL_PAGE)
        self.assertEqual(result.status, "OK")
        self.assertEqual(result.local, "26.10")
        self.assertEqual(self.pages_opened, [])

    def test_future_dated_feed_entry_does_not_count_as_released(self) -> None:
        dates = {
            "26.04": tf.datetime(2026, 4, 23, tzinfo=tf.timezone.utc),
            "27.04": tf.datetime(2027, 4, 22, tzinfo=tf.timezone.utc),
        }
        result = self._run(dates, UBUNTU_2610_FINAL_PAGE)
        self.assertEqual(result.status, "WARN")
        self.assertEqual(result.local, "26.04")

    def test_row_only_present_when_ubuntu_is_selected(self) -> None:
        names = [c.name for c in tf.make_checks([], resolve_ubuntu_series=False, only_filters={"arch"})]
        self.assertNotIn(tf.UBUNTU_FEED_CHECK_NAME, names)
        self.assertIn(tf.UBUNTU_FEED_CHECK_NAME,
                      [c.name for c in tf.make_checks([], resolve_ubuntu_series=False, only_filters={"ubuntu"})])


class UbuntuReleasesShortTimeoutTests(unittest.TestCase):
    def test_release_page_uses_short_primary_timeout_then_mirror(self) -> None:
        calls: list = []

        def fake(url, retries=None, timeout=None, **_kw):
            calls.append((url, retries, timeout))
            if url.startswith(tf.UBUNTU_RELEASES_BASE):
                raise RuntimeError("stalled")
            return "mirror listing"

        with mock.patch.object(tf, "fetch_text_cached", side_effect=fake):
            self.assertEqual(tf.ubuntu_release_page_text("26.04"), "mirror listing")
        self.assertEqual(calls[0][2], tf.UBUNTU_RELEASES_TIMEOUT)
        self.assertEqual(tf.UBUNTU_RELEASES_TIMEOUT, (1.5, 3))
        self.assertTrue(calls[1][0].startswith(tf.UBUNTU_RELEASES_MIRROR_BASE))
        self.assertEqual(calls[1][2], tf.UBUNTU_RELEASES_TIMEOUT)

    def test_both_sources_failing_never_reports_ok(self) -> None:
        # Official and mirror both unreachable, nothing cached: the check must
        # surface a non-OK status with no upstream value.
        reset_test_state()
        try:
            with mock.patch.object(tf, "ubuntu_series_from_local", return_value=["24.04"]):
                checks = tf.make_checks(["ubuntu-24.04.5-desktop-amd64.iso.torrent"])
            spec = next(c for c in checks if c.name == "Ubuntu 24.04 Desktop")
            with mock.patch.object(tf, "cache_get", return_value=None), \
                 mock.patch.object(tf, "cache_set"), \
                 mock.patch.object(tf, "fetch_text", side_effect=RuntimeError("timed out")):
                result = tf.run_single_check(
                    spec,
                    ["ubuntu-24.04.5-desktop-amd64.iso.torrent"],
                    strict_foss=False,
                    config=tf.RuntimeConfig(http_workers=1),
                )
            self.assertNotEqual(result.status, "OK")
            self.assertEqual(result.status, "ERROR")
            self.assertIsNone(result.upstream)
        finally:
            reset_test_state()

    def test_wave2_prewarm_goes_through_resolver_with_same_timeout(self) -> None:
        calls: list = []

        def fake(url, retries=None, timeout=None, **_kw):
            calls.append((url, timeout))
            return "listing"

        with mock.patch.object(tf, "fetch_text_cached", side_effect=fake), \
             mock.patch.object(tf, "PREWARM_SHARED_URLS", (tf.FEDORA_TORRENTS_URL,)), \
             mock.patch.object(tf, "ubuntu_supported_series", return_value=["24.04", "26.04"]):
            tf.prewarm_shared_upstream()
        official = {u: to for u, to in calls if u.startswith(tf.UBUNTU_RELEASES_BASE)}
        self.assertEqual(set(official), {f"{tf.UBUNTU_RELEASES_BASE}/24.04/", f"{tf.UBUNTU_RELEASES_BASE}/26.04/"})
        self.assertTrue(all(to == tf.UBUNTU_RELEASES_TIMEOUT for to in official.values()))


class StaleCacheWarningTests(unittest.TestCase):
    URL = "https://mirror.example.com/listing/"

    def setUp(self) -> None:
        reset_test_state()

    def tearDown(self) -> None:
        reset_test_state()

    def _stale_cache(self, age: int, text: str = "ubuntu-24.04.5-desktop-amd64.iso.torrent"):
        val_key, ts_key = tf.http_text_cache_keys(self.URL)
        store = {val_key: text, ts_key: str(int(time.time()) - age)}
        return mock.patch.object(tf, "cache_get", side_effect=store.get), mock.patch.object(tf, "cache_set")

    def test_stale_fallback_is_recorded_with_url_and_age(self) -> None:
        get, set_ = self._stale_cache(age=3 * 86400)
        with get, set_, mock.patch.object(tf, "fetch_text", side_effect=RuntimeError("down")), \
             tf.trace_stale_cache_uses() as uses:
            text = tf.fetch_text_cached(self.URL, retries=0, stale_on_error=True)
        self.assertIn("24.04.5", text)
        self.assertEqual(len(uses), 1)
        self.assertEqual(uses[0][0], self.URL)
        self.assertAlmostEqual(uses[0][1], 3 * 86400, delta=5)

    def test_live_success_and_unflagged_calls_record_nothing(self) -> None:
        get, set_ = self._stale_cache(age=3 * 86400)
        with get, set_, mock.patch.object(tf, "fetch_text", return_value="fresh listing"), \
             tf.trace_stale_cache_uses() as uses:
            self.assertEqual(tf.fetch_text_cached(self.URL, retries=0, stale_on_error=True), "fresh listing")
        self.assertEqual(uses, [])
        # Outside any trace (e.g. the prewarm) the fallback is silent and safe.
        get, set_ = self._stale_cache(age=3 * 86400)
        with get, set_, mock.patch.object(tf, "fetch_text", side_effect=RuntimeError("down")):
            self.assertIn("24.04.5", tf.fetch_text_cached(self.URL, retries=0, stale_on_error=True))

    def test_stale_failure_without_flag_still_raises_and_records_nothing(self) -> None:
        get, set_ = self._stale_cache(age=3 * 86400)
        with get, set_, mock.patch.object(tf, "fetch_text", side_effect=RuntimeError("down")), \
             tf.trace_stale_cache_uses() as uses:
            with self.assertRaises(RuntimeError):
                tf.fetch_text_cached(self.URL, retries=0)
        self.assertEqual(uses, [])

    def test_apply_warning_turns_ok_into_warn_and_keeps_other_statuses(self) -> None:
        uses = [(self.URL, 7200), (self.URL, 90000)]
        ok = tf.CheckResult("X", "src", "1", "1", "OK", None, "")
        warned = tf.apply_stale_cache_warning(ok, uses)
        self.assertEqual(warned.status, "WARN")
        self.assertIn("1d old", warned.detail)          # oldest age wins
        self.assertIn(self.URL, warned.detail)
        self.assertIn("not verified", warned.detail)
        update = tf.CheckResult("X", "src", "1", "2", "UPDATE", None, "1 -> 2")
        kept = tf.apply_stale_cache_warning(update, uses)
        self.assertEqual(kept.status, "UPDATE")
        self.assertTrue(kept.detail.startswith("1 -> 2; "))
        self.assertIs(tf.apply_stale_cache_warning(ok, []), ok)
        self.assertIn("age unknown", tf.apply_stale_cache_warning(ok, [(self.URL, None)]).detail)

    def _ubuntu_spec(self):
        with mock.patch.object(tf, "ubuntu_series_from_local", return_value=["24.04"]):
            checks = tf.make_checks(["ubuntu-24.04.5-desktop-amd64.iso.torrent"])
        return next(c for c in checks if c.name == "Ubuntu 24.04 Desktop")

    def _run(self, spec):
        return tf.run_single_check(
            spec, ["ubuntu-24.04.5-desktop-amd64.iso.torrent"], strict_foss=False,
            config=tf.RuntimeConfig(http_workers=1),
        )

    def test_ubuntu_check_ok_from_stale_mirror_cache_is_warn_not_ok(self) -> None:
        spec = self._ubuntu_spec()
        mirror = f"{tf.UBUNTU_RELEASES_MIRROR_BASE}/24.04/"
        val_key, ts_key = tf.http_text_cache_keys(mirror)
        store = {
            val_key: '<a href="ubuntu-24.04.5-desktop-amd64.iso.torrent">x</a>',
            ts_key: str(int(time.time()) - 2 * 86400),
        }
        with mock.patch.object(tf, "cache_get", side_effect=store.get), \
             mock.patch.object(tf, "cache_set"), \
             mock.patch.object(tf, "fetch_text", side_effect=RuntimeError("timed out")):
            result = self._run(spec)
        self.assertEqual(result.status, "WARN")
        self.assertEqual(result.upstream, "24.04.5")
        self.assertIn("stale cache (2d old", result.detail)
        self.assertIn(mirror, result.detail)

    def test_ubuntu_check_with_live_data_stays_ok(self) -> None:
        spec = self._ubuntu_spec()
        with mock.patch.object(tf, "cache_get", return_value=None), \
             mock.patch.object(tf, "cache_set"), \
             mock.patch.object(
                 tf, "fetch_text",
                 return_value='<a href="ubuntu-24.04.5-desktop-amd64.iso.torrent">x</a>',
             ):
            result = self._run(spec)
        self.assertEqual(result.status, "OK")
        self.assertNotIn("stale cache", result.detail)

    def test_warn_result_prevents_all_up_to_date_summary(self) -> None:
        warned = tf.apply_stale_cache_warning(
            tf.CheckResult("X", "src", "1", "1", "OK", None, ""), [(self.URL, 60)]
        )
        status, _updates, warns, *_ = tf.summarize_non_ok_results([r for r in [warned] if r.status != "OK"])
        self.assertEqual((status, warns), ("WARN", 1))


class SlackwareBoundedFetchTests(unittest.TestCase):
    def test_slackware_check_uses_short_timeout_no_retry_and_stale_fallback(self) -> None:
        spec = next(c for c in tf.make_checks() if c.name == "Slackware 64-bit")
        with mock.patch.object(tf, "fetch_text_cached", return_value="slackware64-15.0-install-dvd") as m:
            spec.upstream_get()
        _, kwargs = m.call_args
        self.assertEqual(kwargs["timeout"], tf.SLACKWARE_TIMEOUT_SECONDS)
        self.assertEqual(kwargs["retries"], 0)
        self.assertTrue(kwargs["stale_on_error"])


class LmdePrewarmTests(unittest.TestCase):
    def setUp(self) -> None:
        tf.lmde_upstream_latest.cache_clear()

    def tearDown(self) -> None:
        tf.lmde_upstream_latest.cache_clear()

    def test_prewarm_resolves_lmde_through_fallback_and_memoizes(self) -> None:
        calls: list = []

        def fake(url, retries=None, timeout=None, **_kw):
            calls.append((url, retries, timeout))
            if url == tf.LMDE_MIRRORS[0]:
                raise RuntimeError("stalled")
            return '<a href="lmde-7-cinnamon-64bit.iso">'

        with mock.patch.object(tf, "fetch_text_cached", side_effect=fake), \
             mock.patch.object(tf, "PREWARM_SHARED_URLS", (tf.LMDE_MIRRORS[0],)), \
             mock.patch.object(tf, "ubuntu_supported_series", return_value=[]):
            tf.prewarm_shared_upstream()
            n = len(calls)
            self.assertEqual(tf.lmde_upstream_latest(), "7")
        self.assertEqual(len(calls), n)
        self.assertEqual(calls[0][2], tf.LINUXMINT_PRIMARY_TIMEOUT_SECONDS)

    def test_lmde_mirror_is_in_prewarm_list(self) -> None:
        self.assertIn(tf.LMDE_MIRRORS[0], tf.PREWARM_SHARED_URLS)


class RunChecksTimingTests(unittest.TestCase):
    def test_run_checks_internal_returns_timing_summary(self) -> None:
        spec = tf.CheckSpec("Demo Check", lambda _: "1.0", lambda: "1.0", tf.numeric_key)

        with mock.patch.object(tf, "list_torrent_filenames", return_value=[]), \
             mock.patch.object(tf, "make_checks", return_value=[spec]), \
             mock.patch.object(tf, "annotate_result", side_effect=lambda result: result), \
             mock.patch.object(tf, "prewarm_shared_upstream"):
            results, _, summary = tf._run_checks_internal(
                tf.Path("/tmp"),
                show_progress=False,
                config=tf.RuntimeConfig(http_workers=1),
                collect_timings=True,
            )

        self.assertEqual(len(results), 1)
        self.assertIsNotNone(summary)
        assert summary is not None
        self.assertEqual(len(summary.checks), 1)
        self.assertEqual(summary.checks[0].name, "Demo Check")

    def test_run_checks_internal_surfaces_prewarm_wave_phases(self) -> None:
        spec = tf.CheckSpec("Demo Check", lambda _: "1.0", lambda: "1.0", tf.numeric_key)

        def fake_prewarm() -> None:
            collector = tf.timing_collector()
            assert collector is not None
            collector.record_prewarm_wave(1, 1.5)
            collector.record_prewarm_wave(2, 0.25)

        with mock.patch.object(tf, "list_torrent_filenames", return_value=[]), \
             mock.patch.object(tf, "make_checks", return_value=[spec]), \
             mock.patch.object(tf, "annotate_result", side_effect=lambda result: result), \
             mock.patch.object(tf, "prewarm_shared_upstream", side_effect=fake_prewarm):
            _, _, summary = tf._run_checks_internal(
                tf.Path("/tmp"),
                show_progress=False,
                config=tf.RuntimeConfig(http_workers=1),
                collect_timings=True,
            )

        assert summary is not None
        phase_names = [name for name, _ in summary.phases]
        self.assertIn("prewarm_shared:wave1", phase_names)
        self.assertIn("prewarm_shared:wave2", phase_names)


class UpstreamFailureTests(unittest.TestCase):
    def setUp(self) -> None:
        self.config = tf.RuntimeConfig(http_workers=1)

    def test_run_single_check_returns_unknown_on_upstream_unavailable(self) -> None:
        spec = tf.CheckSpec(
            "Demo Check",
            lambda _: "1.0",
            lambda: (_ for _ in ()).throw(tf.UpstreamUnavailable("upstream boom")),
            tf.numeric_key,
        )

        result = tf.run_single_check(spec, [], strict_foss=False, config=self.config)

        self.assertEqual(result.status, "UNKNOWN")
        self.assertEqual(result.local, "1.0")
        self.assertIsNone(result.upstream)
        self.assertEqual(result.source, "-")
        self.assertIn("upstream boom", result.detail)

    def test_run_single_check_preserves_local_on_generic_exception(self) -> None:
        spec = tf.CheckSpec(
            "Demo Check",
            lambda _: "1.0",
            lambda: (_ for _ in ()).throw(RuntimeError("malformed upstream payload")),
            tf.numeric_key,
        )

        with mock.patch.object(tf, "annotate_result", side_effect=lambda result: result):
            result = tf.run_single_check(spec, [], strict_foss=False, config=self.config)

        self.assertEqual(result.status, "ERROR")
        self.assertEqual(result.local, "1.0")
        self.assertIsNone(result.upstream)
        self.assertEqual(result.source, "-")
        self.assertIn("malformed upstream payload", result.detail)

    def test_popos_relaxed_fallback_returns_unknown_when_all_upstream_lookups_fail(self) -> None:
        spec = tf.CheckSpec(
            "Pop!_OS Generic",
            lambda _: "24.04_amd64_generic_23",
            lambda: None,
            tf.popos_key,
        )

        with mock.patch.object(tf, "popos_latest_release_major", side_effect=tf.UpstreamUnavailable("major unavailable")):
            result = tf.run_single_check(spec, [], strict_foss=False, config=self.config)

        self.assertEqual(result.status, "UNKNOWN")
        self.assertEqual(result.local, "24.04_amd64_generic_23")
        self.assertIsNone(result.upstream)
        self.assertIn("Could not determine upstream version", result.detail)

    def test_run_rescuezilla_check_returns_unknown_when_policy_lookup_fails(self) -> None:
        spec = tf.CheckSpec(
            "Rescuezilla 64-bit",
            lambda _: None,
            lambda: None,
            tf.rescuezilla_key,
        )

        with mock.patch.object(tf, "ubuntu_latest_supported_lts_codename", side_effect=tf.UpstreamUnavailable("meta unavailable")), \
             mock.patch.object(tf, "annotate_result", side_effect=lambda result: result), \
             mock.patch.object(tf, "upstream_activity_detail", return_value=None):
            result = tf.run_single_check(spec, [], strict_foss=False, config=self.config)

        self.assertEqual(result.status, "UNKNOWN")
        self.assertIsNone(result.upstream)
        self.assertEqual(result.source, "-")
        self.assertIn("meta unavailable", result.detail)

    def test_run_rescuezilla_check_unknown_includes_source_details(self) -> None:
        spec = tf.CheckSpec(
            "Rescuezilla 64-bit",
            lambda _: "2.6.1-64bit.noble",
            lambda: None,
            tf.rescuezilla_key,
        )

        with mock.patch.object(tf, "ubuntu_latest_supported_lts_codename", return_value="noble"), \
             mock.patch.object(tf, "rescuezilla_upstream_for_codename", return_value="2.6.1-64bit.noble"), \
             mock.patch.object(tf, "rescuezilla_upstream_source_for_codename", return_value="Official"), \
             mock.patch.object(tf, "source_urls_for_spec", return_value=["https://rescuezilla.example/releases"]), \
             mock.patch.object(tf, "upstream_activity_detail", return_value="activity stale"), \
             mock.patch.object(tf, "stale_detail_if_unmaintained", return_value="source may be stale"), \
             mock.patch.object(tf, "distro_eol_detail_if_unsupported", return_value="support ended"), \
             mock.patch.object(tf, "annotate_result", side_effect=lambda result: result):
            result = tf.run_rescuezilla_check(
                spec,
                "Official",
                ["https://rescuezilla.example/releases"],
                "2.6.1-64bit.noble",
            )

        self.assertEqual(result.status, "UNKNOWN")
        self.assertIn("activity stale", result.detail)
        self.assertIn("support ended", result.detail)
        self.assertIn("source: https://rescuezilla.example/releases", result.detail)


class CacheBehaviorRegressionTests(unittest.TestCase):
    def tearDown(self) -> None:
        reset_test_state()

    def test_lifecycle_release_dates_from_api_caches_two_urls(self) -> None:
        calls: list[tuple[str, dict[str, object]]] = []

        def fake_fetch(url: str, **kwargs: object) -> str:
            calls.append((url, kwargs))
            if "debian" in url:
                return '[{"cycle":"12","releaseDate":"2023-06-10"}]'
            return '[{"cycle":"42","releaseDate":"2025-04-15"}]'

        with mock.patch.object(tf, "fetch_text_cached", side_effect=fake_fetch):
            debian = tf.lifecycle_release_dates_from_api("https://example.invalid/debian.json")
            fedora = tf.lifecycle_release_dates_from_api("https://example.invalid/fedora.json")
            debian_again = tf.lifecycle_release_dates_from_api("https://example.invalid/debian.json")

        self.assertEqual(debian[12].strftime("%Y-%m-%d"), "2023-06-10")
        self.assertEqual(fedora[42].strftime("%Y-%m-%d"), "2025-04-15")
        self.assertEqual(debian_again[12].strftime("%Y-%m-%d"), "2023-06-10")
        call_urls = [url for url, _ in calls]
        self.assertEqual(call_urls.count("https://example.invalid/debian.json"), 1)
        self.assertEqual(call_urls.count("https://example.invalid/fedora.json"), 1)
        for _, kwargs in calls:
            self.assertEqual(kwargs["max_age_seconds"], tf.LIFECYCLE_CACHE_MAX_AGE_SECONDS)
            self.assertEqual(kwargs["retries"], 0)
            self.assertTrue(kwargs["stale_on_error"])

    def test_rocky_eol_by_major_uses_lifecycle_cache_policy(self) -> None:
        calls: list[tuple[str, dict[str, object]]] = []

        def fake_fetch(url: str, **kwargs: object) -> str:
            calls.append((url, kwargs))
            return '[{"cycle":"10","eol":"2035-05-31"}]'

        with mock.patch.object(tf, "fetch_text_cached", side_effect=fake_fetch):
            eol = tf.rocky_eol_by_major()

        self.assertEqual(eol[10].strftime("%Y-%m-%d"), "2035-05-31")
        self.assertEqual(calls[0][0], tf.LIFECYCLE_ROCKY_URL)
        self.assertEqual(calls[0][1]["max_age_seconds"], tf.LIFECYCLE_CACHE_MAX_AGE_SECONDS)
        self.assertEqual(calls[0][1]["retries"], 0)
        self.assertTrue(calls[0][1]["stale_on_error"])

    def test_popos_upstream_variants_caches_result_across_calls(self) -> None:
        fetch_map = {
            tf.FOSSTORRENTS_POPOS_URL: 'href="pop-os_24.04_amd64_generic_23.iso"',
        }

        with mock.patch.object(tf, "fetch_text_cached", side_effect=lambda url: fetch_map.get(url, "")):
            first = tf.popos_upstream_variants()
            second = tf.popos_upstream_variants()

        self.assertEqual(first["intel"], "24.04_amd64_generic_23")
        self.assertIs(first, second)


class CollectRemovalCandidatesTests(unittest.TestCase):
    """Fixture tests for collect_removal_candidates() regex and EOL logic."""

    def _expired(self) -> "tf.datetime":
        from datetime import datetime, timezone
        return datetime(2030, 1, 1, tzinfo=timezone.utc)

    def _results(self, **upstream_by_name: str) -> "list[tf.CheckResult]":
        return [
            tf.CheckResult(name=name, status="OK", local=ver, upstream=ver, detail="", source="")
            for name, ver in upstream_by_name.items()
        ]

    def test_expired_ubuntu_torrent_is_flagged(self) -> None:
        fn = "ubuntu-20.04-desktop-amd64.iso.torrent"
        with mock.patch.object(tf, "ubuntu_release_date_for_series", return_value=tf.datetime(2020, 4, 23, tzinfo=tf.timezone.utc)):
            candidates = tf.collect_removal_candidates([fn], [], now=self._expired())
        self.assertEqual(len(candidates), 1)
        self.assertIn("20.04", candidates[0].reason)

    def test_current_ubuntu_torrent_is_not_flagged(self) -> None:
        fn = "ubuntu-24.04-desktop-amd64.iso.torrent"
        # Release date well before now, but EOL is in the future (24.04 LTS = 5 years).
        with mock.patch.object(tf, "ubuntu_release_date_for_series", return_value=tf.datetime(2024, 4, 25, tzinfo=tf.timezone.utc)):
            candidates = tf.collect_removal_candidates([fn], [], now=tf.datetime(2026, 1, 1, tzinfo=tf.timezone.utc))
        self.assertEqual(candidates, [])

    def test_older_netbsd_major_is_kept_until_its_own_eol(self) -> None:
        # NetBSD supports the previous major; 10.1 must not be "superseded" by 11.0.
        fn = "NetBSD-10.1-amd64-install.img.gz.torrent"
        results = self._results(**{"NetBSD amd64 ISO": "11.0"})
        feed = '[{"cycle": "11", "eol": false}, {"cycle": "10", "eol": "2027-01-01"}]'
        with mock.patch.object(tf, "lifecycle_api_text", return_value=feed):
            self.assertEqual(
                tf.collect_removal_candidates([fn], results, now=self._utc(2026, 11, 1)), []
            )
            candidates = tf.collect_removal_candidates([fn], results, now=self._utc(2027, 2, 1))
            self.assertEqual(len(candidates), 1)
            self.assertIn("NetBSD", candidates[0].reason)
            self.assertEqual(
                tf.collect_removal_candidates(
                    ["NetBSD-11.0-amd64.iso.torrent"], results, now=self._utc(2040, 1, 1)
                ),
                [],
            )

    def test_proxmox_mail_gateway_flags_only_after_published_eol(self) -> None:
        feed = '[{"cycle": "9", "eol": false}, {"cycle": "8", "eol": "2026-08-31"}]'
        with mock.patch.object(tf, "lifecycle_api_text", return_value=feed):
            old, cur = "proxmox-mail-gateway_8.2-1.iso.torrent", "proxmox-mail-gateway_9.1-1.iso.torrent"
            self.assertEqual(tf.collect_removal_candidates([old], [], now=self._utc(2026, 8, 1)), [])
            self.assertEqual(len(tf.collect_removal_candidates([old], [], now=self._utc(2026, 10, 1))), 1)
            self.assertEqual(tf.collect_removal_candidates([cur], [], now=self._utc(2040, 1, 1)), [])

    def test_more_feed_distros_flag_after_eol_with_lifecycle_api_down(self) -> None:
        cases = [
            ("alpine-standard-3.23.3-x86_64.iso.torrent",
             self._utc(2027, 10, 1), self._utc(2027, 12, 1), "Alpine"),
            ("Mageia-10-x86_64.torrent",
             self._utc(2028, 3, 1), self._utc(2028, 5, 1), "Mageia"),
            ("linuxmint-22.3-cinnamon-64bit.iso.torrent",
             self._utc(2029, 4, 1), self._utc(2029, 6, 1), "Linux Mint"),
            ("linuxmint-27-cinnamon-64bit.iso.torrent",
             self._utc(2031, 4, 1), self._utc(2031, 6, 1), "Linux Mint"),
            ("MX-25.3_Xfce_ahs_x64.iso.torrent",
             self._utc(2030, 6, 1), self._utc(2030, 8, 1), "MX Linux"),
            ("antiX-26.1_x64-full.iso.torrent",
             self._utc(2030, 7, 1), self._utc(2030, 9, 1), "antiX"),
        ]
        with mock.patch.object(tf, "lifecycle_api_text", side_effect=OSError("down")):
            for fn, before, after, reason in cases:
                with self.subTest(fn=fn):
                    self.assertEqual(tf.collect_removal_candidates([fn], [], now=before), [])
                    candidates = tf.collect_removal_candidates([fn], [], now=after)
                    self.assertEqual(len(candidates), 1)
                    self.assertIn(reason, candidates[0].reason)

    def test_linuxmint_first_release_of_a_major_uses_major_cycle(self) -> None:
        feed = '[{"cycle": "22", "eol": "2029-04-30"}]'
        with mock.patch.object(tf, "lifecycle_api_text", return_value=feed):
            self.assertEqual(
                tf.format_expires("Linux Mint Cinnamon", local="22.0", upstream=None), "2029-04-30"
            )

    def test_current_netbsd_torrent_is_not_flagged(self) -> None:
        fn = "NetBSD-10.1-amd64-install.img.gz.torrent"
        results = self._results(**{"NetBSD amd64 ISO": "10.1"})
        candidates = tf.collect_removal_candidates([fn], results)
        self.assertEqual(candidates, [])

    def test_previous_major_freebsd_torrent_is_kept_until_its_own_eol(self) -> None:
        # FreeBSD supports the previous major alongside the current one, so a held
        # 14.5 must not be flagged as "superseded" by 15.1; only its own EOL counts.
        fn = "FreeBSD-14.5-RELEASE-amd64-dvd1.iso.torrent"
        results = self._results(**{"FreeBSD amd64 RELEASE": "15.1"})
        with mock.patch.object(tf, "lifecycle_api_text", side_effect=OSError("down")):
            self.assertEqual(
                tf.collect_removal_candidates([fn], results, now=self._utc(2027, 5, 1)), []
            )
            candidates = tf.collect_removal_candidates([fn], results, now=self._utc(2027, 8, 1))
        self.assertEqual(len(candidates), 1)
        self.assertIn("FreeBSD", candidates[0].reason)

    def test_expired_popos_variants_are_flagged(self) -> None:
        # All three variant tokens (intel/generic/nvidia) must be recognised.
        with mock.patch.object(
            tf, "ubuntu_release_date_for_series",
            return_value=tf.datetime(2018, 4, 26, tzinfo=tf.timezone.utc),
        ):
            candidates = tf.collect_removal_candidates(
                [
                    "pop-os_18.04_amd64_intel_23.iso.torrent",
                    "pop-os_18.04_amd64_generic_23.iso.torrent",
                    "pop-os_18.04_amd64_nvidia_23.iso.torrent",
                ],
                [],
                now=self._expired(),
            )
        flagged = {c.filename for c in candidates}
        self.assertEqual(
            flagged,
            {
                "pop-os_18.04_amd64_intel_23.iso.torrent",
                "pop-os_18.04_amd64_generic_23.iso.torrent",
                "pop-os_18.04_amd64_nvidia_23.iso.torrent",
            },
        )

    def test_unrecognised_filename_is_ignored(self) -> None:
        fn = "some-random-file.torrent"
        candidates = tf.collect_removal_candidates([fn], [])
        self.assertEqual(candidates, [])

    def test_expired_rocky9_torrent_is_flagged(self) -> None:
        from datetime import datetime, timezone
        after_eol = datetime(2033, 1, 1, tzinfo=timezone.utc)
        candidates = tf.collect_removal_candidates(
            ["Rocky-9.7-x86_64-dvd.torrent"], [], now=after_eol
        )
        self.assertEqual(len(candidates), 1)
        self.assertIn("Rocky Linux 9", candidates[0].reason)

    def test_current_rocky9_torrent_is_not_flagged(self) -> None:
        from datetime import datetime, timezone
        before_eol = datetime(2030, 1, 1, tzinfo=timezone.utc)
        candidates = tf.collect_removal_candidates(
            ["Rocky-9.7-x86_64-dvd.torrent"], [], now=before_eol
        )
        self.assertEqual(candidates, [])

    def test_expired_debian_torrent_is_flagged(self) -> None:
        # Debian 10 + 60 months → EOL ~mid-2024. now=2030 puts us well past.
        fn = "debian-10.13.0-amd64-netinst.iso.torrent"
        candidates = tf.collect_removal_candidates([fn], [], now=self._expired())
        self.assertEqual(len(candidates), 1)
        self.assertIn("Debian 10", candidates[0].reason)

    def test_current_debian_torrent_is_not_flagged(self) -> None:
        fn = "debian-13.5.0-amd64-netinst.iso.torrent"
        # Debian 13 + 60 months = 2030-08, so now=2026-06 is well within support.
        within_support = tf.datetime(2026, 6, 1, tzinfo=tf.timezone.utc)
        candidates = tf.collect_removal_candidates([fn], [], now=within_support)
        self.assertEqual(candidates, [])

    def test_debian_13_expiry_works_when_lifecycle_api_is_down(self) -> None:
        # Same guard as the Fedora one: the fallback table must cover the Debian
        # release we hold. D13 released 2025-08-09, so expiry is 2030-08-09.
        fn = "debian-13.7.0-amd64-netinst.iso.torrent"
        before = tf.datetime(2030, 7, 1, tzinfo=tf.timezone.utc)
        after = tf.datetime(2030, 9, 1, tzinfo=tf.timezone.utc)
        with mock.patch.object(tf, "lifecycle_release_dates_from_api", side_effect=OSError("down")):
            self.assertEqual(tf.collect_removal_candidates([fn], [], now=before), [])
            candidates = tf.collect_removal_candidates([fn], [], now=after)
        self.assertEqual(len(candidates), 1)
        self.assertIn("Debian 13", candidates[0].reason)

    def _utc(self, y: int, m: int, d: int):
        return tf.datetime(y, m, d, tzinfo=tf.timezone.utc)

    def test_feed_distros_flag_after_eol_with_lifecycle_api_down(self) -> None:
        # (filename, last safe day, first day past EOL, reason text); EOL dates
        # come from the offline fallback tables.
        cases = [
            ("nixos-graphical-26.05.12400.da6dc0e7b260-x86_64-linux.iso.torrent",
             self._utc(2026, 12, 1), self._utc(2027, 1, 15), "NixOS Graphical x86_64"),
            ("proxmox-ve_8.4-1.iso.torrent",
             self._utc(2026, 8, 1), self._utc(2026, 9, 15), "Proxmox VE"),
            ("proxmox-backup-server_3.4-1.iso.torrent",
             self._utc(2026, 8, 1), self._utc(2026, 9, 15), "Proxmox Backup Server"),
        ]
        with mock.patch.object(tf, "lifecycle_api_text", side_effect=OSError("down")):
            for fn, before, after, reason in cases:
                with self.subTest(fn=fn):
                    self.assertEqual(tf.collect_removal_candidates([fn], [], now=before), [])
                    candidates = tf.collect_removal_candidates([fn], [], now=after)
                    self.assertEqual(len(candidates), 1)
                    self.assertIn(reason, candidates[0].reason)

    def test_proxmox_current_major_without_published_eol_is_never_flagged(self) -> None:
        feed = '[{"cycle": "9", "eol": false}, {"cycle": "8", "eol": "2026-08-31"}]'
        with mock.patch.object(tf, "lifecycle_api_text", return_value=feed):
            far_future = self._utc(2040, 1, 1)
            self.assertEqual(
                tf.collect_removal_candidates(["proxmox-ve_9.2-1.iso.torrent"], [], now=far_future), []
            )
            self.assertIsNone(tf.format_expires("Proxmox VE", local="9.2-1", upstream="9.2-1"))
            self.assertEqual(tf.format_expires("Proxmox VE", local="8.4-1", upstream=None), "2026-08-31")

    def test_feed_eol_date_wins_over_fallback_and_shows_in_expires(self) -> None:
        feed = '[{"cycle": "26.05", "eol": "2026-11-15"}]'
        with mock.patch.object(tf, "lifecycle_api_text", return_value=feed):
            self.assertEqual(
                tf.format_expires("NixOS Graphical x86_64", local="26.05.12400.da6dc0e7b260", upstream=None),
                "2026-11-15",
            )
        with mock.patch.object(tf, "lifecycle_api_text", side_effect=OSError("down")):
            self.assertEqual(
                tf.format_expires("FreeBSD amd64 RELEASE", local="15.1", upstream="15.1"), "2027-03-31"
            )

    def test_freebsd_previous_release_kept_through_transition_and_overlap(self) -> None:
        # 16.0 becomes current while 15.1 is still supported: both are kept until
        # 15.1's own EOL, after which only 15.1 is a removal candidate.
        feed = '[{"cycle": "16.0", "eol": false}, {"cycle": "15.1", "eol": "2027-03-31"}]'
        files = ["FreeBSD-15.1-RELEASE-amd64-dvd1.iso.torrent", "FreeBSD-16.0-RELEASE-amd64-dvd1.iso.torrent"]
        results = self._results(**{"FreeBSD amd64 RELEASE": "16.0"})
        with mock.patch.object(tf, "lifecycle_api_text", return_value=feed):
            self.assertEqual(tf.collect_removal_candidates(files, results, now=self._utc(2027, 1, 1)), [])
            candidates = tf.collect_removal_candidates(files, results, now=self._utc(2027, 5, 1))
        self.assertEqual([c.filename for c in candidates], [files[0]])

    def test_unknown_eol_is_never_flagged(self) -> None:
        far_future = self._utc(2040, 1, 1)
        cases = {
            "feed down, release in no table": (OSError("down"), "FreeBSD-13.0-RELEASE-amd64-dvd1.iso.torrent"),
            "feed is not JSON": ("not json", "FreeBSD-13.0-RELEASE-amd64-dvd1.iso.torrent"),
            "feed has eol=true but no date": ('[{"cycle": "13.0", "eol": true}]',
                                              "FreeBSD-13.0-RELEASE-amd64-dvd1.iso.torrent"),
            "cycle absent from feed": ('[{"cycle": "15.1", "eol": "2027-03-31"}]',
                                       "FreeBSD-13.0-RELEASE-amd64-dvd1.iso.torrent"),
        }
        for label, (feed, fn) in cases.items():
            with self.subTest(label):
                patch = (
                    mock.patch.object(tf, "lifecycle_api_text", side_effect=feed)
                    if isinstance(feed, Exception)
                    else mock.patch.object(tf, "lifecycle_api_text", return_value=feed)
                )
                with patch:
                    self.assertEqual(tf.collect_removal_candidates([fn], [], now=far_future), [])

    def test_persisted_lifecycle_feed_covers_release_missing_from_fallback(self) -> None:
        # The feed was fetched on an earlier run (cache entry is long expired); now it is
        # down. The cached copy must still date FreeBSD 13.5, which no fallback table holds.
        feed = '[{"cycle": "13.5", "eol": "2026-06-30"}]'
        val_key, ts_key = tf.http_text_cache_keys(tf.LIFECYCLE_FREEBSD_URL)
        tf.cache_set(val_key, feed)
        tf.cache_set(ts_key, "1")
        fn = "FreeBSD-13.5-RELEASE-amd64-dvd1.iso.torrent"
        with mock.patch.object(tf, "fetch_text", side_effect=RuntimeError("down")):
            self.assertEqual(tf.collect_removal_candidates([fn], [], now=self._utc(2026, 5, 1)), [])
            self.assertEqual(len(tf.collect_removal_candidates([fn], [], now=self._utc(2026, 8, 1))), 1)

    def test_unreachable_lifecycle_feed_with_no_cache_is_noted(self) -> None:
        tf.LIFECYCLE_FEED_ISSUES.clear()
        self.addCleanup(tf.LIFECYCLE_FEED_ISSUES.clear)
        for key in tf.http_text_cache_keys(tf.LIFECYCLE_FREEBSD_URL):
            tf.cache_set(key, "")  # an empty entry counts as no cached copy
        self.assertIsNone(tf.lifecycle_feed_issue_note())
        with mock.patch.object(tf, "fetch_text", side_effect=RuntimeError("down")):
            with self.assertRaises(RuntimeError):
                tf.lifecycle_api_text(tf.LIFECYCLE_FREEBSD_URL)
        note = tf.lifecycle_feed_issue_note()
        self.assertIn("endoflife.date unreachable", note)
        self.assertIn("1 using built-in fallback tables (freebsd)", note)

    def test_stale_cached_lifecycle_feed_is_noted_with_its_age(self) -> None:
        tf.LIFECYCLE_FEED_ISSUES.clear()
        self.addCleanup(tf.LIFECYCLE_FEED_ISSUES.clear)
        val_key, ts_key = tf.http_text_cache_keys(tf.LIFECYCLE_NIXOS_URL)
        tf.cache_set(val_key, "[]")
        tf.cache_set(ts_key, str(int(tf.time.time()) - 10 * 86400))
        with mock.patch.object(tf, "fetch_text", side_effect=RuntimeError("down")):
            self.assertEqual(tf.lifecycle_api_text(tf.LIFECYCLE_NIXOS_URL), "[]")
        self.assertIn("1 using cached copies up to 10d old", tf.lifecycle_feed_issue_note())

    def test_reachable_lifecycle_feed_produces_no_note(self) -> None:
        tf.LIFECYCLE_FEED_ISSUES.clear()
        self.addCleanup(tf.LIFECYCLE_FEED_ISSUES.clear)
        with mock.patch.object(tf, "fetch_text", return_value="[]"):
            tf.lifecycle_api_text(tf.LIFECYCLE_ALPINE_URL)
        self.assertIsNone(tf.lifecycle_feed_issue_note())

    def test_expired_fedora_torrent_is_flagged(self) -> None:
        # Fedora policy is release + 13 months; F40 EOL ~2025-05. now=2030 is past.
        fn = "Fedora-Workstation-Live-x86_64-40.torrent"
        candidates = tf.collect_removal_candidates([fn], [], now=self._expired())
        self.assertEqual(len(candidates), 1)
        self.assertIn("Fedora 40", candidates[0].reason)

    def test_fedora_44_expiry_works_when_lifecycle_api_is_down(self) -> None:
        # The fallback table must cover the Fedora release we actually hold, or an
        # endoflife.date outage silently hides the removal candidate. F44 released
        # 2026-04-28, so expiry is 2027-05-28.
        fn = "Fedora-Workstation-Live-x86_64-44.torrent"
        before = tf.datetime(2027, 5, 1, tzinfo=tf.timezone.utc)
        after = tf.datetime(2027, 7, 1, tzinfo=tf.timezone.utc)
        with mock.patch.object(tf, "lifecycle_release_dates_from_api", side_effect=OSError("down")):
            self.assertEqual(tf.collect_removal_candidates([fn], [], now=before), [])
            candidates = tf.collect_removal_candidates([fn], [], now=after)
        self.assertEqual(len(candidates), 1)
        self.assertIn("Fedora 44", candidates[0].reason)

    def test_fedora_45_expiry_works_when_lifecycle_api_is_down(self) -> None:
        # F45 released 2026-11-03, so expiry is 2027-12-03; F44 (2027-05-28) is kept
        # alongside it until its own date.
        f44, f45 = "Fedora-Workstation-Live-x86_64-44.torrent", "Fedora-Workstation-Live-x86_64-45.torrent"
        with mock.patch.object(tf, "lifecycle_release_dates_from_api", side_effect=OSError("down")):
            self.assertEqual(tf.collect_removal_candidates([f44, f45], [], now=self._utc(2027, 5, 1)), [])
            mid = tf.collect_removal_candidates([f44, f45], [], now=self._utc(2027, 7, 1))
            self.assertEqual([c.filename for c in mid], [f44])
            self.assertEqual(tf.collect_removal_candidates([f45], [], now=self._utc(2027, 11, 1)), [])
            self.assertEqual(len(tf.collect_removal_candidates([f45], [], now=self._utc(2028, 1, 1))), 1)

    def test_fedora_release_missing_from_lagging_feed_uses_fallback_table(self) -> None:
        # endoflife.date lacked Fedora 45 on release day; the feed answered, so the
        # table must fill in the gap rather than only apply when the feed is down.
        feed = '[{"cycle": "44", "releaseDate": "2026-04-28"}]'
        with mock.patch.object(tf, "lifecycle_api_text", return_value=feed):
            self.assertEqual(
                tf.format_expires("Fedora Workstation x86_64", local="45", upstream="45"), "2027-12-03"
            )

    def test_expired_almalinux_torrent_is_flagged(self) -> None:
        # AlmaLinux 8 EOL is 2029-05-31 in RHEL_LIKE_EOL_UTC_BY_MAJOR; now=2030 is past.
        fn = "AlmaLinux-8.10-x86_64-dvd.torrent"
        candidates = tf.collect_removal_candidates([fn], [], now=self._expired())
        self.assertEqual(len(candidates), 1)
        self.assertIn("AlmaLinux 8", candidates[0].reason)

    def test_current_almalinux_torrent_is_not_flagged(self) -> None:
        # AlmaLinux 10 EOL is 2035, so now=2030 is well within support.
        fn = "AlmaLinux-10.0-x86_64-dvd.torrent"
        candidates = tf.collect_removal_candidates([fn], [], now=self._expired())
        self.assertEqual(candidates, [])

    def test_expired_rescuezilla_torrent_is_flagged(self) -> None:
        # rescuezilla on bionic (18.04, EOL 2023-04-30) — now=2030 is past.
        # Mock BOTH the codename→series lookup (which hits Ubuntu meta-release
        # over the network on a cold cache) and the release-date helper. Without
        # the codename mock the test silently produces 0 candidates if the
        # network is unavailable.
        fn = "rescuezilla-2.4.2-64bit.bionic.iso.torrent"
        with mock.patch.object(tf, "ubuntu_series_for_codename", return_value="18.04"), \
             mock.patch.object(
                 tf, "ubuntu_release_date_for_series",
                 return_value=tf.datetime(2018, 4, 26, tzinfo=tf.timezone.utc),
             ):
            candidates = tf.collect_removal_candidates([fn], [], now=self._expired())
        self.assertEqual(len(candidates), 1)
        self.assertIn("Rescuezilla", candidates[0].reason)


class RockyDynamicDiscoveryTests(unittest.TestCase):
    def test_rocky_check_name(self) -> None:
        self.assertEqual(tf.rocky_check_name(8), "Rocky Linux 8 x86_64 DVD1")
        self.assertEqual(tf.rocky_check_name(9), "Rocky Linux 9 x86_64 DVD")
        self.assertEqual(tf.rocky_check_name(10), "Rocky Linux 10 x86_64 DVD1")
        self.assertEqual(tf.rocky_check_name(11), "Rocky Linux 11 x86_64 DVD1")

    def test_rocky_dvd_suffix(self) -> None:
        self.assertEqual(tf.rocky_dvd_suffix(8), "dvd1?")
        self.assertEqual(tf.rocky_dvd_suffix(9), "dvd")
        self.assertEqual(tf.rocky_dvd_suffix(10), "dvd1?")
        self.assertEqual(tf.rocky_dvd_suffix(11), "dvd1?")

    def test_rocky_10_accepts_both_torrent_names(self) -> None:
        # 10.2 was ...-dvd1.torrent; 10.3 renamed it to ...-dvd.torrent.
        spec = next(c for c in tf.make_checks(["Rocky-10.2-x86_64-dvd1.torrent"])
                    if c.name == "Rocky Linux 10 x86_64 DVD1")
        self.assertEqual(spec.local_get(["Rocky-10.2-x86_64-dvd1.torrent"]), "10.2")
        self.assertEqual(
            spec.local_get(["Rocky-10.2-x86_64-dvd1.torrent", "Rocky-10.3-x86_64-dvd.torrent"]),
            "10.3",
        )
        page = (
            '<a href="Rocky-10.3-x86_64-boot.torrent">b</a>'
            '<a href="Rocky-10.3-x86_64-dvd1.iso">i</a>'
            '<a href="Rocky-10.3-x86_64-dvd.torrent">t</a>'
        )
        with mock.patch.object(tf, "fetch_text_cached", return_value=page):
            self.assertEqual(spec.upstream_get(), "10.3")

    def test_rocky_8_is_checked_when_its_torrent_is_local(self) -> None:
        local = ["Rocky-8.10-x86_64-dvd1.torrent"]
        spec = next(c for c in tf.make_checks(local) if c.name == "Rocky Linux 8 x86_64 DVD1")
        self.assertEqual(spec.local_get(local), "8.10")
        page = (
            '<a href="Rocky-8.10-x86_64-boot.torrent">b</a>'
            '<a href="Rocky-8.10-x86_64-dvd1.iso">i</a>'
            '<a href="Rocky-8.10-x86_64-dvd1.torrent">t</a>'
        )
        with mock.patch.object(tf, "fetch_text_cached", return_value=page):
            self.assertEqual(spec.upstream_get(), "8.10")

    def test_rocky_major_versions_includes_local_even_if_expired(self) -> None:
        from datetime import datetime, timezone
        after_eol = datetime(2033, 1, 1, tzinfo=timezone.utc)
        versions = tf.rocky_major_versions_to_check(
            ["Rocky-9.7-x86_64-dvd.torrent", "Rocky-10.1-x86_64-dvd1.torrent"],
            now=after_eol,
        )
        self.assertIn(9, versions)
        self.assertIn(10, versions)

    def test_rocky_major_versions_includes_latest_supported_without_local(self) -> None:
        from datetime import datetime, timezone
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        versions = tf.rocky_major_versions_to_check([], now=now)
        self.assertIn(10, versions)

    def test_make_checks_includes_rocky9_and_rocky10(self) -> None:
        checks = tf.make_checks(
            ["Rocky-9.7-x86_64-dvd.torrent", "Rocky-10.1-x86_64-dvd1.torrent"]
        )
        names = [c.name for c in checks]
        self.assertIn("Rocky Linux 9 x86_64 DVD", names)
        self.assertIn("Rocky Linux 10 x86_64 DVD1", names)


class HaikuDynamicDiscoveryTests(unittest.TestCase):
    """Haiku R1 x86_64 used to be hardcoded to "r1beta5" forever (regressed
    real-world: beta6 shipped 2026-08-26 and the old check couldn't have ever
    reported it). Now dynamically discovers the latest beta from a mirror's
    Apache-style directory listing (OSU OSL first, AARNet fallback)."""

    def test_haiku_beta_key_orders_numerically_not_lexically(self) -> None:
        self.assertEqual(tf.haiku_beta_key("r1beta6"), (6,))
        self.assertEqual(tf.haiku_beta_key("r1beta10"), (10,))
        self.assertLess(tf.haiku_beta_key("r1beta6"), tf.haiku_beta_key("r1beta10"))
        self.assertEqual(tf.haiku_beta_key("not-a-beta"), (0,))

    @staticmethod
    def _fake_fetch(pages: dict):
        """fetch_text_cached stand-in keyed by URL; an Exception value is raised,
        an unlisted URL raises RuntimeError (like an HTTP error)."""
        calls: list = []

        def fake(url, *args, **kwargs):
            calls.append((url, kwargs.get("timeout")))
            val = pages.get(url, RuntimeError("404"))
            if isinstance(val, Exception):
                raise val
            return val

        fake.calls = calls  # type: ignore[attr-defined]
        return fake

    def test_haiku_latest_beta_upstream_happy_path(self) -> None:
        primary, _ = tf.HAIKU_MIRRORS
        root_html = (
            '<a href="r1beta4/">r1beta4/</a> <a href="r1beta5/">r1beta5/</a> '
            '<a href="r1beta6/">r1beta6/</a>'
        )
        dir_html = '<a href="haiku-r1beta6-x86_64.torrent">haiku-r1beta6-x86_64.torrent</a>'
        fake = self._fake_fetch({primary: root_html, f"{primary}r1beta6/": dir_html})
        with mock.patch.object(tf, "fetch_text_cached", side_effect=fake):
            self.assertEqual(tf.haiku_latest_beta_upstream(), "r1beta6")
        # primary answered, so the fallback mirror is never touched
        self.assertEqual([u for u, _ in fake.calls], [primary, f"{primary}r1beta6/"])

    def test_haiku_primary_mirror_gets_short_timeout_fallback_does_not(self) -> None:
        primary, fallback = tf.HAIKU_MIRRORS
        fake = self._fake_fetch({primary: RuntimeError("timeout"), fallback: "<html>empty</html>"})
        with mock.patch.object(tf, "fetch_text_cached", side_effect=fake):
            self.assertIsNone(tf.haiku_latest_beta_upstream())
        self.assertEqual(fake.calls, [(primary, tf.HAIKU_PRIMARY_TIMEOUT_SECONDS), (fallback, None)])

    def test_haiku_falls_back_when_primary_unreachable(self) -> None:
        primary, fallback = tf.HAIKU_MIRRORS
        fake = self._fake_fetch({
            primary: RuntimeError("timeout"),
            fallback: '<a href="r1beta6/">x</a>',
            f"{fallback}r1beta6/": '<a href="haiku-r1beta6-x86_64.torrent">x</a>',
        })
        with mock.patch.object(tf, "fetch_text_cached", side_effect=fake):
            self.assertEqual(tf.haiku_latest_beta_upstream(), "r1beta6")

    def test_haiku_falls_back_when_primary_dir_unreachable(self) -> None:
        primary, fallback = tf.HAIKU_MIRRORS
        fake = self._fake_fetch({
            primary: '<a href="r1beta6/">x</a>',
            f"{primary}r1beta6/": RuntimeError("503"),
            fallback: '<a href="r1beta6/">x</a>',
            f"{fallback}r1beta6/": '<a href="haiku-r1beta6-x86_64.torrent">x</a>',
        })
        with mock.patch.object(tf, "fetch_text_cached", side_effect=fake):
            self.assertEqual(tf.haiku_latest_beta_upstream(), "r1beta6")

    def test_haiku_falls_back_when_primary_lags_without_torrent(self) -> None:
        # a mirror that lists the beta dir but hasn't synced the .torrent yet
        primary, fallback = tf.HAIKU_MIRRORS
        fake = self._fake_fetch({
            primary: '<a href="r1beta7/">x</a>',
            f"{primary}r1beta7/": '<a href="haiku-r1beta7-x86_64-anyboot.iso">x</a>',
            fallback: '<a href="r1beta7/">x</a>',
            f"{fallback}r1beta7/": '<a href="haiku-r1beta7-x86_64.torrent">x</a>',
        })
        with mock.patch.object(tf, "fetch_text_cached", side_effect=fake):
            self.assertEqual(tf.haiku_latest_beta_upstream(), "r1beta7")

    def test_haiku_latest_beta_upstream_picks_highest_out_of_order(self) -> None:
        primary, _ = tf.HAIKU_MIRRORS
        fake = self._fake_fetch({
            primary: '<a href="r1beta6/">x</a> <a href="r1beta10/">x</a> <a href="r1beta5/">x</a>',
            f"{primary}r1beta10/": '<a href="haiku-r1beta10-x86_64.torrent">x</a>',
        })
        with mock.patch.object(tf, "fetch_text_cached", side_effect=fake):
            self.assertEqual(tf.haiku_latest_beta_upstream(), "r1beta10")

    def test_haiku_latest_beta_upstream_no_torrent_yet(self) -> None:
        # no mirror has the .torrent listed yet
        fake = self._fake_fetch({
            **{m: '<a href="r1beta6/">x</a>' for m in tf.HAIKU_MIRRORS},
            **{f"{m}r1beta6/": '<a href="haiku-r1beta6-x86_64-anyboot.iso">x</a>'
               for m in tf.HAIKU_MIRRORS},
        })
        with mock.patch.object(tf, "fetch_text_cached", side_effect=fake):
            self.assertIsNone(tf.haiku_latest_beta_upstream())

    def test_haiku_latest_beta_upstream_root_unreachable(self) -> None:
        with mock.patch.object(tf, "fetch_text_cached", side_effect=RuntimeError("503")):
            self.assertIsNone(tf.haiku_latest_beta_upstream())

    def test_haiku_latest_beta_upstream_dir_unreachable(self) -> None:
        fake = self._fake_fetch({m: '<a href="r1beta6/">x</a>' for m in tf.HAIKU_MIRRORS})
        with mock.patch.object(tf, "fetch_text_cached", side_effect=fake):
            self.assertIsNone(tf.haiku_latest_beta_upstream())

    def test_haiku_latest_beta_upstream_no_beta_folders(self) -> None:
        with mock.patch.object(tf, "fetch_text_cached", return_value="<html>empty</html>"):
            self.assertIsNone(tf.haiku_latest_beta_upstream())

    def test_make_checks_includes_haiku_with_dynamic_name(self) -> None:
        checks = tf.make_checks(["haiku-r1beta6-x86_64.torrent"])
        names = [c.name for c in checks]
        self.assertIn("Haiku R1 x86_64", names)
        self.assertNotIn("Haiku R1/beta5 x86_64", names)


class HostQuarantineTests(unittest.TestCase):
    def tearDown(self) -> None:
        tf.reset_host_health()
        reset_test_state()

    def test_failures_under_threshold_do_not_quarantine(self) -> None:
        url = "https://flaky.example.com/file"
        for _ in range(tf.HOST_QUARANTINE_THRESHOLD - 1):
            tf.record_host_failure(url)
        self.assertFalse(tf.host_is_quarantined(url))

    def test_threshold_failures_quarantine_host(self) -> None:
        url = "https://flaky.example.com/file"
        tripped = False
        for _ in range(tf.HOST_QUARANTINE_THRESHOLD):
            tripped = tf.record_host_failure(url) or tripped
        self.assertTrue(tripped)
        self.assertTrue(tf.host_is_quarantined(url))
        self.assertTrue(tf.host_is_quarantined("https://flaky.example.com/other-path"))
        self.assertFalse(tf.host_is_quarantined("https://other.example.com/file"))

    def test_success_clears_failure_counter(self) -> None:
        url = "https://flaky.example.com/file"
        for _ in range(tf.HOST_QUARANTINE_THRESHOLD - 1):
            tf.record_host_failure(url)
        tf.record_host_success(url)
        # One more failure should not trip — counter was reset
        tf.record_host_failure(url)
        self.assertFalse(tf.host_is_quarantined(url))

    def test_failures_outside_window_do_not_count(self) -> None:
        url = "https://flaky.example.com/file"
        now = time.time()
        old = now - tf.HOST_QUARANTINE_WINDOW_SECONDS - 10
        for _ in range(tf.HOST_QUARANTINE_THRESHOLD - 1):
            tf.record_host_failure(url, now=old)
        # New failure inside the window: stale ones get trimmed, only 1 remains
        tf.record_host_failure(url, now=now)
        self.assertFalse(tf.host_is_quarantined(url, now=now))

    def test_quarantine_expires_after_duration(self) -> None:
        url = "https://flaky.example.com/file"
        now = time.time()
        for _ in range(tf.HOST_QUARANTINE_THRESHOLD):
            tf.record_host_failure(url, now=now)
        self.assertTrue(tf.host_is_quarantined(url, now=now))
        later = now + tf.HOST_QUARANTINE_DURATION_SECONDS + 1
        self.assertFalse(tf.host_is_quarantined(url, now=later))

    def test_fetch_text_skips_network_when_quarantined(self) -> None:
        url = "https://quarantined.example.com/file"
        for _ in range(tf.HOST_QUARANTINE_THRESHOLD):
            tf.record_host_failure(url)

        with mock.patch.object(tf, "http_session") as session_factory:
            with self.assertRaises(tf.UpstreamUnavailable):
                tf.fetch_text(url)
            session_factory.assert_not_called()

    def test_fetch_text_records_failures_then_quarantines(self) -> None:
        import requests as _requests
        url = "https://timeout.example.com/file"
        session = mock.MagicMock()
        session.get.side_effect = _requests.Timeout("simulated")
        with mock.patch.object(tf, "http_session", return_value=session):
            for i in range(tf.HOST_QUARANTINE_THRESHOLD):
                # Distinct URLs: a repeat of the same URL is served from the
                # failure memo and is not a new network failure for the host.
                with self.assertRaises(RuntimeError):
                    tf.fetch_text(f"{url}?n={i}", retries=0)
        self.assertTrue(tf.host_is_quarantined(url))

    def test_fetch_text_repeats_failed_url_without_new_network_call(self) -> None:
        import requests as _requests
        url = "https://repeatfail.example.com/26.04/"
        session = mock.MagicMock()
        session.get.side_effect = _requests.exceptions.ReadTimeout("simulated")
        with mock.patch.object(tf, "http_session", return_value=session):
            for _ in range(3):
                with self.assertRaises(RuntimeError):
                    tf.fetch_text(url, retries=0)
        self.assertEqual(session.get.call_count, 1)
        self.assertFalse(tf.host_is_quarantined(url))

    def test_fetch_text_failure_memo_expires_and_is_per_timeout(self) -> None:
        import requests as _requests
        url = "https://memoexpire.example.com/x"
        session = mock.MagicMock()
        session.get.side_effect = _requests.exceptions.ReadTimeout("simulated")
        with mock.patch.object(tf, "http_session", return_value=session):
            with self.assertRaises(RuntimeError):
                tf.fetch_text(url, timeout=5, retries=0)
            with self.assertRaises(RuntimeError):
                tf.fetch_text(url, timeout=9, retries=0)   # different timeout: own key
            self.assertEqual(session.get.call_count, 2)
            with tf.HTTP_TEXT_CACHE_LOCK:
                tf.HTTP_TEXT_FAILED[(url, 5)] = (time.monotonic() - 1, RuntimeError, "old")
            with self.assertRaises(RuntimeError):
                tf.fetch_text(url, timeout=5, retries=0)   # expired: retried live
            self.assertEqual(session.get.call_count, 3)

    def test_fetch_text_succeeds_after_failure_memo_expires(self) -> None:
        import requests as _requests
        url = "https://recovers.example.com/x"
        ok = mock.MagicMock(status_code=200, text="fresh")
        session = mock.MagicMock()
        session.get.side_effect = [_requests.exceptions.ReadTimeout("simulated"), ok]
        with mock.patch.object(tf, "http_session", return_value=session):
            with self.assertRaises(RuntimeError):
                tf.fetch_text(url, retries=0)
            with tf.HTTP_TEXT_CACHE_LOCK:
                key = next(iter(tf.HTTP_TEXT_FAILED))
                _, exc, msg = tf.HTTP_TEXT_FAILED[key]
                tf.HTTP_TEXT_FAILED[key] = (time.monotonic() - 1, exc, msg)
            self.assertEqual(tf.fetch_text(url, retries=0), "fresh")
            self.assertEqual(tf.fetch_text(url, retries=0), "fresh")   # now from the text cache
        self.assertEqual(session.get.call_count, 2)
        self.assertNotIn(key, tf.HTTP_TEXT_FAILED)

    def test_fetch_text_accepts_connect_read_tuple_timeout(self) -> None:
        import requests as _requests
        url = "https://tupletimeout.example.com/x"
        ok = mock.MagicMock(status_code=200, text="body")
        session = mock.MagicMock()
        session.get.side_effect = [_requests.exceptions.ConnectTimeout("simulated"), ok]
        with mock.patch.object(tf, "http_session", return_value=session):
            with self.assertRaises(RuntimeError):
                tf.fetch_text(url, timeout=(1.5, 3), retries=0)
            with self.assertRaises(RuntimeError):
                tf.fetch_text(url, timeout=(1.5, 3), retries=0)   # memoized: no second call
            self.assertEqual(session.get.call_count, 1)
            self.assertEqual(session.get.call_args.kwargs["timeout"], (1.5, 3))
            self.assertEqual(tf.fetch_text(url, timeout=(2, 3), retries=0), "body")   # other pair: own key

    def test_fetch_text_waiters_reraise_failure_instead_of_refetching(self) -> None:
        import requests as _requests
        url = "https://waiters.example.com/x"
        started = threading.Event()
        release = threading.Event()
        session = mock.MagicMock()

        def slow_fail(*_a, **_kw):
            started.set()
            release.wait(5)
            raise _requests.exceptions.ReadTimeout("simulated")

        session.get.side_effect = slow_fail
        results: list = []

        def call() -> None:
            try:
                tf.fetch_text(url, retries=0)
            except RuntimeError as e:
                results.append(e)

        with mock.patch.object(tf, "http_session", return_value=session):
            first = threading.Thread(target=call)
            first.start()
            self.assertTrue(started.wait(5))
            others = [threading.Thread(target=call) for _ in range(2)]
            for th in others:
                th.start()
            time.sleep(0.1)
            release.set()
            for th in [first, *others]:
                th.join(5)
        self.assertEqual(len(results), 3)
        self.assertEqual(session.get.call_count, 1)

    def test_fetch_text_final_network_failure_recorded_on_collector(self) -> None:
        import requests as _requests
        url = "https://failrecord.example.com/file"
        session = mock.MagicMock()
        session.get.side_effect = _requests.exceptions.ConnectTimeout("simulated")
        collector = tf.TimingCollector()
        with mock.patch.object(tf, "http_session", return_value=session), \
             tf.configured_timing(collector):
            with self.assertRaises(RuntimeError):
                tf.fetch_text(url, retries=0)
        self.assertEqual(len(collector.failed_fetches), 1)
        failed = collector.failed_fetches[0]
        self.assertEqual((failed.url, failed.error), (url, "ConnectTimeout"))
        self.assertGreaterEqual(failed.seconds, 0.0)

    def test_format_timing_summary_shows_fail_rows_with_prewarm_tag(self) -> None:
        prewarm_url = tf.PREWARM_SHARED_URLS[0]
        summary = tf.RunTimingSummary(
            total_seconds=5.0, checks=[], fetch_calls=0, cache_hits=0, disk_cache_hits=0,
            inflight_waits=0, live_fetches=0, live_fetch_seconds=0.0, fetches=[],
            failed_fetches=[
                tf.FailedFetch("https://example.invalid/x", 1.0, "ReadTimeout"),
                tf.FailedFetch(prewarm_url, 3.2, "ConnectTimeout"),
            ],
        )
        fail_lines = [ln for ln in tf.format_timing_summary(summary) if ln.startswith("FAIL")]
        self.assertEqual(len(fail_lines), 2)
        self.assertIn("ConnectTimeout", fail_lines[0])
        self.assertIn("[prewarm]", fail_lines[0])
        self.assertNotIn("[prewarm]", fail_lines[1])

    def test_format_timing_summary_has_no_fail_rows_when_none(self) -> None:
        summary = tf.RunTimingSummary(
            total_seconds=1.0, checks=[], fetch_calls=0, cache_hits=0, disk_cache_hits=0,
            inflight_waits=0, live_fetches=0, live_fetch_seconds=0.0, fetches=[],
        )
        self.assertFalse(any(ln.startswith("FAIL") for ln in tf.format_timing_summary(summary)))

    def test_fetch_text_ssl_error_is_upstream_unavailable(self) -> None:
        import requests as _requests
        url = "https://badcert.example.com/file"
        session = mock.MagicMock()
        session.get.side_effect = _requests.exceptions.SSLError("cert verify failed")
        with mock.patch.object(tf, "http_session", return_value=session):
            with self.assertRaises(tf.UpstreamUnavailable) as cm:
                tf.fetch_text(url, retries=0)
        self.assertIn("TLS certificate verification failed", str(cm.exception))
        self.assertFalse(tf.host_is_quarantined(url))

    def test_fetch_redirect_ssl_error_is_upstream_unavailable(self) -> None:
        import requests as _requests
        url = "https://badcert.example.com/file"
        session = mock.MagicMock()
        session.head.side_effect = _requests.exceptions.SSLError("cert verify failed")
        with mock.patch.object(tf, "http_session", return_value=session):
            with self.assertRaises(tf.UpstreamUnavailable) as cm:
                tf.fetch_redirect_location(url)
        self.assertIn("TLS certificate verification failed", str(cm.exception))
        self.assertFalse(tf.host_is_quarantined(url))

    def test_fetch_text_cached_returns_stale_when_quarantined(self) -> None:
        url = "https://stale.example.com/listing"
        # Prime disk cache with a value, then expire its timestamp
        import hashlib
        url_hash = hashlib.sha256(url.encode()).hexdigest()[:24]
        val_key = f"http_dir_listing.{url_hash}.text"
        ts_key = f"http_dir_listing.{url_hash}.ts"
        tf.cache_set(val_key, "cached body")
        tf.cache_set(ts_key, str(int(time.time()) - 10 * 24 * 60 * 60))

        for _ in range(tf.HOST_QUARANTINE_THRESHOLD):
            tf.record_host_failure(url)

        with mock.patch.object(tf, "http_session") as session_factory:
            result = tf.fetch_text_cached(url, stale_on_error=True)
            session_factory.assert_not_called()
        self.assertEqual(result, "cached body")

    def test_http_403_does_not_quarantine(self) -> None:
        # A 403 is a deliberate block, not a flaky host: fetch_text raises
        # UpstreamUnavailable but records success (not failure) first, so repeated
        # 403s must never quarantine — unlike the timeout path which does.
        url = "https://forbidden.example.com/listing/"
        session = mock.MagicMock()
        session.get.return_value = mock.Mock(status_code=403)
        with mock.patch.object(tf, "http_session", return_value=session):
            for _ in range(tf.HOST_QUARANTINE_THRESHOLD + 1):
                with self.assertRaises(tf.UpstreamUnavailable):
                    tf.fetch_text(url, retries=0)
        self.assertFalse(tf.host_is_quarantined(url))


if __name__ == "__main__":
    unittest.main()
