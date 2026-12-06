#!/usr/bin/env python3
import unittest

from torrent_official_probe import (
    PROJECTS, THIN_PAGE_BYTES, format_report, probe_all, probe_project,
    select_projects, torrent_links,
)


class TorrentLinksTests(unittest.TestCase):
    def test_finds_torrent_and_magnet_and_resolves_relative(self) -> None:
        html = (
            '<a href="/dl/foo-1.0.iso.torrent">t</a>'
            '<a href="magnet:?xt=urn:btih:abc&amp;dn=foo">m</a>'
            '<a href="foo-1.0.iso">iso</a>'
        )
        links = torrent_links(html, "https://example.org/get/")
        self.assertEqual(
            links,
            ["https://example.org/dl/foo-1.0.iso.torrent", "magnet:?xt=urn:btih:abc&dn=foo"],
        )

    def test_ignores_fosstorrents_and_non_http_and_dedups(self) -> None:
        html = (
            '<a href="https://fosstorrents.com/files/x.torrent">f</a>'
            '<a href="https://cdn.fosstorrents.com/x.torrent">f2</a>'
            '<a href="ftp://example.org/x.torrent">ftp</a>'
            '<a href="https://example.org/x.torrent">a</a>'
            "<a href='https://example.org/x.torrent'>b</a>"
        )
        self.assertEqual(torrent_links(html, "https://example.org/"), ["https://example.org/x.torrent"])

    def test_torrent_in_query_string_only_is_not_a_link(self) -> None:
        self.assertEqual(torrent_links('<a href="/page?ref=torrent.html">x</a>', "https://e.org/"), [])

    def test_plain_word_torrent_is_not_a_link(self) -> None:
        self.assertEqual(torrent_links("<p>We do not offer a torrent.</p>", "https://e.org/"), [])


class ProbeTests(unittest.TestCase):
    def test_none_found_and_thin_page_noted(self) -> None:
        res = probe_project("X", ("https://e.org/a",), fetch=lambda u: "<html>tiny</html>")
        self.assertEqual(res.status, "NONE")
        out = "\n".join(format_report([res]))
        self.assertIn("NONE   | X | 1 page(s) checked", out)
        self.assertIn("thin page", out)
        self.assertIn("OK | 1 project(s) | no official torrent links found", out)

    def test_found_lists_link_and_page(self) -> None:
        html = '<a href="/x.iso.torrent">t</a>' + " " * THIN_PAGE_BYTES
        res = probe_project("X", ("https://e.org/a",), fetch=lambda u: html)
        self.assertEqual(res.status, "FOUND")
        out = "\n".join(format_report([res]))
        self.assertIn("FOUND  | X", out)
        self.assertIn("https://e.org/x.iso.torrent  (on https://e.org/a)", out)
        self.assertIn("FOUND | 1 of 1 project(s)", out)

    def test_error_only_when_every_page_fails_and_one_failure_is_not_error(self) -> None:
        def flaky(u: str) -> str:
            if u.endswith("/bad"):
                raise RuntimeError("boom")
            return " " * THIN_PAGE_BYTES

        mixed = probe_project("M", ("https://e.org/bad", "https://e.org/ok"), fetch=flaky)
        self.assertEqual(mixed.status, "NONE")
        self.assertIn("! https://e.org/bad: RuntimeError: boom", "\n".join(format_report([mixed])))
        broken = probe_project("B", ("https://e.org/bad",), fetch=flaky)
        self.assertEqual(broken.status, "ERROR")
        self.assertIn("(1 could not be checked)", "\n".join(format_report([broken])))

    def test_select_projects_filters_case_insensitively(self) -> None:
        self.assertEqual(list(select_projects(["alp", "ZORIN"])), ["Alpine", "Zorin OS"])
        self.assertEqual(select_projects(["nope"]), {})
        self.assertEqual(set(select_projects([])), set(PROJECTS))

    def test_probe_all_keeps_project_order(self) -> None:
        projects = {"A": ("https://e.org/a",), "B": ("https://e.org/b",)}
        results = probe_all(projects, fetch=lambda u: "x")
        self.assertEqual([r.name for r in results], ["A", "B"])

    def test_no_project_targets_fosstorrents(self) -> None:
        for urls in PROJECTS.values():
            for url in urls:
                self.assertNotIn("fosstorrents.com", url)
                self.assertNotIn("sourceforge", url)


if __name__ == "__main__":
    unittest.main()
