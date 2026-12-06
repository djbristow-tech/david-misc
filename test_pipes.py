#!/usr/bin/env python3
"""Tests for the geometry building in pipes.py (no GL context needed)."""

import math
import os
import random
import unittest
from unittest import mock

import numpy as np

os.environ.setdefault("PYGAME_HIDE_SUPPORT_PROMPT", "1")
import pipes  # noqa: E402


def triangles(tris):
    return [tris[i:i + 3] for i in range(0, len(tris), 3)]


class GeometryTests(unittest.TestCase):
    def assert_well_formed(self, tris):
        self.assertEqual(len(tris) % 3, 0)
        for normal, _ in tris:
            self.assertAlmostEqual(math.hypot(*normal), 1.0)
        # Every face is non-degenerate and wound to agree with its normals.
        for tri in triangles(tris):
            (na, a), (nb, b), (nc, c) = tri
            u = [b[k] - a[k] for k in range(3)]
            v = [c[k] - a[k] for k in range(3)]
            face = (u[1]*v[2] - u[2]*v[1], u[2]*v[0] - u[0]*v[2], u[0]*v[1] - u[1]*v[0])
            self.assertGreater(math.hypot(*face), 1e-9)
            self.assertGreater(sum(face[k] * (na[k] + nb[k] + nc[k]) for k in range(3)), 0)

    def test_cylinder(self):
        tris = pipes.cylinder_triangles(2.0, 2.0, 3.0, 10)
        self.assert_well_formed(tris)
        self.assertEqual(len(tris), 10 * 6)
        for _, (x, y, z) in tris:
            self.assertAlmostEqual(math.hypot(x, y), 2.0)
            self.assertIn(z, (0.0, 3.0))

    def test_tapered_cylinder(self):
        tris = pipes.cylinder_triangles(1.0, 0.5, 2.0, 8)
        self.assert_well_formed(tris)
        for normal, (x, y, z) in tris:
            self.assertAlmostEqual(math.hypot(x, y), 1.0 if z == 0.0 else 0.5)
            self.assertGreater(normal[2], 0)

    def test_sphere(self):
        tris = pipes.sphere_triangles(2.0, 10, 10)
        self.assert_well_formed(tris)
        self.assertEqual(len(tris), 3 * (10 * 2 + 10 * 8 * 2))
        for _, vertex in tris:
            self.assertAlmostEqual(math.hypot(*vertex), 2.0)

    def test_ring_and_solid_disk(self):
        ring = pipes.disk_triangles(0.5, 1.0, 10)
        solid = pipes.disk_triangles(0.0, 1.0, 10)
        self.assert_well_formed(ring)
        self.assert_well_formed(solid)
        self.assertEqual((len(ring), len(solid)), (60, 30))
        self.assertTrue(all(v[2] == 0.0 for _, v in ring + solid))

    def test_hex(self):
        tris = pipes.hex_triangles(1.0, 2.0)
        self.assert_well_formed(tris)
        self.assertEqual(len(tris), 6 * 12)
        self.assertEqual({v[2] for _, v in tris}, {-1.0, 1.0})


    def test_valve_handwheel_spokes_go_all_the_way_round(self):
        # Spokes run from the hub (on the stem, at x = 0.5) out to the rim. They
        # were once spread over only half a turn, leaving half the wheel bare.
        # A spoke only has vertices at its two ends, so look at triangle centres:
        # its side triangles' centres lie partway out, clear of hub and rim.
        centres = pipes.MESH_VALVE_BODY[:, :3].reshape(-1, 3, 3).mean(axis=1)
        wheel = centres[np.abs(centres[:, 0] - 0.5) < 0.04]
        r = np.hypot(wheel[:, 1], wheel[:, 2])
        between_hub_and_rim = wheel[(r > 0.11) & (r < 0.22)]   # hub sphere reaches 0.108, rim starts 0.244
        angles = np.degrees(np.arctan2(between_hub_and_rim[:, 1], between_hub_and_rim[:, 2])) % 360
        sectors = {int(((a + 36) % 360) // 72) for a in angles}
        self.assertEqual(sectors, {0, 1, 2, 3, 4})

class BatchTests(unittest.TestCase):
    def test_rotation_is_counter_clockwise_about_the_axis(self):
        m = pipes.rotation(90, 0, 0, 2)
        np.testing.assert_allclose(m @ (1, 0, 0, 1), (0, 1, 0, 1), atol=1e-12)

    def test_add_transforms_positions_normals_and_colour(self):
        batch = pipes.Batch()
        data = np.array([[1, 1, 0, 0.6, 0.8, 0]], dtype=np.float32)
        batch.add(data, pipes.translation(5, 0, 0) @ pipes.scaling(2, 4, 1), (0.1, 0.2, 0.3))
        row = batch.vertices()[0]
        np.testing.assert_allclose(row[:3], (7, 4, 0), atol=1e-6)
        np.testing.assert_allclose(row[3:6], (0.3, 0.2, 0), atol=1e-6)   # inverse transpose
        np.testing.assert_allclose(row[6:], (0.1, 0.2, 0.3), atol=1e-6)

    def test_empty_batch(self):
        self.assertEqual(pipes.Batch().vertices().shape, (0, 9))


class PipeGeometryTests(unittest.TestCase):
    def new_pipe(self):
        return pipes.Pipe(set(), (0.5, 0.25, 1.0))

    def from_scratch(self, pipe):
        pipe._init_gpu_cache()
        return pipe.build_geometry()

    def test_incremental_build_matches_full_build(self):
        # Raise the fitting odds so valves, flanges, forks and teapots all occur.
        with mock.patch.multiple(pipes, TEAPOT_CHANCE=0.3, VALVE_CHANCE=0.3,
                                 FLANGE_CHANCE=0.3, FORK_CHANCE=0.5):
            for seed, elbows in ((1, True), (2, False), (3, True)):
                random.seed(seed)
                with mock.patch.object(pipes, "use_elbows", elbows):
                    pipe, occupied = self.new_pipe(), set()
                    for _ in range(25):
                        pipe.step(occupied)
                        vertices, teapots = pipe.build_geometry()
                    cached = list(pipe._joint_cache)
                    full, full_teapots = self.from_scratch(pipe)
                    np.testing.assert_array_equal(vertices, full)
                    self.assertEqual(teapots, full_teapots)
                    self.assertEqual(len(cached), len(pipe.joints))

    def test_growth_reuses_earlier_joints(self):
        random.seed(4)
        pipe, occupied = self.new_pipe(), set()
        for _ in range(10):
            pipe.step(occupied)
        pipe.build_geometry()
        before = [batch for _, batch in pipe._joint_cache]
        self.assertTrue(pipe.step(occupied))
        pipe.build_geometry()
        after = [batch for _, batch in pipe._joint_cache]
        self.assertTrue(all(a is b for a, b in zip(before[:-2], after)))
        self.assertIsNot(before[-1], after[len(before) - 1])

    def test_elbow_toggle_and_fork_colour_rebuild(self):
        random.seed(5)
        pipe, occupied = self.new_pipe(), set()
        for _ in range(12):
            pipe.step(occupied)
        with mock.patch.object(pipes, "use_elbows", True):
            elbows = pipe.build_geometry()[0]
        with mock.patch.object(pipes, "use_elbows", False):
            balls = pipe.build_geometry()[0]
        self.assertNotEqual(elbows.shape, balls.shape)
        direction = pipe.joints[3].d_arrive
        fork = next(d for d in pipes.DIRS6 if d not in (direction, pipes.OPPOSITE[direction]))
        pipe.joints[3] = pipe.joints[3]._replace(teapot=False, valve=False, fork_dir=fork,
                                                 fork_color=(1.0, 0.0, 0.0))
        red = pipe.build_geometry()[0]
        pipe.joints[3] = pipe.joints[3]._replace(fork_color=(0.0, 1.0, 0.0))
        green = pipe.build_geometry()[0]
        np.testing.assert_array_equal(red[:, :6], green[:, :6])
        self.assertTrue((red[:, 6:] != green[:, 6:]).any())


if __name__ == "__main__":
    unittest.main()
