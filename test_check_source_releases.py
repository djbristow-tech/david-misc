#!/usr/bin/env python3
"""Offline tests for datadisk/check-source-releases.sh and update.sh's hook for it.

The checker runs against a fake /data/source tree (SOURCE_ROOT) with a PATH of
fakes: curl serves canned listings from a fixtures folder (a missing fixture
fails like a 404), rsync prints canned dry-run output, and the toolchain
commands (ldd, gcc, ld, ...) report chosen versions. Real coreutils are
symlinked in so nothing from the real machine leaks into the results.
"""
import io
import os
import pathlib
import re
import shutil
import subprocess
import tarfile
import tempfile
import textwrap
import unittest

HERE = pathlib.Path(__file__).resolve().parent
CHECKER = HERE / "datadisk" / "check-source-releases.sh"
UPDATE_SH = HERE / "update.sh"
GNU = "https://ftp.gnu.org/gnu"

# Real tools the checker needs (bash itself comes from the shebang).
REAL_TOOLS = ["sort", "sed", "grep", "find", "awk", "head", "tail", "tr", "wc",
              "paste", "basename", "python3", "timeout", "cat", "printf", "env",
              "tar", "xz", "gzip"]


def listing(*names):
    """An HTML directory listing with one href per name."""
    return "".join(f'<a href="{n}">{n}</a>\n' for n in names)


class CheckerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.src = self.tmp / "source"
        self.src.mkdir()
        self.fixtures = self.tmp / "fixtures"
        self.fixtures.mkdir()
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        for tool in REAL_TOOLS:
            path = shutil.which(tool)
            if path:
                (self.bin / tool).symlink_to(path)
        self.script("curl", f"""
            #!/bin/sh
            for a; do url=$a; done
            f="{self.fixtures}/$(printf '%s' "$url" | tr -c 'A-Za-z0-9' _)"
            [ -f "$f" ] || {{ echo "curl: (22) 404 $url" >&2; exit 22; }}
            cat "$f"
            """)
        self.rsync_out = self.tmp / "rsync.out"
        self.rsync_out.write_text("")
        self.script("rsync", f"""
            #!/bin/sh
            cat "{self.rsync_out}"
            """)
        # By default nothing is installed and the kernel isn't WSL.
        self.script("uname", "#!/bin/sh\necho 6.1.0-generic\n")
        self.bash_version = None  # (series, patch) reported by `bash -c`

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def script(self, name, body):
        path = self.bin / name
        path.write_text(textwrap.dedent(body).lstrip())
        path.chmod(0o755)

    def tool(self, name, first_line):
        """A fake <name> whose --version (or -V / -dumpfullversion) prints first_line."""
        self.script(name, f"#!/bin/sh\necho '{first_line}'\n")

    def fixture(self, url, text):
        (self.fixtures / re.sub(r"[^A-Za-z0-9]", "_", url)).write_text(text)

    def keep(self, pkg, *files):
        d = self.src / pkg
        d.mkdir(exist_ok=True)
        for f in files:
            (d / f).parent.mkdir(parents=True, exist_ok=True)
            (d / f).write_text("")

    def keep_tarball(self, pkg, name, members):
        """A real tarball /data/source/<pkg>/<name> holding {path: text}."""
        d = self.src / pkg
        d.mkdir(exist_ok=True)
        mode = "w:xz" if name.endswith(".xz") else "w:gz"
        with tarfile.open(d / name, mode) as tar:
            for path, text in members.items():
                data = text.encode()
                info = tarfile.TarInfo(path)
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))

    def run_checker(self, **env):
        if self.bash_version:
            series, patch = self.bash_version
            self.script("bash", f"""
                #!/bin/sh
                case "$2" in *'BASH_VERSINFO[2]'*) echo "{series} {patch}";; *) echo "{series}";; esac
                """)
        full_env = {"PATH": str(self.bin), "SOURCE_ROOT": str(self.src),
                    "TUHS_MIRROR": str(self.tmp / "tuhs"),
                    "GCC_BINS": "gcc", "LD_BINS": "ld", **env}
        proc = subprocess.run([str(CHECKER)], env=full_env, capture_output=True,
                              text=True, timeout=60)
        return proc.returncode, proc.stdout, proc.stderr


