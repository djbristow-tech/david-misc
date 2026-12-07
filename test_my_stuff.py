"""Smoke tests for the ported my-stuff/ programs.

Each pygame program runs headless (SDL dummy driver) until it first waits for
a key, which it does once its picture is finished; reaching that point without
an exception is the test.
"""
import os
import pathlib
import subprocess
import sys
import unittest

HERE = pathlib.Path(__file__).resolve().parent
MY_STUFF = HERE / "my-stuff"

RUNNER = r'''
import os, runpy, sys
import pygame
def wait(*a, **k):
    print("REACHED-KEY-WAIT", flush=True)
    os._exit(0)
pygame.event.wait = wait
runpy.run_path(sys.argv[1], run_name="__main__")
'''


def run_until_key_wait(script, timeout=120):
    env = dict(os.environ, SDL_VIDEODRIVER="dummy", SDL_AUDIODRIVER="dummy",
               PYGAME_HIDE_SUPPORT_PROMPT="1")
    return subprocess.run([sys.executable, "-c", RUNNER, str(MY_STUFF / script)],
                          capture_output=True, text=True, env=env, timeout=timeout)


class PortedPygameProgramsTests(unittest.TestCase):
    def test_maze2_finishes_a_maze(self):
        result = run_until_key_wait("maze2.py")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("REACHED-KEY-WAIT", result.stdout)

    def test_maze3_finishes_a_maze(self):
        result = run_until_key_wait("maze3.py")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("REACHED-KEY-WAIT", result.stdout)


if __name__ == "__main__":
    unittest.main()
