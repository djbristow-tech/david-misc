#!/usr/bin/env python3
"""Offline tests for datadisk/mirror.sh.

rsync and findmnt are fakes on PATH: rsync records its arguments (and can be
told to fail), and findmnt prints a chosen "device", which the script compares
with DATA_DEVICE using -ef. Nothing touches the network or /data.
"""
import fcntl
import os
import pathlib
import shutil
import subprocess
import time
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
        self.state = self.tmp / "state" / "pending"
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
                    "MIRROR_STATE": str(self.state), "FAIL_SOURCE": "", **env}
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
            "netlib": "-avP --chmod=D755 --delete netlib.org::netlib",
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
        # Each mirror is checked twice, before its folder is locked and right
        # before rsync. The data disk for the first good_checks checks, a
        # different device after that: the batch stops there with 1.
        other = self.tmp / "sda"
        other.write_text("")
        count = self.tmp / "findmnt-count"
        rfc = f"-avzP --delete ftp.rfc-editor.org::rfc-ed-all {self.root}/rfc"
        for good_checks, stopped_at, expected in ((1, "rfc", []), (2, "netlib", [rfc]),
                                                  (3, "netlib", [rfc])):
            with self.subTest(good_checks=good_checks):
                count.unlink(missing_ok=True)
                self.calls.unlink(missing_ok=True)
                self.write("findmnt", f"""#!/bin/sh
n=$(cat "{count}" 2>/dev/null || echo 0); n=$((n + 1)); echo $n > "{count}"
if [ $n -le {good_checks} ]; then echo '{self.device}'; else echo '{other}'; fi
""")
                rc, out, err, calls = self.run_mirror("rfc", "netlib", "rtfm")
                self.assertEqual((rc, calls), (1, expected))
                self.assertIn(f"not mirroring {stopped_at} or anything after it", err)
                self.assertNotIn("=== rtfm", out)
                self.assertEqual(count.read_text().strip(), str(good_checks + 1))

    def test_refuses_when_mirror_root_is_missing(self):
        rc, _, err, calls = self.run_mirror("gnu", MIRROR_ROOT=str(self.tmp / "nope"))
        self.assertEqual(rc, 1)
        self.assertEqual(calls, [])

    def test_help(self):
        self.mount_device("")       # works without the data disk
        for arg in ("--help", "-h"):
            rc, out, err, calls = self.run_mirror(arg)
            self.assertEqual((rc, err, calls), (0, "", []), arg)
            for text in ("<name>...", "--all", "--resume", "--list", "--help", "netlib"):
                self.assertIn(text, out)
        self.assertFalse(self.state.parent.exists())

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
                 "MIRROR_ROOT": str(self.root), "DATA_DEVICE": str(self.device),
                 "MIRROR_STATE": str(self.state), "FAIL_SOURCE": ""})
        self.assertEqual(proc.returncode, 0)
        self.assertTrue(self.calls.read_text().strip().endswith(f"{self.root}/rfc"))

    def names_run(self, calls):
        return [c.split()[-1].rsplit("/", 1)[1] for c in calls]

    def test_resume_runs_the_failed_mirror_and_those_after_it(self):
        rc, _, err, _ = self.run_mirror("--all", FAIL_SOURCE="ftp.gnu.org")
        self.assertEqual(rc, 1)
        self.assertIn("to continue: mirror.sh --resume", err)
        self.calls.unlink()
        rc, out, _, calls = self.run_mirror("--resume")
        self.assertEqual(rc, 0)
        self.assertEqual(self.names_run(calls),
                         ["gnu", "if-archive", "internet-drafts", "netlib", "rfc", "rtfm"])
        self.assertIn("resuming: gnu if-archive", out)
        self.calls.unlink()
        rc, out, _, calls = self.run_mirror("--resume")
        self.assertEqual((rc, calls), (0, []))
        self.assertIn("nothing to resume", out)

    def test_resume_that_fails_again_keeps_the_rest(self):
        self.run_mirror("gnu", "netlib", "rfc", FAIL_SOURCE="ftp.gnu.org")
        self.run_mirror("--resume", FAIL_SOURCE="netlib.org")
        self.assertEqual(self.state.read_text().split(), ["netlib", "rfc"])

    def test_a_named_run_only_takes_its_own_mirrors_off_the_list(self):
        self.run_mirror("gnu", "netlib", "rfc", FAIL_SOURCE="ftp.gnu.org")
        self.run_mirror("netlib")
        self.assertEqual(self.state.read_text().split(), ["gnu", "rfc"])

    def test_resume_after_the_batch_is_killed(self):
        # The fake rsync kills the script that started it, as a reboot would.
        self.write("rsync", "#!/bin/sh\nkill -9 $PPID\n")
        self.run_mirror("netlib", "rfc")
        self.assertEqual(self.state.read_text().split(), ["netlib", "rfc"])

    def test_list_failed_disk_check_and_unknown_names(self):
        self.run_mirror("--list")
        self.run_mirror("nonesuch")
        self.assertFalse(self.state.exists())
        self.mount_device("")
        self.run_mirror("rfc")
        self.assertEqual(self.state.read_text().split(), ["rfc"])
        self.mount_device(self.device)
        self.state.write_text("rfc\nretired-mirror\n")
        rc, _, _, calls = self.run_mirror("--resume")
        self.assertEqual((rc, self.names_run(calls)), (0, ["rfc"]))

    def test_resume_refuses_while_another_run_is_active(self):
        self.run_mirror("gnu", FAIL_SOURCE="ftp.gnu.org")
        self.calls.unlink()
        with open(f"{self.state}.running", "w") as running:
            fcntl.flock(running, fcntl.LOCK_SH)
            rc, _, err, calls = self.run_mirror("--resume")
            self.assertEqual((rc, calls), (1, []))
            self.assertIn("another mirror.sh is still running", err)
            self.assertEqual(self.run_mirror("rfc")[0], 0)   # named runs may overlap

    def test_resume_takes_no_names(self):
        rc, _, err, calls = self.run_mirror("--resume", "gnu")
        self.assertEqual((rc, calls), (2, []))
        self.assertIn("--resume takes no names", err)

    def overlap(self, second_state, before_release=lambda: None):
        """Start a gnu run, then another while the first one's rsync is held
        open. The first rsync succeeds and any later one fails. Returns the
        exit codes and the number of rsyncs."""
        release = self.tmp / "release"
        self.write("rsync", f"""#!/bin/sh
echo "$@" >> {self.calls}
[ -e {release} ] && exit 12
while [ ! -e {release} ]; do sleep 0.02; done
""")
        env = {**os.environ, "PATH": f"{self.bin}:{os.environ['PATH']}",
               "MIRROR_ROOT": str(self.root), "DATA_DEVICE": str(self.device)}
        outs = [self.tmp / "out1", self.tmp / "out2"]
        runs = []

        def start(out, state):
            with open(out, "w") as stream:
                runs.append(subprocess.Popen([str(MIRROR), "gnu"], stdout=stream,
                                             env={**env, "MIRROR_STATE": str(state)},
                                             stderr=subprocess.STDOUT))

        def wait_until(condition):
            deadline = time.monotonic() + 10
            while not condition():
                self.assertLess(time.monotonic(), deadline, "timed out")
                time.sleep(0.02)

        try:
            start(outs[0], self.state)
            wait_until(self.calls.exists)
            start(outs[1], second_state)
            wait_until(lambda: "another run is updating gnu" in outs[1].read_text())
            self.assertEqual(len(self.calls.read_text().splitlines()), 1)
            before_release()
        finally:
            release.touch()
            codes = [run.wait(timeout=10) for run in runs]
        return codes, len(self.calls.read_text().splitlines())

    def test_two_runs_of_the_same_mirror_take_turns(self):
        self.assertEqual(self.overlap(self.state), ([0, 1], 2))
        self.assertEqual(self.state.read_text().split(), ["gnu"])

    def test_runs_with_different_state_files_take_turns_too(self):
        other = self.tmp / "other" / "pending"
        self.assertEqual(self.overlap(other), ([0, 1], 2))
        self.assertEqual(self.state.read_text(), "")
        self.assertEqual(other.read_text().split(), ["gnu"])

    def test_disk_is_checked_again_after_waiting(self):
        self.assertEqual(self.overlap(self.state, lambda: self.mount_device("")), ([0, 1], 1))
        self.assertEqual(self.state.read_text().split(), ["gnu"])

    def test_folder_replaced_while_waiting(self):
        def replace():
            (self.root / "gnu").rename(self.root / "gnu-old")
            (self.root / "gnu").mkdir()

        self.assertEqual(self.overlap(self.state, replace), ([0, 1], 1))
        self.assertIn("was replaced while locking it", (self.tmp / "out2").read_text())
        self.assertEqual(self.state.read_text().split(), ["gnu"])

    @unittest.skipIf(os.geteuid() == 0, "root can read anything")
    def test_unreadable_list_is_an_error_and_is_left_alone(self):
        self.run_mirror("gnu", "rfc", FAIL_SOURCE="ftp.gnu.org")
        self.calls.unlink()
        self.state.chmod(0)
        for arg in ("--resume", "netlib"):
            rc, out, err, calls = self.run_mirror(arg)
            self.assertEqual((rc, calls), (1, []), arg)
            self.assertNotIn("nothing to resume", out)
            self.assertIn(str(self.state), err)
        self.state.chmod(0o600)
        self.assertEqual(self.state.read_text().split(), ["gnu", "rfc"])

    @unittest.skipIf(os.geteuid() == 0, "root can write anywhere")
    def test_failure_to_take_a_mirror_off_the_list(self):
        self.write("rsync", f"#!/bin/sh\nchmod 500 {self.state.parent}\n")
        try:
            rc, _, err, _ = self.run_mirror("rfc")
        finally:
            self.state.parent.chmod(0o700)
        self.assertEqual(rc, 1)
        self.assertIn("rfc succeeded but is still in", err)
        self.assertEqual(self.state.read_text().split(), ["rfc"])

    def test_no_transfer_without_the_locks(self):
        (self.tmp / "file").write_text("")
        rc, _, _, calls = self.run_mirror("rfc", MIRROR_STATE=str(self.tmp / "file" / "pending"))
        self.assertEqual((rc, calls), (1, []))
        for lock in ("running", "lock"):
            blocked = pathlib.Path(f"{self.state}.{lock}")
            blocked.mkdir(parents=True)     # can't be opened for writing
            rc, _, _, calls = self.run_mirror("rfc")
            self.assertEqual((rc, calls), (1, []), lock)
            blocked.rmdir()
        (self.root / "rfc").write_text("")      # the destination can't be a folder
        rc, _, err, calls = self.run_mirror("rfc")
        self.assertEqual((rc, calls), (1, []))
        self.assertIn(f"can't open {self.root}/rfc", err)

    def test_relative_state_path(self):
        state = os.path.relpath(self.state)
        self.run_mirror("gnu", FAIL_SOURCE="ftp.gnu.org", MIRROR_STATE=state)
        self.assertEqual(self.state.read_text().split(), ["gnu"])
        self.assertEqual(self.run_mirror("--resume", MIRROR_STATE=state)[0], 0)
        self.assertEqual(self.state.read_text(), "")


if __name__ == "__main__":
    unittest.main()
