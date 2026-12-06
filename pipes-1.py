#!/usr/bin/env python3
"""3D Pipes screensaver — classic Windows 3D Pipes, in Python with PyOpenGL."""

import math
import random
import sys

import pygame
from pygame.locals import DOUBLEBUF, OPENGL
from OpenGL.GL import *
from OpenGL.GLU import *
from OpenGL.GLUT import glutInit, glutSolidTeapot

# ── Grid ──────────────────────────────────────────────────────────────────────
GRID = 12          # cells per axis (12×12×12 cube)
CELL = 1.0         # world-units per cell
PIPE_R = 0.18      # cylinder radius
BALL_R = 0.24      # ball-joint radius
STEPS_PER_SEC = 10
FILL_RESET = 0.55  # fraction of grid occupied before reset
TEAPOT_CHANCE = 0.025  # probability per joint of spawning the teapot

# ── Colours ───────────────────────────────────────────────────────────────────
COLORS = [
    (0.85, 0.15, 0.15),
    (0.15, 0.75, 0.15),
    (0.20, 0.35, 0.90),
    (0.85, 0.75, 0.10),
    (0.10, 0.80, 0.80),
    (0.80, 0.15, 0.80),
    (0.85, 0.45, 0.10),
    (0.50, 0.10, 0.85),
]

DIRS6 = [
    ( 1, 0, 0), (-1, 0, 0),
    ( 0, 1, 0), ( 0,-1, 0),
    ( 0, 0, 1), ( 0, 0,-1),
]
OPPOSITE = {d: tuple(-v for v in d) for d in DIRS6}


# ── Maths helpers ─────────────────────────────────────────────────────────────
def cell_world(gx, gy, gz):
    half = (GRID - 1) * CELL / 2
    return gx * CELL - half, gy * CELL - half, gz * CELL - half


def rotation_from_dir(dx, dy, dz):
    """Return (angle_deg, ax, ay, az) to rotate +Z onto (dx,dy,dz)."""
    # +Z is the default axis for gluCylinder
    ux, uy, uz = 0.0, 0.0, 1.0
    # cross product u × d
    cx = uy * dz - uz * dy
    cy = uz * dx - ux * dz
    cz = ux * dy - uy * dx
    cross_len = math.sqrt(cx*cx + cy*cy + cz*cz)
    dot = ux*dx + uy*dy + uz*dz
    angle = math.degrees(math.atan2(cross_len, dot))
    if cross_len < 1e-9:
        # Parallel or anti-parallel to +Z
        if dot > 0:
            return 0.0, 0.0, 0.0, 1.0
        else:
            return 180.0, 1.0, 0.0, 0.0
    return angle, cx/cross_len, cy/cross_len, cz/cross_len


# ── Drawing primitives ────────────────────────────────────────────────────────
_quad = None

def get_quad():
    global _quad
    if _quad is None:
        _quad = gluNewQuadric()
        gluQuadricNormals(_quad, GLU_SMOOTH)
    return _quad


def draw_cylinder(x1, y1, z1, x2, y2, z2, r):
    dx, dy, dz = x2-x1, y2-y1, z2-z1
    length = math.sqrt(dx*dx + dy*dy + dz*dz)
    if length < 1e-9:
        return
    angle, ax, ay, az = rotation_from_dir(dx/length, dy/length, dz/length)
    glPushMatrix()
    glTranslatef(x1, y1, z1)
    glRotatef(angle, ax, ay, az)
    gluCylinder(get_quad(), r, r, length, 16, 1)
    glPopMatrix()


def draw_sphere(x, y, z, r):
    glPushMatrix()
    glTranslatef(x, y, z)
    gluSphere(get_quad(), r, 16, 16)
    glPopMatrix()


def draw_teapot(x, y, z):
    glPushMatrix()
    glTranslatef(x, y, z)
    glScalef(0.3, 0.3, 0.3)
    glRotatef(-90, 1, 0, 0)   # upright
    glutSolidTeapot(1.0)
    glPopMatrix()


def set_color(r, g, b):
    glColor3f(r, g, b)
    glMaterialfv(GL_FRONT_AND_BACK, GL_AMBIENT_AND_DIFFUSE, [r, g, b, 1.0])
    glMaterialfv(GL_FRONT_AND_BACK, GL_SPECULAR,            [0.6, 0.6, 0.6, 1.0])
    glMaterialf (GL_FRONT_AND_BACK, GL_SHININESS,           40.0)