class UpstreamTests(CheckerTest):
    def test_current_and_new_gnu_releases(self):
        self.keep("gawk", "gawk-5.4.2.tar.xz")
        self.fixture(f"{GNU}/gawk/", listing("gawk-5.3.2.tar.xz", "gawk-5.4.2.tar.xz"))
        self.keep("make", "make-4.4.tar.gz")
        self.fixture(f"{GNU}/make/", listing("make-4.4.tar.gz", "make-4.4.1.tar.gz"))
        rc, out, _ = self.run_checker()
        self.assertEqual(rc, 0)
        self.assertIn("gawk 5.4.2 is current", out)
        self.assertIn("NEW: make 4.4.1 (have 4.4)", out)

    def test_version_sort_is_numeric(self):
        # 3.8 must not sort above 3.8.2, nor 16.2.0 above 16.10.0.
        self.keep("bison", "bison-3.8.2.tar.xz")
        self.fixture(f"{GNU}/bison/", listing("bison-3.8.tar.xz", "bison-3.8.2.tar.xz"))
        self.keep("gcc", "gcc-16.2.0.tar.xz")
        self.fixture(f"{GNU}/gcc/", listing("gcc-16.2.0/", "gcc-16.10.0/", "gcc-9.5.0/"))
        _, out, _ = self.run_checker()
        self.assertIn("bison 3.8.2 is current", out)
        self.assertIn("NEW: gcc 16.10.0 (have 16.2.0)", out)

    def test_prereleases_are_ignored(self):
        self.keep("bash", "bash-5.3.tar.gz", "bash-5.3-patches/bash53-001")
        self.fixture(f"{GNU}/bash/", listing("bash-5.3.tar.gz", "bash-5.4-rc1.tar.gz",
                                             "bash-5.4-beta.tar.gz", "bash-doc-5.3.tar.gz"))
        self.fixture(f"{GNU}/bash/bash-5.3-patches/", listing("bash53-001", "bash53-001.sig"))
        _, out, _ = self.run_checker()
        self.assertIn("bash 5.3 is current", out)
        self.assertIn("bash 5.3 patches current (through 001)", out)

    def test_new_bash_patch(self):
        self.keep("bash", "bash-5.3.tar.gz", "bash-5.3-patches/bash53-009")
        self.fixture(f"{GNU}/bash/", listing("bash-5.3.tar.gz"))
        self.fixture(f"{GNU}/bash/bash-5.3-patches/", listing("bash53-009", "bash53-010"))
        _, out, _ = self.run_checker()
        self.assertIn("NEW: bash 5.3 patch 010 (have 009)", out)

    def test_github_and_other_listing_rules(self):
        self.keep("flex", "flex-2.6.4.tar.gz")
        self.fixture("https://api.github.com/repos/westes/flex/releases/latest",
                     '{"tag_name": "v2.7.24", "prerelease": false}')
        self.keep("wsl-kernel", "linux-msft-wsl-6.18.68.2.tar.gz")
        self.fixture("https://api.github.com/repos/microsoft/WSL2-Linux-Kernel/releases/latest",
                     '{"tag_name": "linux-msft-wsl-6.18.68.2"}')
        self.keep("byacc", "byacc-20230201.tgz", "byacc-20230201.tgz.asc")
        self.fixture("https://invisible-island.net/archives/byacc/",
                     listing("byacc-20230201.tgz", "byacc-20260126.tgz", "byacc.tar.gz"))
        _, out, _ = self.run_checker()
        self.assertIn("NEW: flex 2.7.24 (have 2.6.4)", out)
        self.assertIn("wsl-kernel 6.18.68.2 is current", out)
        self.assertIn("NEW: byacc 20260126 (have 20230201)", out)

    def test_tuhs_rule(self):
        self.keep("4.3bsd", "FORMAT", "src.tar.gz", "src/kept-unpacked.c")
        _, out, _ = self.run_checker()
        self.assertIn("4.3bsd is current", out)
        self.rsync_out.write_text(">f.st...... FORMAT\n*deleting   old.lst\n")
        _, out, _ = self.run_checker()
        self.assertIn("NEW: 4.3bsd: 2 file(s) differ", out)
        self.assertIn("FORMAT old.lst", out)

    def test_unknown_folder_is_noted(self):
        self.keep("mystery", "mystery-1.0.tar.gz")
        rc, out, _ = self.run_checker()
        self.assertEqual(rc, 0)
        self.assertIn("NOTE: mystery: no release rule", out)

    def test_fetch_failure_exits_1(self):
        self.keep("gdb", "gdb-18.1.tar.xz")  # no fixture: curl fails
        rc, out, err = self.run_checker()
        self.assertEqual(rc, 1)
        self.assertIn("ERROR: gdb: cannot fetch", err)
        self.assertNotIn("gdb 18.1", out)

    def test_github_and_tuhs_failures_exit_1(self):
        self.keep("flex", "flex-2.7.24.tar.gz")  # no fixture: the API call fails
        rc, _, err = self.run_checker()
        self.assertEqual(rc, 1)
        self.assertIn("ERROR: flex: cannot fetch the latest westes/flex release", err)
        shutil.rmtree(self.src / "flex")
        self.keep("4.3bsd", "FORMAT")
        self.script("rsync", "#!/bin/sh\necho '@ERROR: Unknown module' >&2\nexit 5\n")
        rc, _, err = self.run_checker()
        self.assertEqual(rc, 1)
        self.assertIn("ERROR: 4.3bsd: cannot compare", err)

    def test_missing_source_root_is_skipped(self):
        rc, out, _ = self.run_checker(SOURCE_ROOT=str(self.tmp / "nope"))
        self.assertEqual(rc, 0)
        self.assertIn("skipped:", out)


