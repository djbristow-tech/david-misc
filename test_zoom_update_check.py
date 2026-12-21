#!/usr/bin/env python3
"""Offline tests for laptop/zoom-update-check.sh.

curl, dpkg-query and gdbus are fakes on PATH: curl prints the redirect target
the test chooses (or fails), dpkg-query reports a chosen package status, and
gdbus records its arguments (or fails, like a session with no desktop). The
real dpkg does the version comparison, as it does on the laptop.
"""
import os
import pathlib
import shutil
import subprocess
import tempfile
import unittest

HERE = pathlib.Path(__file__).resolve().parent
SCRIPT = HERE / "laptop" / "zoom-update-check.sh"
CDN = "https://cdn.zoom.us/prod/{}/zoom_amd64.deb"


@unittest.skipUnless(shutil.which("dpkg"), "needs dpkg for --compare-versions")
class ZoomUpdateCheckTest(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        self.notes = self.tmp / "gdbus-calls"
        self.curl_args = self.tmp / "curl-args"
        self.write("curl", f"""#!/bin/sh
echo "$*" > "{self.curl_args}"
[ -n "$FAKE_URL" ] || exit 6
printf '%s' "$FAKE_URL"
""")
        self.write("dpkg-query", """#!/bin/sh
[ -n "$FAKE_STATUS" ] || exit 1
printf '%s' "$FAKE_STATUS"
""")
        self.write("gdbus", f"""#!/bin/sh
printf '%s\\n' "$@" >> "{self.notes}"
exit "${{FAKE_GDBUS_RC:-0}}"
""")

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def write(self, name, text):
        p = self.bin / name
        p.write_text(text)
        p.chmod(0o755)

    def run_check(self, *args, installed="7.2.5.6661", latest="7.2.5.6661", url=None, **env):
        full_env = {**os.environ, "PATH": f"{self.bin}:{os.environ['PATH']}",
                    "FAKE_STATUS": f"installed {installed}" if installed else "",
                    "FAKE_URL": url if url is not None else CDN.format(latest), **env}
        proc = subprocess.run([str(SCRIPT), *args], env=full_env, capture_output=True,
                              text=True, timeout=30)
        notes = self.notes.read_text().splitlines() if self.notes.exists() else []
        return proc.returncode, proc.stdout, proc.stderr, notes

    def test_up_to_date(self):
        rc, out, err, notes = self.run_check("--notify")
        self.assertEqual((rc, out, err, notes),
                         (0, "OK: no newer Zoom release (installed 7.2.5.6661)\n", "", []))

    def test_installed_ahead_of_the_public_download_is_ok(self):
        rc, out, _, _ = self.run_check(installed="7.3.0.100", latest="7.2.5.6661")
        self.assertEqual((rc, out), (0, "OK: no newer Zoom release (installed 7.3.0.100)\n"))

    def test_state_is_read_without_the_selection(self):
        # ${db:Status-Status} is "installed" whether or not the package is held;
        # ${Status} would read "hold ok installed" and the check would skip it.
        self.write("dpkg-query", f"""#!/bin/sh
echo "$*" > "{self.tmp}/dpkg-query-args"
printf 'installed 7.2.5.6661'
""")
        rc, out, _, _ = self.run_check(latest="7.2.6.1234")
        self.assertTrue(out.startswith("NEW: zoom 7.2.6.1234 "), out)
        self.assertIn("${db:Status-Status} ${Version}", (self.tmp / "dpkg-query-args").read_text())

    def test_newer_release_is_reported(self):
        rc, out, _, notes = self.run_check(latest="7.2.6.1234")
        self.assertEqual(rc, 0)
        self.assertEqual(out, f"NEW: zoom 7.2.6.1234 (installed 7.2.5.6661): {CDN.format('7.2.6.1234')}\n")
        self.assertEqual(notes, [])   # no --notify, no notification

    def test_versions_compare_numerically_not_as_text(self):
        # 7.10 > 7.9 for dpkg; a string compare would say otherwise.
        rc, out, _, _ = self.run_check(installed="7.9.9.9999", latest="7.10.0.100")
        self.assertEqual(rc, 0)
        self.assertTrue(out.startswith("NEW: zoom 7.10.0.100 "), out)
        rc, out, _, _ = self.run_check(installed="7.10.0.100", latest="7.9.9.9999")
        self.assertEqual(out, "OK: no newer Zoom release (installed 7.10.0.100)\n")

    def test_notify_sends_one_desktop_notification(self):
        rc, _, err, notes = self.run_check("--notify", latest="7.2.6.1234")
        self.assertEqual((rc, err), (0, ""))
        self.assertIn("org.freedesktop.Notifications.Notify", notes)
        self.assertIn("'Zoom update available'", notes)
        body = next(n for n in notes if n.startswith("'Zoom 7.2.6.1234 is out"))
        self.assertIn("installed: 7.2.5.6661", body)
        self.assertIn(CDN.format("7.2.6.1234"), body)

    def test_notification_failure_is_reported_but_not_fatal(self):
        rc, out, err, _ = self.run_check("--notify", latest="7.2.6.1234", FAKE_GDBUS_RC="1")
        self.assertEqual(rc, 0)
        self.assertTrue(out.startswith("NEW: "))
        self.assertIn("couldn't show a desktop notification", err)

    def test_only_https_head_requests_are_made(self):
        self.run_check()
        args = self.curl_args.read_text()
        self.assertIn("-fsSIL", args)
        self.assertIn("--proto =https --proto-redir =https", args)
        self.assertIn("https://zoom.us/client/latest/zoom_amd64.deb", args)

    def test_errors(self):
        cases = {
            "not installed": (dict(installed=""), "zoom is not installed"),
            "removed, config files left": (dict(FAKE_STATUS="config-files 7.2.5.6661"),
                                           "zoom is not installed"),
            "network down": (dict(url=""), "couldn't reach"),
            "link changed": (dict(url="https://zoom.us/download?os=linux"), "unexpected download URL"),
            "wrong host": (dict(url="https://cdn.example.com/prod/7.2.6.1234/zoom_amd64.deb"),
                           "unexpected download URL"),
            "look-alike host": (dict(url="https://cdn.zoom.us.example.com/prod/7.2.6.1234/zoom_amd64.deb"),
                                "unexpected download URL"),
            "plain http": (dict(url="http://cdn.zoom.us/prod/7.2.6.1234/zoom_amd64.deb"),
                           "unexpected download URL"),
        }
        for name, (kw, msg) in cases.items():
            with self.subTest(name):
                rc, out, err, notes = self.run_check("--notify", **kw)
                self.assertEqual((rc, out, notes), (1, "", []))
                self.assertIn(msg, err)

    def test_usage(self):
        for args in (("--bogus",), ("--notify", "extra")):
            with self.subTest(args=args):
                rc, _, err, _ = self.run_check(*args)
                self.assertEqual(rc, 2)
                self.assertIn("usage:", err)


if __name__ == "__main__":
    unittest.main()