# ── Pipe ──────────────────────────────────────────────────────────────────────
class Pipe:
    def __init__(self, occupied, colors_used):
        available = [c for c in COLORS if c not in colors_used] or list(COLORS)
        self.color = random.choice(available)
        self.alive = False
        for _ in range(500):
            x = random.randrange(GRID)
            y = random.randrange(GRID)
            z = random.randrange(GRID)
            if (x, y, z) not in occupied:
                self.x = self.px = x
                self.y = self.py = y
                self.z = self.pz = z
                self.dir = random.choice(DIRS6)
                self.alive = True
                occupied.add((x, y, z))
                self.joints = []   # list of (wx,wy,wz, is_teapot)
                wx, wy, wz = cell_world(x, y, z)
                self.joints.append((wx, wy, wz, False))
                return

    def step(self, occupied):
        if not self.alive:
            return False
        opp = OPPOSITE[self.dir]
        sx, sy, sz = self.x+self.dir[0], self.y+self.dir[1], self.z+self.dir[2]
        can_straight = (
            0 <= sx < GRID and 0 <= sy < GRID and 0 <= sz < GRID
            and (sx, sy, sz) not in occupied
        )
        turns = [
            d for d in DIRS6
            if d != self.dir and d != opp
            and 0 <= self.x+d[0] < GRID
            and 0 <= self.y+d[1] < GRID
            and 0 <= self.z+d[2] < GRID
            and (self.x+d[0], self.y+d[1], self.z+d[2]) not in occupied
        ]
        if not can_straight and not turns:
            self.alive = False
            return False

        new_dir = (self.dir
                   if can_straight and (not turns or random.random() < 0.70)
                   else random.choice(turns))
        turning = (new_dir != self.dir)

        self.px, self.py, self.pz = self.x, self.y, self.z
        self.dir = new_dir
        self.x += new_dir[0]
        self.y += new_dir[1]
        self.z += new_dir[2]
        occupied.add((self.x, self.y, self.z))

        wx, wy, wz = cell_world(self.x, self.y, self.z)
        is_teapot = turning and random.random() < TEAPOT_CHANCE
        self.joints.append((wx, wy, wz, is_teapot))
        return True

    def draw(self):
        if not self.joints:
            return
        r, g, b = self.color
        set_color(r, g, b)

        for i, (wx, wy, wz, is_teapot) in enumerate(self.joints):
            if is_teapot:
                draw_teapot(wx, wy, wz)
            else:
                draw_sphere(wx, wy, wz, BALL_R)
            if i > 0:
                px, py, pz, _ = self.joints[i-1]
                draw_cylinder(px, py, pz, wx, wy, wz, PIPE_R)


# ── OpenGL setup ──────────────────────────────────────────────────────────────
def setup_gl(w, h):
    glEnable(GL_DEPTH_TEST)
    glEnable(GL_LIGHTING)
    glEnable(GL_LIGHT0)
    glEnable(GL_LIGHT1)
    glEnable(GL_NORMALIZE)
    glEnable(GL_COLOR_MATERIAL)
    glColorMaterial(GL_FRONT_AND_BACK, GL_AMBIENT_AND_DIFFUSE)
    glShadeModel(GL_SMOOTH)

    glLightfv(GL_LIGHT0, GL_POSITION, [ 1.5,  2.0,  2.0, 0.0])
    glLightfv(GL_LIGHT0, GL_DIFFUSE,  [ 0.9,  0.9,  0.9, 1.0])
    glLightfv(GL_LIGHT0, GL_AMBIENT,  [ 0.15, 0.15, 0.15, 1.0])

    glLightfv(GL_LIGHT1, GL_POSITION, [-1.5, -1.0, -1.0, 0.0])
    glLightfv(GL_LIGHT1, GL_DIFFUSE,  [ 0.3,  0.3,  0.3, 1.0])

    glClearColor(0.0, 0.0, 0.0, 1.0)

    glMatrixMode(GL_PROJECTION)
    glLoadIdentity()
    gluPerspective(45, w/h, 0.1, 200)
    glMatrixMode(GL_MODELVIEW)


def set_camera():
    glLoadIdentity()
    extent = (GRID * CELL) / 2
    eye_dist = extent * 2.8
    gluLookAt(eye_dist, eye_dist * 0.75, eye_dist,
              0, 0, 0,
              0, 1, 0)


# ── Main ──────────────────────────────────────────────────────────────────────
def main():
    pygame.init()
    glutInit()
    W, H = 1280, 720
    pygame.display.set_mode((W, H), DOUBLEBUF | OPENGL)
    pygame.display.set_caption("3D Pipes")
    setup_gl(W, H)

    total = GRID ** 3
    clock = pygame.time.Clock()
    step_interval = 1000 // STEPS_PER_SEC  # ms
    last_step = pygame.time.get_ticks()

    def reset():
        occupied = set()
        colors_used = set()
        pipes = []
        for _ in range(6):
            p = Pipe(occupied, colors_used)
            if p.alive:
                colors_used.add(p.color)
                pipes.append(p)
        return pipes, occupied

    pipes, occupied = reset()

    running = True
    while running:
        for event in pygame.event.get():
            if event.type == pygame.QUIT:
                running = False
            if event.type == pygame.KEYDOWN and event.key == pygame.K_ESCAPE:
                running = False

        now = pygame.time.get_ticks()
        if now - last_step >= step_interval:
            last_step = now
            for p in pipes:
                p.step(occupied)

            colors_used = {p.color for p in pipes if p.alive}
            for i, p in enumerate(pipes):
                if not p.alive:
                    np = Pipe(occupied, colors_used)
                    if np.alive:
                        colors_used.add(np.color)
                        pipes[i] = np

            if len(occupied) >= total * FILL_RESET:
                pipes, occupied = reset()

        glClear(GL_COLOR_BUFFER_BIT | GL_DEPTH_BUFFER_BIT)
        set_camera()
        for p in pipes:
            p.draw()

        pygame.display.flip()
        clock.tick(60)

    pygame.quit()
    sys.exit()


if __name__ == "__main__":
    main()
