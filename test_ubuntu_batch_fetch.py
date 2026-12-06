#!/usr/bin/env python3
"""Tests for ubuntu_batch_fetch.py.

fetch_pending_updates is exercised with torrent_freshness.run_checks,
ubuntu_latest_supported_lts_codename, and download_torrent monkeypatched, so
nothing here touches the network or filesystem beyond a temp dir.

Check names always carry the bare series (e.g. "Ubuntu 26.04 Desktop"), never
the point-release version — that's what result.upstream is for (e.g.
"26.04.1"). resolve_download must key off upstream for the filename, not
assume it's embedded in the name.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

import torrent_freshness as tf
import ubuntu_batch_fetch as ubf


def make_result(name, upstream, status="UPDATE", source="Official"):
    return tf.CheckResult(name=name, source=source, local=None, upstream=upstream, status=status)


class ResolveDownloadTests(unittest.TestCase):
    def test_plain_desktop(self):
        r = make_result("Ubuntu 26.04 Desktop", "26.04.1")
        url, filename = ubf.resolve_download(r)
        self.assertEqual(filename, "ubuntu-26.04.1-desktop-amd64.iso.torrent")
        self.assertEqual(url, "https://releases.ubuntu.com/26.04/ubuntu-26.04.1-desktop-amd64.iso.torrent")

    def test_plain_live_server(self):
        r = make_result("Ubuntu 26.04 Live Server", "26.04.1")
        url, filename = ubf.resolve_download(r)
        self.assertEqual(filename, "ubuntu-26.04.1-live-server-amd64.iso.torrent")
        self.assertEqual(url, "https://releases.ubuntu.com/26.04/ubuntu-26.04.1-live-server-amd64.iso.torrent")

    def test_flavor(self):
        r = make_result("Kubuntu 26.04 Desktop", "26.04.1")
        with mock.patch.object(tf, "ubuntu_latest_supported_lts_codename", return_value="resolute"):
            url, filename = ubf.resolve_download(r)
        self.assertEqual(filename, "kubuntu-26.04.1-desktop-amd64.iso.torrent")
        self.assertEqual(
            url,
            "https://torrent.ubuntu.com/kubuntu/releases/resolute/release/desktop/"
            "kubuntu-26.04.1-desktop-amd64.iso.torrent",
        )

    def test_all_flavor_slugs(self):
        for label, slug in ubf.FLAVOR_SLUGS.items():
            r = make_result(f"{label} 26.04 Desktop", "26.04")
            with mock.patch.object(tf, "ubuntu_latest_supported_lts_codename", return_value="resolute"):
                url, filename = ubf.resolve_download(r)
            self.assertEqual(filename, f"{slug}-26.04-desktop-amd64.iso.torrent")

    def test_flavor_returns_none_when_codename_unresolvable(self):
        r = make_result("Kubuntu 26.04 Desktop", "26.04.1")
        with mock.patch.object(tf, "ubuntu_latest_supported_lts_codename", return_value=None):
            self.assertIsNone(ubf.resolve_download(r))

    def test_unrelated_check_returns_none(self):
        r = make_result("Arch Linux ISO", "2026.08.01")
        self.assertIsNone(ubf.resolve_download(r))

    def test_no_upstream_returns_none(self):
        r = make_result("Ubuntu 26.04 Desktop", None)
        self.assertIsNone(ubf.resolve_download(r))

    def test_name_with_point_release_series_does_not_match(self):
        # Defensive: a check name should never actually carry a point-release
        # series, but make sure a mismatched/malformed name doesn't false-match.
        r = make_result("Ubuntu 26.04.1 Desktop", "26.04.1")
        self.assertIsNone(ubf.resolve_download(r))


class FetchPendingUpdatesTests(unittest.TestCase):
    def test_no_updates(self):
        with tempfile.TemporaryDirectory() as d:
            with mock.patch.object(tf, "run_checks", return_value=[
                make_result("Ubuntu 26.04 Desktop", "26.04", status="OK"),
            ]):
                code = ubf.fetch_pending_updates(Path(d))
        self.assertEqual(code, 0)

    def test_downloads_update_and_skips_existing(self):
        with tempfile.TemporaryDirectory() as d:
            torrent_dir = Path(d)
            existing = torrent_dir / "kubuntu-26.04.1-desktop-amd64.iso.torrent"
            existing.write_bytes(b"already here")

            results = [
                make_result("Ubuntu 26.04 Desktop", "26.04.1"),
                make_result("Kubuntu 26.04 Desktop", "26.04.1"),
            ]
            with mock.patch.object(tf, "run_checks", return_value=results), \
                 mock.patch.object(tf, "ubuntu_latest_supported_lts_codename", return_value="resolute"), \
                 mock.patch.object(ubf, "download_torrent") as m_dl:
                def fake_download(url, dest):
                    dest.write_bytes(b"torrent bytes")
                m_dl.side_effect = fake_download

                code = ubf.fetch_pending_updates(torrent_dir)

            self.assertEqual(code, 0)
            m_dl.assert_called_once()
            called_url, called_dest = m_dl.call_args[0]
            self.assertEqual(
                called_url,
                "https://releases.ubuntu.com/26.04/ubuntu-26.04.1-desktop-amd64.iso.torrent",
            )
            self.assertEqual(called_dest.name, "ubuntu-26.04.1-desktop-amd64.iso.torrent")
            # The pre-existing Kubuntu file must be untouched, not re-downloaded.
            self.assertEqual(existing.read_bytes(), b"already here")

    def test_download_error_sets_exit_code(self):
        with tempfile.TemporaryDirectory() as d:
            results = [make_result("Ubuntu 26.04 Desktop", "26.04.1")]
            with mock.patch.object(tf, "run_checks", return_value=results), \
                 mock.patch.object(ubf, "download_torrent", side_effect=RuntimeError("boom")):
                code = ubf.fetch_pending_updates(Path(d))
        self.assertEqual(code, 1)

    def test_unresolvable_check_sets_exit_code(self):
        with tempfile.TemporaryDirectory() as d:
            results = [make_result("Kubuntu 26.04 Desktop", "26.04.1")]
            with mock.patch.object(tf, "run_checks", return_value=results), \
                 mock.patch.object(tf, "ubuntu_latest_supported_lts_codename", return_value=None):
                code = ubf.fetch_pending_updates(Path(d))
        self.assertEqual(code, 1)

    def test_dry_run_writes_nothing(self):
        with tempfile.TemporaryDirectory() as d:
            torrent_dir = Path(d)
            results = [make_result("Ubuntu 26.04 Desktop", "26.04.1")]
            with mock.patch.object(tf, "run_checks", return_value=results), \
                 mock.patch.object(ubf, "download_torrent") as m_dl:
                code = ubf.fetch_pending_updates(torrent_dir, dry_run=True)
        self.assertEqual(code, 0)
        m_dl.assert_not_called()
        self.assertEqual(list(torrent_dir.glob("*.torrent")), [])


if __name__ == "__main__":
    unittest.main()
