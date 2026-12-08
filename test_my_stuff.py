#!/usr/bin/env python3
"""Smoke tests for the ported my-stuff/ programs.

Each pygame program runs headless (SDL dummy driver) until it first waits for
a key, which it does once its picture is finished; reaching that point without
an exception is the test. Programs too slow to finish in a test (the DLA takes
over 10 minutes) instead have to run for a few seconds without an exception.
"""
import ast
import gzip
import lzma
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = pathlib.Path(__file__).resolve().parent
MY_STUFF = HERE / "my-stuff"

RUNNER = r'''
import os, runpy, sys, time
import pygame
script, limit = sys.argv[1], float(sys.argv[2])
sys.argv = [script] + sys.argv[3:]     # the script sees only its own arguments
start = time.perf_counter()
real_get = pygame.event.get
def get(*a, **k):
    if limit and time.perf_counter() - start > limit:
        print("RAN-WITHOUT-ERROR", flush=True)
        os._exit(0)
    return real_get(*a, **k)
def wait(*a, **k):
    print("REACHED-KEY-WAIT", flush=True)
    os._exit(0)
pygame.event.get = get
pygame.event.wait = wait
runpy.run_path(script, run_name="__main__")
'''


def run_headless(script, seconds=0, args=(), timeout=120):
    """Run a my-stuff script headless, with args as its command line.
    seconds=0 runs it until it waits for a key; otherwise it is stopped after
    that many seconds."""
    env = dict(os.environ, SDL_VIDEODRIVER="dummy", SDL_AUDIODRIVER="dummy",
               PYGAME_HIDE_SUPPORT_PROMPT="1")
    return subprocess.run([sys.executable, "-c", RUNNER, str(MY_STUFF / script), str(seconds), *args],
                          capture_output=True, text=True, env=env, timeout=timeout)


class PortedPygameProgramsTests(unittest.TestCase):
    def test_maze2_finishes_a_maze(self):
        result = run_headless("maze2.py")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("REACHED-KEY-WAIT", result.stdout)

    def test_maze3_finishes_a_maze(self):
        result = run_headless("maze3.py")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("REACHED-KEY-WAIT", result.stdout)

    def test_maze3_fixed_size_finishes(self):
        result = run_headless("maze3.py", args=["--width", "12", "--height", "8", "--cell", "24"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("REACHED-KEY-WAIT", result.stdout)

    def test_maze3_one_cell_maze_finishes(self):
        result = run_headless("maze3.py", args=["--width", "1", "--height", "1"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("REACHED-KEY-WAIT", result.stdout)

    def test_maze3_rejects_bad_sizes(self):
        for args in (["--width", "0"], ["--height", "-3"], ["--cell", "2"]):
            result = run_headless("maze3.py", args=args)
            self.assertEqual(result.returncode, 2, args)
            self.assertIn("must be at least", result.stderr)

    def test_maze3_color_runs(self):
        result = run_headless("maze3.py", seconds=3, args=["--color"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("RAN-WITHOUT-ERROR", result.stdout)

    def test_circle3_dla_runs(self):
        result = run_headless("circle3.py", seconds=5)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("RAN-WITHOUT-ERROR", result.stdout)

    def test_lisajous_finishes(self):
        result = run_headless("lisajous.py")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("REACHED-KEY-WAIT", result.stdout)

    def test_fractal_runs(self):
        result = run_headless("fractal.py", seconds=5)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("RAN-WITHOUT-ERROR", result.stdout)

    def test_simple_fractal_runs(self):
        result = run_headless("simple_fractal.py", seconds=5)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("RAN-WITHOUT-ERROR", result.stdout)

    def test_worm2_runs(self):
        result = run_headless("worm2.py", seconds=5)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("RAN-WITHOUT-ERROR", result.stdout)

    def test_fringe_finishes(self):
        result = run_headless("fringe.py")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("REACHED-KEY-WAIT", result.stdout)

    def test_random_square_finishes(self):
        result = run_headless("random_square.py")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("REACHED-KEY-WAIT", result.stdout)

    def test_bounce6_plays(self):
        # Headless, the mouse never moves, so the ball soon gets past the paddle
        result = run_headless("bounce6.py", seconds=5)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue("you lose." in result.stdout or "RAN-WITHOUT-ERROR" in result.stdout,
                        result.stdout)


class PortedTextProgramsTests(unittest.TestCase):
    def run_script(self, script):
        return subprocess.run([sys.executable, str(MY_STUFF / script)],
                              capture_output=True, text=True, timeout=120)

    def test_shuffle2_prints_a_full_deck(self):
        result = self.run_script("shuffle2.py")
        self.assertEqual(result.returncode, 0, result.stderr)
        cards = ast.literal_eval(result.stdout)
        self.assertEqual(sorted(cards), list(range(52)))

    def test_bubb2_sorts(self):
        result = self.run_script("bubb2.py")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Time to sort:", result.stdout)

    @unittest.skipUnless(shutil.which("gzip") and shutil.which("xz"), "needs gzip and xz")
    def test_convert5_gz_to_xz(self):
        data = b"".join(b"%d\n" % i for i in range(20000))
        with tempfile.TemporaryDirectory() as tmp:
            tmp = pathlib.Path(tmp)
            (tmp / "sub").mkdir()
            for name in ("a.gz", "sub/with spaces.gz"):
                (tmp / name).write_bytes(gzip.compress(data))
            (tmp / "bad.gz").write_bytes(b"not gzip\n")
            result = subprocess.run([sys.executable, str(MY_STUFF / "convert5.py"), "-x", "."],
                                    cwd=tmp, capture_output=True, text=True, timeout=120)
            self.assertEqual(result.returncode, 0, result.stderr)
            for name in ("a.xz", "sub/with spaces.xz"):
                self.assertEqual(lzma.decompress((tmp / name).read_bytes()), data)
            self.assertTrue((tmp / "a.gz").exists())        # originals kept
            self.assertFalse((tmp / "bad.xz").exists())     # corrupt input skipped
            self.assertIn("bad.gz: test, [test failed, skipping]", result.stdout)


if __name__ == "__main__":
    unittest.main()
