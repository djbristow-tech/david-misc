#!/usr/bin/env python3
"""Offline tests for datadisk/mirror.sh.

rsync and findmnt are fakes on PATH: rsync records its arguments (and can be
told to fail), and findmnt prints a chosen "device", which the script compares
with DATA_DEVICE using -ef. Nothing touches the network or /data.
"""
import os
import pathlib
import shutil
import subprocess
import tempfile
import unittest

HERE = pathlib.Path(__file__).resolve().parent
MIRROR = HERE / "datadisk" / "mirror.sh"


class MirrorTest(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.root = self.tmp / "mirrors"
        self.root.mkdir()
        self.device = self.tmp / "sde"          # stands in for /dev/sde
        self.device.write_text("")
        self.calls = self.tmp / "calls"
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        self.write("rsync", f"""#!/bin/sh
echo "$*" >> "{self.calls}"
case "$*" in *"$FAIL_SOURCE"*) [ -n "$FAIL_SOURCE" ] && exit 23;; esac
exit 0
""")
        self.mount_device(self.device)

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def write(self, name, text):
        p = self.bin / name
        p.write_text(text)
        p.chmod(0o755)

    def mount_device(self, device):
        """What findmnt reports as mounted at /data ("" = nothing)."""
        self.write("findmnt", f"#!/bin/sh\n[ -n '{device}' ] && echo '{device}'\n")

    def run_mirror(self, *args, **env):
        full_env = {**os.environ, "PATH": f"{self.bin}:{os.environ['PATH']}",
                    "MIRROR_ROOT": str(self.root), "DATA_DEVICE": str(self.device),
                    "FAIL_SOURCE": "", **env}
        proc = subprocess.run([str(MIRROR), *args], env=full_env, capture_output=True,
                              text=True, timeout=30)
        calls = self.calls.read_text().splitlines() if self.calls.exists() else []
        return proc.returncode, proc.stdout, proc.stderr, calls

    def test_each_mirror_runs_its_source_with_delete_into_its_folder(self):
        expected = {
            "alpha": "-avP --delete ftp.funet.fi::ftp/pub/mirrors/alpha.gnu.org/gnu/",
            "cpan": "-avP --delete ftp.funet.fi::CPAN",
            "cran": "-avzP --exclude=/bin/ --delete cran.r-project.org::CRAN",
            "ctan": "-avP --delete mirrors.rit.edu::CTAN/",
            "gnu": "-avP --delete ftp.funet.fi::ftp/pub/mirrors/ftp.gnu.org/pub/gnu/",
            "if-archive": "-avP --delete rsync://rsync.ifarchive.org/if-archive/",
            "internet-drafts": "-avzP --delete rsync.ietf.org::internet-drafts",
            "netlib": "-avP --chmod=Du+rwx --delete netlib.org::netlib",
            "rfc": "-avzP --delete ftp.rfc-editor.org::rfc-ed-all",
            "rtfm": "-avP --delete ftp.funet.fi::ftp/pub/mirrors/rtfm.mit.edu/pub/",
        }
        for name, args in expected.items():
            with self.subTest(name=name):
                self.calls.unlink(missing_ok=True)
                rc, _, _, calls = self.run_mirror(name)
                self.assertEqual(rc, 0)
                self.assertEqual(calls, [f"{args} {self.root}/{name}"])
        _, out, _, _ = self.run_mirror("--list")
        self.assertEqual(sorted(line.split()[0] for line in out.splitlines()), sorted(expected))

    def test_every_source_has_P(self):
        _, out, _, _ = self.run_mirror("--list")
        for line in out.splitlines():
            self.assertRegex(line.split()[1], r"^-[a-z]*P[a-z]*$", line)

    def test_several_names_run_in_turn_and_a_failure_stops_the_batch(self):
        rc, out, err, calls = self.run_mirror("rfc", "netlib", "rtfm", "cpan", FAIL_SOURCE="netlib.org")
        self.assertEqual(rc, 1)
        self.assertEqual([c.split()[-1] for c in calls],
                         [f"{self.root}/rfc", f"{self.root}/netlib"])
        self.assertIn("=== netlib", out)
        self.assertNotIn("=== rtfm", out)
        self.assertIn("netlib failed (rsync exit 23); stopping", err)
        self.assertIn("not run: rtfm cpan", err)

    def test_failure_of_the_last_mirror_lists_nothing_not_run(self):
        rc, _, err, calls = self.run_mirror("rfc", "netlib", FAIL_SOURCE="netlib.org")
        self.assertEqual((rc, len(calls)), (1, 2))
        self.assertIn("netlib failed (rsync exit 23); stopping", err)
        self.assertNotIn("not run", err)

    def test_refuses_when_data_is_not_the_data_disk(self):
        other = self.tmp / "sda"
        other.write_text("")
        for device in ("", other):
            with self.subTest(device=str(device)):
                self.mount_device(device)
                rc, _, err, calls = self.run_mirror("gnu")
                self.assertEqual(rc, 1)
                self.assertIn("is not the data disk", err)
                self.assertEqual(calls, [])

    def test_device_rechecked_before_each_mirror(self):
        # The data disk for the first check, a different device after that:
        # only the first mirror runs and the batch stops with 1.
        other = self.tmp / "sda"
        other.write_text("")
        count = self.tmp / "findmnt-count"
        self.write("findmnt", f"""#!/bin/sh
n=$(cat "{count}" 2>/dev/null || echo 0); n=$((n + 1)); echo $n > "{count}"
if [ $n -eq 1 ]; then echo '{self.device}'; else echo '{other}'; fi
""")
        rc, out, err, calls = self.run_mirror("rfc", "netlib", "rtfm")
        self.assertEqual(rc, 1)
        self.assertEqual(calls, [f"-avzP --delete ftp.rfc-editor.org::rfc-ed-all {self.root}/rfc"])
        self.assertIn("not mirroring netlib or anything after it", err)
        self.assertNotIn("=== rtfm", out)
        self.assertEqual(count.read_text().strip(), "2")

    def test_refuses_when_mirror_root_is_missing(self):
        rc, _, err, calls = self.run_mirror("gnu", MIRROR_ROOT=str(self.tmp / "nope"))
        self.assertEqual(rc, 1)
        self.assertEqual(calls, [])

    def test_no_arguments_lists_the_mirrors(self):
        rc, out, _, calls = self.run_mirror()
        self.assertEqual(rc, 0)
        self.assertEqual(out, self.run_mirror("--list")[1])
        self.assertIn(f"gnu              -avP ftp.funet.fi::ftp/pub/mirrors/ftp.gnu.org/pub/gnu/ -> {self.root}/gnu", out)
        self.assertEqual(calls, [])

    def test_all_runs_every_mirror_alphabetically(self):
        rc, out, _, calls = self.run_mirror("--all")
        self.assertEqual(rc, 0)
        names = [c.split()[-1].rsplit("/", 1)[1] for c in calls]
        self.assertEqual(names, sorted(names))
        self.assertEqual(len(names), 10)

    def test_all_stops_at_the_first_failure(self):
        rc, out, err, calls = self.run_mirror("--all", FAIL_SOURCE="CPAN")
        self.assertEqual(rc, 1)
        self.assertEqual([c.split()[-1].rsplit("/", 1)[1] for c in calls], ["alpha", "cpan"])
        self.assertIn("not run: cran ctan gnu if-archive internet-drafts netlib rfc rtfm", err)
        rc, _, err, calls = self.run_mirror("--all", "gnu")
        self.assertEqual(rc, 2)
        self.assertIn("--all takes no names", err)

    def test_unknown_name_runs_nothing(self):
        rc, _, err, calls = self.run_mirror("gnu", "nonesuch")
        self.assertEqual(rc, 2)
        self.assertIn("unknown mirror 'nonesuch'", err)
        self.assertIn("mirrors: alpha", err)
        self.assertEqual(calls, [])

    def test_destination_does_not_depend_on_cwd(self):
        proc = subprocess.run(
            [str(MIRROR), "rfc"], cwd=self.tmp, capture_output=True, text=True, timeout=30,
            env={**os.environ, "PATH": f"{self.bin}:{os.environ['PATH']}",
                 "MIRROR_ROOT": str(self.root), "DATA_DEVICE": str(self.device), "FAIL_SOURCE": ""})
        self.assertEqual(proc.returncode, 0)
        self.assertTrue(self.calls.read_text().strip().endswith(f"{self.root}/rfc"))


if __name__ == "__main__":
    unittest.main()