class InstalledTests(CheckerTest):
    def setUp(self):
        super().setUp()
        self.fixture(f"{GNU}/binutils/", listing("binutils-2.47.tar.xz"))
        self.fixture(f"{GNU}/gcc/", listing("gcc-16.2.0/"))
        self.fixture(f"{GNU}/glibc/", listing("glibc-2.44.tar.xz"))

    def test_installed_versions_must_be_kept(self):
        self.keep("glibc", "glibc-2.44.tar.xz")
        self.tool("ldd", "ldd (Ubuntu GLIBC 2.43-2ubuntu2.8) 2.43")
        self.keep("gcc", "gcc-15.2.0.tar.xz", "gcc-16.2.0.tar.xz")
        self.tool("gcc", "15.2.0")
        _, out, _ = self.run_checker()
        self.assertIn("MISSING: glibc 2.43 (ldd) has no tarball", out)
        self.assertNotIn("MISSING: gcc", out)
        self.assertIn("installed versions kept: gcc 15.2.0", out)

    def test_trailing_zero_and_release_build_date(self):
        # The system ld says 2.46 for binutils-2.46.0. Linuxbrew's ld, built
        # from the 2.47 release, says 2.47.20260726: the BFD_VERSION_DATE in
        # that release tarball, so it counts as kept.
        self.keep("binutils", "binutils-2.46.0.tar.xz")
        self.keep_tarball("binutils", "binutils-2.47.tar.xz", {
            "binutils-2.47/README": "binutils\n",
            "binutils-2.47/bfd/version.h": "#define BFD_VERSION_DATE 20260726\n"})
        self.tool("ld", "GNU ld (GNU Binutils) 2.47.20260726")
        self.tool("sysld", "GNU ld (GNU Binutils for Ubuntu) 2.46")
        _, out, _ = self.run_checker(LD_BINS=f"ld {self.bin}/sysld")
        self.assertNotIn("MISSING", out)
        self.assertIn("binutils 2.46, binutils 2.47.20260726", out)

    def test_snapshot_build_is_not_the_release(self):
        # A branch snapshot dated after the release is different source.
        self.keep_tarball("binutils", "binutils-2.47.tar.xz", {
            "binutils-2.47/bfd/version.h": "#define BFD_VERSION_DATE 20260726\n"})
        self.tool("ld", "GNU ld (GNU Binutils) 2.47.20261115")
        _, out, _ = self.run_checker()
        self.assertIn("MISSING: binutils 2.47.20261115", out)
        self.assertIn("reports date 20260726, not 20261115", out)

    def test_build_date_comes_from_the_tarball_not_a_tree(self):
        # An unpacked tree with the matching date doesn't vouch for an archive
        # that says otherwise (or has no date file at all).
        self.keep_tarball("binutils", "binutils-2.47.tar.xz", {
            "binutils-2.47/bfd/version.h": "#define BFD_VERSION_DATE 20260101\n"})
        tree = self.src / "binutils/binutils-2.47/bfd"
        tree.mkdir(parents=True)
        (tree / "version.h").write_text("#define BFD_VERSION_DATE 20260726\n")
        self.tool("ld", "GNU ld (GNU Binutils) 2.47.20260726")
        _, out, _ = self.run_checker()
        self.assertIn("reports date 20260101, not 20260726", out)
        self.keep_tarball("binutils", "binutils-2.47.tar.xz", {"binutils-2.47/README": "x\n"})
        _, out, _ = self.run_checker()
        self.assertIn("reports date unknown, not 20260726", out)

    def test_ncurses_patch_date(self):
        self.fixture(f"{GNU}/ncurses/", listing("ncurses-6.6.tar.gz"))
        self.keep_tarball("ncurses", "ncurses-6.6.tar.gz", {
            "ncurses-6.6/dist.mk": "NCURSES_MAJOR = 6\nNCURSES_PATCH  = 20251230\n"})
        self.tool("infocmp", "ncurses 6.6.20251230")
        _, out, _ = self.run_checker()
        self.assertIn("installed versions kept: ncurses 6.6.20251230", out)
        self.tool("infocmp", "ncurses 6.6.20260214")
        _, out, _ = self.run_checker()
        self.assertIn("MISSING: ncurses 6.6.20260214", out)

    def test_wsl_kernel_running_version(self):
        self.keep("wsl-kernel", "linux-msft-wsl-6.18.68.2.tar.gz")
        self.fixture("https://api.github.com/repos/microsoft/WSL2-Linux-Kernel/releases/latest",
                     '{"tag_name": "linux-msft-wsl-6.18.68.2"}')
        self.script("uname", "#!/bin/sh\necho 6.18.58.1-microsoft-standard-WSL2\n")
        _, out, _ = self.run_checker()
        self.assertIn("MISSING: wsl-kernel 6.18.58.1 (uname -r)", out)

    def test_installed_bash_patch_level(self):
        self.keep("bash", "bash-5.3.tar.gz", "bash-5.3-patches/bash53-008")
        self.fixture(f"{GNU}/bash/", listing("bash-5.3.tar.gz"))
        self.fixture(f"{GNU}/bash/bash-5.3-patches/", listing("bash53-008"))
        self.bash_version = ("5.3", 9)
        _, out, _ = self.run_checker()
        self.assertIn("MISSING: bash 5.3 patch 009 (installed)", out)
        self.bash_version = ("5.3", 8)
        _, out, _ = self.run_checker()
        self.assertNotIn("MISSING", out)


class UpdateHookTests(unittest.TestCase):
    """update.sh's step, extracted with its helpers, run against fake checkers."""

    def run_hook(self, checker_body):
        text = UPDATE_SH.read_text()
        parts = [re.search(r"^info\(\).*?^has\(\).*?$", text, re.S | re.M).group(0),
                 "failed=()",
                 re.search(r"^run_step\(\) \{.*?^\}", text, re.S | re.M).group(0),
                 re.search(r"^# --- Upstream source releases.*?^fi$", text, re.S | re.M).group(0),
                 re.search(r"^# --- Summary ---.*", text, re.S | re.M).group(0)]
        with tempfile.TemporaryDirectory() as home:
            (pathlib.Path(home) / "bin").mkdir()
            if checker_body is not None:
                c = pathlib.Path(home) / "bin" / "check-source-releases.sh"
                c.write_text(checker_body)
                c.chmod(0o755)
            proc = subprocess.run(["bash", "-c", "\n".join(parts)], capture_output=True,
                                  text=True, env={**os.environ, "HOME": home}, timeout=30)
        return proc.returncode, proc.stdout + proc.stderr

    def summary(self, out):
        return out.split("\n\n", 1)[1]

    def test_notices_repeated_in_summary(self):
        rc, out = self.run_hook('#!/bin/sh\necho "NEW: gcc 16.3.0 (have 16.2.0)"\n'
                                'echo "MISSING: glibc 2.43 (ldd) has no tarball"\necho "make 4.4.1 is current"\n')
        self.assertEqual(rc, 0)
        summary = self.summary(out)
        self.assertIn("NEW: gcc 16.3.0", summary)
        self.assertIn("MISSING: glibc 2.43", summary)
        self.assertNotIn("is current", summary)

    def test_notice_and_failure_both_shown(self):
        rc, out = self.run_hook('#!/bin/sh\necho "NEW: gcc 16.3.0 (have 16.2.0)"\n'
                                'echo "ERROR: emacs: cannot fetch" >&2\nexit 1\n')
        self.assertEqual(rc, 1)
        summary = self.summary(out)
        self.assertIn("NEW: gcc 16.3.0", summary)
        self.assertIn("- Source releases: check", summary)

    def test_no_checker_no_step(self):
        rc, out = self.run_hook(None)
        self.assertEqual(rc, 0)
        self.assertNotIn("Source releases", out)


if __name__ == "__main__":
    unittest.main()
