#!/usr/bin/env python3
"""3D Pipes screensaver — classic Windows 3D Pipes style, PyOpenGL.

Keys:
  S   cycle shading: smooth → flat → wireframe
  E   toggle elbow joints (quarter-torus) vs ball joints
  ESC quit
"""

import ctypes
import math
import os
import random
import sys
from collections import namedtuple

# On WSLg (and other Wayland sessions) pygame opens an X11/GLX window while
# PyOpenGL picks EGL, and then cannot find the context for vertex-array calls.
# This has to be set before the first OpenGL import.
if os.environ.get("DISPLAY") and os.environ.get("SDL_VIDEODRIVER") != "wayland":
    os.environ.setdefault("PYOPENGL_PLATFORM", "glx")

import numpy as np
import pygame
from pygame.locals import DOUBLEBUF, OPENGL
from OpenGL.GL import *
from OpenGL.GLU import *
from OpenGL.GLUT import glutInit, glutSolidTeapot

# ── Tuning ─────────────────────────────────────────────────────────────────────
GRID          = 11    # cells per axis (11³ volume)
CELL          = 1.0   # world-units per cell
PIPE_R        = 0.30  # tube radius
BALL_R        = 0.42  # ball-joint radius  (ratio ~1.4× pipe keeps joints prominent)
ELBOW_BEND_R  = 0.36  # quarter-torus major radius
ELBOW_FLANGE_R = 0.65 # distance from elbow centre to flange (must exceed R_out = PIPE_R*1.90)
STEPS_PER_SEC = 7     # pipe growth speed
FILL_RESET    = 0.55  # clear scene when this fraction of grid is filled
RESET_PAUSE_MS = 2200 # ms to hold the full scene before clearing
TEAPOT_CHANCE  = 0.03 # probability of a teapot appearing at a turn joint
TEAPOT_TRIM    = 0.42 # how much to shorten cylinders leading into a teapot joint
VALVE_CHANCE   = 0.04 # probability of a valve appearing on a straight joint
VALVE_TRIM     = 0.35 # cylinder shortening on each side of a valve joint
FLANGE_CHANCE  = 0.12 # probability of a flange collar on a straight joint
FORK_CHANCE    = 0.04 # probability of a T-junction fork on a straight joint
MAX_PIPES      = 4   # max simultaneously active pipes (caps fork growth)
FORK_STEPS_MIN = 8   # fork child minimum length (steps)
FORK_STEPS_MAX = 50  # fork child maximum length (steps)
FLANGE_THICK   = 0.10 # collar thickness used by draw_flange and draw_tee
TEE_STUB       = PIPE_R * 2.30  # branch stub length; must exceed R_out+FLANGE_THICK/2 so T flanges don't intersect

# Geometry quality (reduce for speed)
CYL_SLICES    = 10
SPH_SLICES    = 10
TOR_ARC_SEG   = 10    # steps along elbow arc
TOR_RING_SEG  = 12    # steps around elbow tube

# ── Colours ────────────────────────────────────────────────────────────────────
COLORS = [
    (0.90, 0.18, 0.18),   # red
    (0.18, 0.82, 0.18),   # green
    (0.18, 0.40, 0.98),   # blue
    (0.92, 0.82, 0.06),   # gold
    (0.06, 0.90, 0.90),   # cyan
    (0.90, 0.10, 0.90),   # magenta
    (0.98, 0.52, 0.06),   # orange
    (0.58, 0.06, 0.92),   # purple
]

Joint = namedtuple('Joint', 'wx wy wz d_arrive teapot tsize valve flange fork_dir fork_color')

DIRS6 = [
    ( 1, 0, 0), (-1, 0, 0),
    ( 0, 1, 0), ( 0,-1, 0),
    ( 0, 0, 1), ( 0, 0,-1),
]
OPPOSITE = {d: tuple(-v for v in d) for d in DIRS6}

# ── Render state ───────────────────────────────────────────────────────────────
MODE_SMOOTH, MODE_FLAT, MODE_WIRE = 0, 1, 2
render_mode = MODE_SMOOTH
use_elbows  = True    # toggled by E key


# ── Maths ──────────────────────────────────────────────────────────────────────
def cell_world(gx, gy, gz):
    half = (GRID - 1) * CELL / 2.0
    return gx*CELL - half, gy*CELL - half, gz*CELL - half


def rotation_from_dir(dx, dy, dz):
    """Return (angle_deg, ax, ay, az) that rotates +Z onto unit vector (dx,dy,dz)."""
    # cross(+Z, d)  →  (-dy, dx, 0)
    cx, cy = -dy, dx
    cross_len = math.sqrt(cx*cx + cy*cy)
    dot = dz   # dot(+Z, d)
    angle = math.degrees(math.atan2(cross_len, dot))
    if cross_len < 1e-9:
        return (0.0, 0.0, 0.0, 1.0) if dot > 0 else (180.0, 1.0, 0.0, 0.0)
    return angle, cx/cross_len, cy/cross_len, 0.0


def lerp(a, b, t):      return a + (b - a) * t
def smoothstep(t):      return t * t * (3.0 - 2.0 * t)


def _two_perps(d):
    """Return two unit vectors that are perpendicular to each other and to d.
    d must be an axis-aligned unit vector (one of DIRS6) — the branch logic
    below is load-bearing on that assumption and will silently misbehave for
    arbitrary vectors."""
    dx, dy, dz = d
    if dx != 0:           # ±X
        return (0.0, 1.0, 0.0), (0.0, 0.0, 1.0)
    elif dy != 0:         # ±Y
        return (1.0, 0.0, 0.0), (0.0, 0.0, 1.0)
    else:                 # ±Z
        return (1.0, 0.0, 0.0), (0.0, 1.0, 0.0)


# ── Camera ─────────────────────────────────────────────────────────────────────
class Camera:
    ORBIT_DEG_PER_SEC = 10.0

    def __init__(self):
        self.angle  = random.uniform(0, 360)
        self.elev   = 28.0
        self.dist   = (GRID * CELL) / 2.0 * 3.3
        # fly-by state
        self._fb      = False
        self._fb_t    = 0.0
        self._fb_dur  = 2.5
        self._a0 = self._a1 = self.angle
        self._e0 = self._e1 = self.elev
        self._next    = random.uniform(12.0, 22.0)

    def update(self, dt):
        if self._fb:
            self._fb_t += dt
            s = smoothstep(min(self._fb_t / self._fb_dur, 1.0))
            self.angle = lerp(self._a0, self._a1, s)
            self.elev  = lerp(self._e0, self._e1, s)
            if self._fb_t >= self._fb_dur:
                self._fb   = False
                self._next = random.uniform(12.0, 22.0)
        else:
            self.angle += self.ORBIT_DEG_PER_SEC * dt
            self._next -= dt
            if self._next <= 0:
                self._fb    = True
                self._fb_t  = 0.0
                self._a0, self._e0 = self.angle, self.elev
                self._a1 = self.angle + random.choice([-1, 1]) * random.uniform(50, 140)
                self._e1 = random.uniform(14, 52)
                self._fb_dur = random.uniform(2.0, 3.5)

    def apply(self):
        glLoadIdentity()
        ra = math.radians(self.angle)
        re = math.radians(self.elev)
        ex = self.dist * math.cos(re) * math.cos(ra)
        ey = self.dist * math.sin(re)
        ez = self.dist * math.cos(re) * math.sin(ra)
        gluLookAt(ex, ey, ez,  0.0, 0.0, 0.0,  0.0, 1.0, 0.0)


# Padding added around each joint when growing a pipe's AABB — large enough to
# enclose the widest fittings (flange outer radius, elbow flange offset, valve stem).
BBOX_PAD = 1.0


def _get_matrix_math(gl_const):
    """Fetch an OpenGL matrix and return it in math (row-major) convention as 16 floats indexed [row*4+col]."""
    m = glGetFloatv(gl_const)   # PyOpenGL returns column-major: m[col][row]
    out = [0.0] * 16
    for col in range(4):
        for row in range(4):
            out[row * 4 + col] = float(m[col][row])
    return out


def extract_frustum_planes():
    """Return 6 frustum planes (a,b,c,d) in world space, where a*x+b*y+c*z+d >= 0 is 'inside'.

    Order: left, right, bottom, top, near, far. Derived from the current MVP via
    Gribb-Hartmann: each plane is (row3 ± rowi) of the math-convention MVP matrix.
    """
    mv = _get_matrix_math(GL_MODELVIEW_MATRIX)
    pr = _get_matrix_math(GL_PROJECTION_MATRIX)
    mvp = [0.0] * 16
    for r in range(4):
        for c in range(4):
            s = 0.0
            for k in range(4):
                s += pr[r*4 + k] * mv[k*4 + c]
            mvp[r*4 + c] = s
    planes = []
    r3 = mvp[12:16]
    for axis, sign in ((0, +1), (0, -1), (1, +1), (1, -1), (2, +1), (2, -1)):
        ri = mvp[axis*4:axis*4 + 4]
        a = r3[0] + sign * ri[0]
        b = r3[1] + sign * ri[1]
        c = r3[2] + sign * ri[2]
        d = r3[3] + sign * ri[3]
        n = math.sqrt(a*a + b*b + c*c)
        if n > 0:
            a /= n; b /= n; c /= n; d /= n
        planes.append((a, b, c, d))
    return planes


def aabb_outside_frustum(bmin, bmax, planes):
    """True if the AABB is fully outside at least one frustum plane (positive-vertex test)."""
    for a, b, c, d in planes:
        px = bmax[0] if a >= 0 else bmin[0]
        py = bmax[1] if b >= 0 else bmin[1]
        pz = bmax[2] if c >= 0 else bmin[2]
        if a*px + b*py + c*pz + d < 0:
            return True
    return False


# ── GL primitives ──────────────────────────────────────────────────────────────
# Primitive geometry is emitted as GL_TRIANGLES only. On WSL's d3d12 driver,
# GL_QUADS / GL_QUAD_STRIP / GL_TRIANGLE_FAN were roughly 20-30x slower to draw
# than triangles, and GLU quadrics use them. The generators below are pure
# functions returning [(normal, vertex), ...], three entries per triangle.
# Each triangle ends on a vertex of the "next" slice, which is what GL_FLAT
# shading takes its colour from.
#
# Pipes are not drawn primitive by primitive: each draw_* helper transforms
# these meshes on the CPU into a Batch, and each pipe uploads one vertex buffer.

def _quad_tris(a, b, c, d):
    """Split quad a-b-c-d (in perimeter order) into two triangles ending on c / d."""
    return [a, b, c, a, c, d]


def cylinder_triangles(base_r, top_r, height, slices):
    """Open tube along +Z from z=0 to z=height (same shape as gluCylinder)."""
    slope = (base_r - top_r) / height
    nlen = math.sqrt(1.0 + slope*slope)

    def point(i, r, z):
        a = 2.0 * math.pi * (i % slices) / slices
        s, c = math.sin(a), math.cos(a)
        return ((s/nlen, c/nlen, slope/nlen), (r*s, r*c, z))

    tris = []
    for i in range(slices):
        tris += _quad_tris(point(i, base_r, 0.0), point(i, top_r, height),
                           point(i + 1, top_r, height), point(i + 1, base_r, 0.0))
    return tris


def sphere_triangles(r, slices, stacks):
    """Sphere centred on the origin, poles on the Z axis."""
    def point(i, j):
        a = 2.0 * math.pi * (i % slices) / slices
        b = math.pi * j / stacks            # 0 = +Z pole, pi = -Z pole
        ring = 0.0 if j in (0, stacks) else math.sin(b)
        n = (ring * math.sin(a), ring * math.cos(a), math.cos(b))
        return (n, (r*n[0], r*n[1], r*n[2]))

    tris = []
    for j in range(stacks):
        for i in range(slices):
            a, b = point(i, j + 1), point(i, j)
            c, d = point(i + 1, j), point(i + 1, j + 1)
            if j == 0:                      # top cap: b and c are the same pole
                tris += [a, b, d]
            elif j == stacks - 1:           # bottom cap: a and d are the same pole
                tris += [a, b, c]
            else:
                tris += _quad_tris(a, b, c, d)
    return tris


def disk_triangles(inner_r, outer_r, slices):
    """Flat ring (solid disk if inner_r == 0) in the z=0 plane, facing +Z."""
    def point(i, r):
        a = 2.0 * math.pi * (i % slices) / slices
        return ((0.0, 0.0, 1.0), (r * math.sin(a), r * math.cos(a), 0.0))

    tris = []
    for i in range(slices):
        if inner_r == 0.0:
            tris += [point(i, 0.0), point(i + 1, outer_r), point(i, outer_r)]
        else:
            tris += _quad_tris(point(i, inner_r), point(i + 1, inner_r),
                               point(i + 1, outer_r), point(i, outer_r))
    return tris


def hex_triangles(r=1.0, h=1.0):
    """Flat-shaded hex prism: axis +Z, centred on the origin, circumradius r."""
    half = h / 2.0
    ring = [(r * math.cos(math.pi/6 + math.pi/3 * i),
             r * math.sin(math.pi/6 + math.pi/3 * i)) for i in range(6)]
    tris = []
    for i in range(6):
        (x0, y0), (x1, y1) = ring[i], ring[(i + 1) % 6]
        back, front = (0.0, 0.0, -1.0), (0.0, 0.0, 1.0)
        tris += [(back, (0.0, 0.0, -half)), (back, (x1, y1, -half)), (back, (x0, y0, -half))]
        tris += [(front, (0.0, 0.0, half)), (front, (x0, y0, half)), (front, (x1, y1, half))]
        nl = math.hypot(x0 + x1, y0 + y1)
        n = ((x0 + x1)/nl, (y0 + y1)/nl, 0.0)
        tris += _quad_tris((n, (x0, y0, -half)), (n, (x1, y1, -half)),
                           (n, (x1, y1, half)), (n, (x0, y0, half)))
    return tris


def sweep_triangles(rings, side, tube_r, ring_seg):
    """Tube swept along a path: rings is [(centre, outward_normal), ...] and
    side is the unit vector perpendicular to the path's plane."""
    def point(ring, j):
        (cx, cy, cz), (nx, ny, nz) = ring
        phi = 2.0 * math.pi * (j % ring_seg) / ring_seg
        cp, sp = math.cos(phi), math.sin(phi)
        n = (cp*nx + sp*side[0], cp*ny + sp*side[1], cp*nz + sp*side[2])
        return (n, (cx + tube_r*n[0], cy + tube_r*n[1], cz + tube_r*n[2]))

    tris = []
    for r0, r1 in zip(rings, rings[1:]):
        for j in range(ring_seg):
            tris += _quad_tris(point(r0, j), point(r1, j), point(r1, j + 1), point(r0, j + 1))
    return tris


def mesh(tris):
    """[(normal, vertex), ...] → float32 array of rows x y z nx ny nz."""
    return np.array([v + n for n, v in tris], dtype=np.float32)


# ── Transforms (4x4, column vectors: same composition order as the GL stack) ──
def translation(x, y, z):
    m = np.eye(4)
    m[:3, 3] = (x, y, z)
    return m


def scaling(x, y, z):
    return np.diag((x, y, z, 1.0))


def rotation(angle_deg, ax, ay, az):
    """Same rotation as glRotatef."""
    n = math.sqrt(ax*ax + ay*ay + az*az)
    ax, ay, az = ax/n, ay/n, az/n
    c, s = math.cos(math.radians(angle_deg)), math.sin(math.radians(angle_deg))
    k = 1.0 - c
    return np.array((
        (ax*ax*k + c,    ax*ay*k - az*s, ax*az*k + ay*s, 0.0),
        (ay*ax*k + az*s, ay*ay*k + c,    ay*az*k - ax*s, 0.0),
        (az*ax*k - ay*s, az*ay*k + ax*s, az*az*k + c,    0.0),
        (0.0, 0.0, 0.0, 1.0),
    ))


class Batch:
    """Collects transformed, coloured copies of meshes."""

    def __init__(self):
        self.parts = []     # float32 arrays, rows x y z nx ny nz r g b
        self.teapots = []   # (column-major matrix, colour); drawn individually

    def add(self, mesh_data, matrix, color):
        linear = matrix[:3, :3]
        out = np.empty((len(mesh_data), 9), dtype=np.float32)
        out[:, :3] = mesh_data[:, :3] @ linear.T + matrix[:3, 3]
        # Normals take the inverse transpose; GL_NORMALIZE fixes their length.
        out[:, 3:6] = mesh_data[:, 3:] @ np.linalg.inv(linear)
        out[:, 6:] = color
        self.parts.append(out)

    def vertices(self):
        return np.concatenate(self.parts) if self.parts else np.empty((0, 9), dtype=np.float32)


def _basis_matrix(b1, b2, b3, t=(0.0, 0.0, 0.0)):
    """4x4 affine matrix with columns b1, b2, b3, t.

    Columns are b1, b2, b3 (3-vectors) and t (translation). Scaling can be
    folded in by passing pre-scaled basis vectors. With orthonormal columns
    and unit scale the result is a pure rotation+translation; non-orthonormal
    columns produce an affine transform.
    """
    return np.array((
        (b1[0], b2[0], b3[0], t[0]),
        (b1[1], b2[1], b3[1], t[1]),
        (b1[2], b2[2], b3[2], t[2]),
        (0.0, 0.0, 0.0, 1.0),
    ))


def _elbow_triangles():
    """Quarter-torus elbow in canonical pose: d_in=-X, d_out=+Y, joint at origin.

    Per-call draw_elbow composes a 3x3 basis matrix (-d_in, d_out, -bend_normal)
    to map this canonical pose to the requested orientation.
    """
    R = ELBOW_BEND_R
    rings = []
    for i in range(TOR_ARC_SEG + 1):
        theta = (math.pi / 2.0) * i / TOR_ARC_SEG
        ct, st = math.cos(theta), math.sin(theta)
        n = (-st, -ct, 0.0)
        rings.append(((R + R*n[0], R + R*n[1], 0.0), n))
    return sweep_triangles(rings, (0.0, 0.0, -1.0), PIPE_R, TOR_RING_SEG)


MESH_CYLINDER = mesh(cylinder_triangles(1.0, 1.0, 1.0, CYL_SLICES))   # r=1, height 1, +Z
MESH_SPHERE   = mesh(sphere_triangles(1.0, SPH_SLICES, SPH_SLICES))   # r=1
MESH_HEX      = mesh(hex_triangles(r=1.0, h=1.0))                     # axis +Z
MESH_ELBOW    = mesh(_elbow_triangles())

_FLANGE_R_IN  = PIPE_R
_FLANGE_R_OUT = PIPE_R * 1.90
_HALF         = FLANGE_THICK / 2.0


def _offset(tris, z):
    return [(n, (x, y, vz + z)) for n, (x, y, vz) in tris]


MESH_FLANGE_BACK_HALF = mesh(                        # back face at z=0, cyl z=0..half
    disk_triangles(_FLANGE_R_IN, _FLANGE_R_OUT, CYL_SLICES)
    + cylinder_triangles(_FLANGE_R_OUT, _FLANGE_R_OUT, _HALF, CYL_SLICES))
MESH_FLANGE_FRONT_HALF = mesh(                       # cyl z=half..thick, front face
    _offset(cylinder_triangles(_FLANGE_R_OUT, _FLANGE_R_OUT, _HALF, CYL_SLICES), _HALF)
    + _offset(disk_triangles(_FLANGE_R_IN, _FLANGE_R_OUT, CYL_SLICES), FLANGE_THICK))
MESH_END_CAP_COLLAR = mesh(                          # open inner face, solid outer face
    cylinder_triangles(_FLANGE_R_OUT, _FLANGE_R_OUT, FLANGE_THICK, CYL_SLICES)
    + disk_triangles(_FLANGE_R_IN, _FLANGE_R_OUT, CYL_SLICES)
    + _offset(disk_triangles(0.0, _FLANGE_R_OUT, CYL_SLICES), FLANGE_THICK))


def draw_cylinder(batch, color, x1, y1, z1, x2, y2, z2, r=PIPE_R):
    dx, dy, dz = x2-x1, y2-y1, z2-z1
    L = math.sqrt(dx*dx + dy*dy + dz*dz)
    if L < 1e-9:
        return
    ang, ax, ay, az = rotation_from_dir(dx/L, dy/L, dz/L)
    batch.add(MESH_CYLINDER, translation(x1, y1, z1) @ rotation(ang, ax, ay, az) @ scaling(r, r, L), color)


def draw_sphere(batch, color, x, y, z, r=BALL_R):
    batch.add(MESH_SPHERE, translation(x, y, z) @ scaling(r, r, r), color)


def _valve_body():
    """Valve geometry minus the two pipe-end flanges, in canonical pose.

    Canonical pose: d_along = +Z (pipe through-axis), p = +X (stem rises along
    +X), q = +Y. Per-call draw_valve composes a basis matrix (p, q, d_along).
    """
    batch = Batch()
    color = (0.0, 0.0, 0.0)   # placeholder; the pipe colour is applied per use
    draw_sphere(batch, color, 0.0, 0.0, 0.0, PIPE_R * 1.55)

    # Tapered stem along +X
    stem_r, stem_len = 0.066, 0.50
    batch.add(mesh(cylinder_triangles(stem_r, stem_r * 0.55, stem_len, CYL_SLICES)),
              rotation(*rotation_from_dir(1.0, 0.0, 0.0)), color)

    # Handwheel rim — torus in the Y-Z plane, axis = +X
    wheel_r, rim_r = 0.28, 0.036
    n_arc = TOR_ARC_SEG * 4
    rings = []
    for i in range(n_arc + 1):
        theta = 2.0 * math.pi * i / n_arc
        n = (0.0, math.sin(theta), math.cos(theta))
        rings.append(((stem_len, wheel_r*n[1], wheel_r*n[2]), n))
    batch.add(mesh(sweep_triangles(rings, (1.0, 0.0, 0.0), rim_r, TOR_RING_SEG)), np.eye(4), color)

    # Spokes
    n_spokes = 5
    for i in range(n_spokes):
        theta = 2.0 * math.pi * i / n_spokes   # evenly round the whole wheel
        sy, sz = math.sin(theta), math.cos(theta)
        batch.add(mesh(cylinder_triangles(rim_r, rim_r, wheel_r, CYL_SLICES)),
                  translation(stem_len, 0.0, 0.0) @ rotation(*rotation_from_dir(0.0, sy, sz)), color)

    draw_sphere(batch, color, stem_len, 0.0, 0.0, rim_r * 3.0)   # hub at wheel centre
    return batch.vertices()[:, :6].copy()


def _tee_body():
    """T-fitting body minus the three flanges. Canonical: d_along=+Z, fork=+X."""
    batch = Batch()
    color = (0.0, 0.0, 0.0)
    body_r = PIPE_R * 1.25
    draw_cylinder(batch, color, 0, 0, -TEE_STUB, 0, 0, TEE_STUB, body_r)   # straight through
    draw_cylinder(batch, color, 0, 0, 0, TEE_STUB, 0, 0, body_r)           # branch stub
    draw_sphere(batch, color, 0, 0, 0, body_r * 1.02)                      # intersection hub
    return batch.vertices()[:, :6].copy()


MESH_VALVE_BODY = _valve_body()
MESH_TEE_BODY   = _tee_body()

BLACK = (0.08, 0.08, 0.08)

_DL_TEAPOT = None  # glutSolidTeapot(1.0); GLUT only draws it, so it can't be batched


def build_teapot_list():
    """Requires a live GL context."""
    global _DL_TEAPOT
    _DL_TEAPOT = glGenLists(1)
    glNewList(_DL_TEAPOT, GL_COMPILE)
    glutSolidTeapot(1.0)
    glEndList()


def draw_teapot(batch, color, x, y, z, s):
    m = translation(x, y, z) @ scaling(s, s, s) @ rotation(-90, 1, 0, 0)   # spout upright
    batch.teapots.append((m.T.flatten().tolist(), color))


def draw_hex_head(batch, color, cx, cy, cz, d_along, r, h):
    """Hexagonal prism centred at (cx,cy,cz), axis along d_along, circumradius r, height h.

    The canonical hex sits on +Z with verts in the XY plane. The basis
    (_two_perps(d_along), d_along) fixes its angle around its own axis.
    """
    p, q = _two_perps(d_along)
    batch.add(MESH_HEX, _basis_matrix(
        (r*p[0], r*p[1], r*p[2]),
        (r*q[0], r*q[1], r*q[2]),
        (h*d_along[0], h*d_along[1], h*d_along[2]),
        (cx, cy, cz),
    ), color)


def _draw_bolts(batch, x, y, z, d_along):
    """Six black bolt shafts with a head and nut around a flange at (x,y,z)."""
    n_bolts     = 6
    bolt_r      = 0.030
    bolt_head_r = 0.048
    bolt_circle = (_FLANGE_R_IN + _FLANGE_R_OUT) * 0.56
    reach       = _HALF + 0.028
    dx, dy, dz  = d_along
    p, q = _two_perps(d_along)
    for i in range(n_bolts):
        theta = 2.0 * math.pi * i / n_bolts
        c, s  = math.cos(theta), math.sin(theta)
        bx = x + bolt_circle * (c * p[0] + s * q[0])
        by = y + bolt_circle * (c * p[1] + s * q[1])
        bz = z + bolt_circle * (c * p[2] + s * q[2])
        b0 = (bx - reach*dx, by - reach*dy, bz - reach*dz)
        b1 = (bx + reach*dx, by + reach*dy, bz + reach*dz)
        draw_cylinder(batch, BLACK, *b0, *b1, bolt_r)
        draw_hex_head(batch, BLACK, *b1, d_along, bolt_head_r, bolt_head_r * 0.9)         # bolt head
        draw_hex_head(batch, BLACK, *b0, d_along, bolt_head_r * 0.85, bolt_head_r * 0.8)  # nut


def draw_flange(batch, color, x, y, z, d_along, split_color=None):
    """Annular pipe flange collar centred at (x,y,z), perpendicular to d_along.
    Draws the collar ring (pipe colour) plus bolt shafts and heads (black).
    If split_color is given, the inner half of the collar is in color and the
    outer half (plus outer face) is in split_color, with the seam ring as the
    visible dividing line between the two colours."""
    dx, dy, dz = d_along
    pose = (translation(x - _HALF*dx, y - _HALF*dy, z - _HALF*dz)
            @ rotation(*rotation_from_dir(dx, dy, dz)))
    batch.add(MESH_FLANGE_BACK_HALF, pose, color)
    batch.add(MESH_FLANGE_FRONT_HALF, pose, color if split_color is None else split_color)
    _draw_bolts(batch, x, y, z, d_along)
    # Seam ring around the outer circumference at the flange midpoint
    seam_w = 0.007   # half-width of the seam band
    seam_r = _FLANGE_R_OUT + 0.008
    batch.add(MESH_CYLINDER,
              pose @ translation(0.0, 0.0, _HALF - seam_w) @ scaling(seam_r, seam_r, seam_w * 2),
              BLACK)


def draw_end_cap(batch, color, x, y, z, d_along):
    """Pipe end cap: blind flange (solid face, hex bolts) with a domed centre.
    d_along points outward (away from the pipe)."""
    dx, dy, dz = d_along
    batch.add(MESH_END_CAP_COLLAR,
              translation(x - _HALF*dx, y - _HALF*dy, z - _HALF*dz)
              @ rotation(*rotation_from_dir(dx, dy, dz)), color)
    # Dome centred on the outer face — back half hidden by the solid disk
    draw_sphere(batch, color, x + _HALF*dx, y + _HALF*dy, z + _HALF*dz, PIPE_R * 0.85)
    _draw_bolts(batch, x, y, z, d_along)


def draw_tee(batch, color, x, y, z, d_along, fork_dir, fork_color=None):
    """T-junction fitting: two intersecting body cylinders + flanges on all three ports.
    A small sphere covers the seam where the cylinders meet.
    If fork_color is given, the outer half of the branch flange takes the child
    colour (back-to-back union joint)."""
    dx, dy, dz = d_along
    fx, fy, fz = fork_dir
    # Third basis vector (perpendicular to both, right-hand rule); matches the
    # canonical T's +Y axis so the body's cross-section orientation is stable.
    px = dy*fz - dz*fy
    py = dz*fx - dx*fz
    pz = dx*fy - dy*fx

    batch.add(MESH_TEE_BODY, _basis_matrix((fx, fy, fz), (px, py, pz), (dx, dy, dz), (x, y, z)), color)

    # Inline flanges (parent colour)
    draw_flange(batch, color, x - TEE_STUB*dx, y - TEE_STUB*dy, z - TEE_STUB*dz, d_along)
    draw_flange(batch, color, x + TEE_STUB*dx, y + TEE_STUB*dy, z + TEE_STUB*dz, d_along)
    # Branch flange — inner half in parent colour, outer half in child colour.
    draw_flange(batch, color, x + TEE_STUB*fx, y + TEE_STUB*fy, z + TEE_STUB*fz, fork_dir,
                split_color=fork_color)


def draw_valve(batch, color, x, y, z, d_along):
    """Gate valve: spherical body + flange collars + stem + handwheel."""
    if d_along is None:
        return
    dx, dy, dz = d_along
    p, q = _two_perps(d_along)
    batch.add(MESH_VALVE_BODY, _basis_matrix(p, q, d_along, (x, y, z)), color)
    # Flange collars where the pipe enters/exits the body
    draw_flange(batch, color, x - VALVE_TRIM*dx, y - VALVE_TRIM*dy, z - VALVE_TRIM*dz, d_along)
    draw_flange(batch, color, x + VALVE_TRIM*dx, y + VALVE_TRIM*dy, z + VALVE_TRIM*dz, d_along)


def draw_elbow(batch, color, x, y, z, d_in, d_out):
    """Quarter-torus plumbing elbow centred on joint (x,y,z).

    Arc spans from (P - R*d_in) to (P + R*d_out), sweeping 90°.
    Cylinders at turn joints must be trimmed by R at each end to meet cleanly.
    """
    # Bend-plane normal (constant across the arc)
    tx = d_in[1]*d_out[2] - d_in[2]*d_out[1]
    ty = d_in[2]*d_out[0] - d_in[0]*d_out[2]
    tz = d_in[0]*d_out[1] - d_in[1]*d_out[0]
    # Columns map canonical (-X, +Y, -Z) → (d_in, d_out, t):
    #   M @ (-1,0,0) = -col0 = d_in   →  col0 = -d_in
    #   M @ ( 0,1,0) =  col1 = d_out
    #   M @ ( 0,0,-1)= -col2 = t      →  col2 = -t
    batch.add(MESH_ELBOW, _basis_matrix(
        (-d_in[0], -d_in[1], -d_in[2]),
        ( d_out[0], d_out[1], d_out[2]),
        (-tx, -ty, -tz),
        (x, y, z),
    ), color)



# ── Pipe ───────────────────────────────────────────────────────────────────────
class Pipe:
    """A single growing pipe.

    joints: list of Joint namedtuples (wx, wy, wz, d_arrive, teapot, tsize,
    valve, flange, fork_dir, fork_color). d_arrive is the grid direction used
    to arrive at that joint (None for the starting joint of a normal pipe,
    fork_dir for the starting joint of a fork child).
    """

    def __init__(self, occupied, color):
        self.color = color
        self.alive = False
        self._init_gpu_cache()
        # Bumped on any self.joints mutation; the buffer key includes it so a
        # late edit (e.g. fork_color patched into a dead pipe's joint)
        # forces a rebuild even if length and use_elbows didn't change.
        self._joints_gen       = 0
        for _ in range(500):
            x, y, z = (random.randrange(GRID) for _ in range(3))
            if (x, y, z) not in occupied:
                self.gx, self.gy, self.gz = x, y, z
                self.dir   = random.choice(DIRS6)
                self.alive = True
                occupied.add((x, y, z))
                wx, wy, wz = cell_world(x, y, z)
                self.joints = [Joint(wx, wy, wz, None, False, 0.0, False, False, None, None)]
                self._joints_gen = 1
                self._bbox_min = [wx - BBOX_PAD, wy - BBOX_PAD, wz - BBOX_PAD]
                self._bbox_max = [wx + BBOX_PAD, wy + BBOX_PAD, wz + BBOX_PAD]
                self.is_fork             = False
                self.steps_left          = 0     # unused for normal pipes
                self.pending_fork        = None
                self.pending_fork_joint_idx = None
                self._fork_reserved      = None  # unused for normal pipes
                return

    def step(self, occupied):
        if not self.alive:
            return False
        if self.is_fork and self.steps_left <= 0:
            self.alive = False
            return False
        opp = OPPOSITE[self.dir]
        sx, sy, sz = self.gx+self.dir[0], self.gy+self.dir[1], self.gz+self.dir[2]
        can_straight = (
            0 <= sx < GRID and 0 <= sy < GRID and 0 <= sz < GRID
            and ((sx, sy, sz) not in occupied
                 or (sx, sy, sz) == self._fork_reserved)
        )
        self._fork_reserved = None  # reservation consumed after first step check
        turns = [
            d for d in DIRS6
            if d != self.dir and d != opp
            and 0 <= self.gx+d[0] < GRID
            and 0 <= self.gy+d[1] < GRID
            and 0 <= self.gz+d[2] < GRID
            and (self.gx+d[0], self.gy+d[1], self.gz+d[2]) not in occupied
        ]
        if not can_straight and not turns:
            self.alive = False
            return False

        old_dir = self.dir
        # Fork children must go straight on their first step so the branch
        # cylinder exits the T/Y fitting correctly before any turn.
        force_straight = self.is_fork and len(self.joints) == 1 and can_straight
        new_dir = (self.dir
                   if force_straight or (can_straight and (not turns or random.random() < 0.78))
                   else random.choice(turns))
        self.dir = new_dir
        self.gx += new_dir[0];  self.gy += new_dir[1];  self.gz += new_dir[2]
        occupied.add((self.gx, self.gy, self.gz))
        if self.is_fork:
            self.steps_left -= 1
        turning = (new_dir != old_dir)
        # Suppress bulky fittings on the fork child's first step: the T-junction
        # branch flange already occupies that space and a valve/flange there would
        # overlap it in a different colour, causing z-fighting.
        fork_first_step = self.is_fork and len(self.joints) == 1
        teapot  = not fork_first_step and turning and random.random() < TEAPOT_CHANCE
        tsize   = random.uniform(0.45, 0.55) if teapot else 0.0
        valve   = not fork_first_step and not turning and not teapot and random.random() < VALVE_CHANCE
        flange  = not fork_first_step and not turning and not teapot and not valve and random.random() < FLANGE_CHANCE
        fork_dir = None
        if not turning and not teapot and not valve and not flange and random.random() < FORK_CHANCE:
            perp = [
                d for d in DIRS6
                if d != new_dir and d != OPPOSITE[new_dir]
                and 0 <= self.gx+d[0] < GRID
                and 0 <= self.gy+d[1] < GRID
                and 0 <= self.gz+d[2] < GRID
                and (self.gx+d[0], self.gy+d[1], self.gz+d[2]) not in occupied
            ]
            if perp:
                fork_dir = random.choice(perp)
        self.joints.append(Joint(*cell_world(self.gx, self.gy, self.gz), new_dir, teapot, tsize, valve, flange, fork_dir, None))
        self._joints_gen += 1
        jwx, jwy, jwz = self.joints[-1].wx, self.joints[-1].wy, self.joints[-1].wz
        if jwx - BBOX_PAD < self._bbox_min[0]: self._bbox_min[0] = jwx - BBOX_PAD
        if jwy - BBOX_PAD < self._bbox_min[1]: self._bbox_min[1] = jwy - BBOX_PAD
        if jwz - BBOX_PAD < self._bbox_min[2]: self._bbox_min[2] = jwz - BBOX_PAD
        if jwx + BBOX_PAD > self._bbox_max[0]: self._bbox_max[0] = jwx + BBOX_PAD
        if jwy + BBOX_PAD > self._bbox_max[1]: self._bbox_max[1] = jwy + BBOX_PAD
        if jwz + BBOX_PAD > self._bbox_max[2]: self._bbox_max[2] = jwz + BBOX_PAD
        if fork_dir is not None:
            self.pending_fork = Pipe._make_fork(self.gx, self.gy, self.gz, fork_dir, occupied)
            self.pending_fork_joint_idx = len(self.joints) - 1
        return True

    @classmethod
    def _make_fork(cls, gx, gy, gz, fork_dir, occupied):
        """Create a fork-child pipe at (gx,gy,gz) heading in fork_dir.
        Reserves the fork's first target cell in occupied so no other pipe
        can claim it before the fork takes its first step.
        The caller must assign .color before growing or drawing."""
        p = cls.__new__(cls)
        p.alive       = True
        p.is_fork     = True
        p.pending_fork        = None
        p.pending_fork_joint_idx = None
        p.steps_left  = random.randint(FORK_STEPS_MIN, FORK_STEPS_MAX)
        p.gx, p.gy, p.gz = gx, gy, gz
        p.dir         = fork_dir
        wx, wy, wz    = cell_world(gx, gy, gz)
        p.joints      = [Joint(wx, wy, wz, fork_dir, False, 0.0, False, False, None, None)]
        p.color       = None   # assigned by main loop
        p._init_gpu_cache()
        p._joints_gen       = 1
        p._bbox_min = [wx - BBOX_PAD, wy - BBOX_PAD, wz - BBOX_PAD]
        p._bbox_max = [wx + BBOX_PAD, wy + BBOX_PAD, wz + BBOX_PAD]
        # Reserve the fork's first target cell immediately
        fx, fy, fz = fork_dir
        reserved = (gx + fx, gy + fy, gz + fz)
        occupied.add(reserved)
        p._fork_reserved = reserved
        return p

    def _is_elbow(self, j):
        """True if joint j gets a torus elbow (interior turn, elbows on, no teapot/valve/fork)."""
        n = len(self.joints)
        if not use_elbows or j <= 0 or j >= n - 1:
            return False
        jt = self.joints[j]
        if jt.fork_dir is not None:
            return False   # fork joints are T fittings, never elbows
        d_out = self.joints[j + 1].d_arrive
        return not jt.teapot and not jt.valve and jt.d_arrive is not None and d_out is not None and jt.d_arrive != d_out

    def _init_gpu_cache(self):
        self._vbo          = None
        self._vertex_count = 0
        self._teapots      = []
        self._vbo_key      = None
        self._joint_cache  = []   # per joint: (inputs, Batch)

    def build_geometry(self):
        """Vertex array and teapot list for the whole pipe (no GL calls).

        A joint's shape depends only on itself and its two neighbours, so
        joints whose inputs are unchanged are reused: growing by one step
        recomputes just the end of the pipe.
        """
        n = len(self.joints)
        del self._joint_cache[n:]
        for i in range(n):
            inputs = (use_elbows, self.color,
                      self.joints[i - 1] if i > 0 else None,
                      self.joints[i],
                      self.joints[i + 1] if i + 1 < n else None)
            if i < len(self._joint_cache) and self._joint_cache[i][0] == inputs:
                continue
            batch = Batch()
            self._draw_joint(batch, i)
            if batch.parts:
                batch.parts = [batch.vertices()]
            if i < len(self._joint_cache):
                self._joint_cache[i] = (inputs, batch)
            else:
                self._joint_cache.append((inputs, batch))
        parts = [part for _, batch in self._joint_cache for part in batch.parts]
        teapots = [t for _, batch in self._joint_cache for t in batch.teapots]
        vertices = np.concatenate(parts) if parts else np.empty((0, 9), dtype=np.float32)
        return vertices, teapots

    def draw(self):
        if not self.joints:
            return
        key = (use_elbows, self.color, len(self.joints), self._joints_gen)
        if key != self._vbo_key:
            vertices, self._teapots = self.build_geometry()
            if self._vbo is None:
                self._vbo = glGenBuffers(1)
            glBindBuffer(GL_ARRAY_BUFFER, self._vbo)
            glBufferData(GL_ARRAY_BUFFER, vertices.nbytes, vertices, GL_STATIC_DRAW)
            self._vertex_count = len(vertices)
            self._vbo_key = key
        if self._vertex_count:
            stride = 9 * 4
            glBindBuffer(GL_ARRAY_BUFFER, self._vbo)
            for array in (GL_VERTEX_ARRAY, GL_NORMAL_ARRAY, GL_COLOR_ARRAY):
                glEnableClientState(array)
            glVertexPointer(3, GL_FLOAT, stride, ctypes.c_void_p(0))
            glNormalPointer(GL_FLOAT, stride, ctypes.c_void_p(3 * 4))
            glColorPointer(3, GL_FLOAT, stride, ctypes.c_void_p(6 * 4))
            glDrawArrays(GL_TRIANGLES, 0, self._vertex_count)
            for array in (GL_VERTEX_ARRAY, GL_NORMAL_ARRAY, GL_COLOR_ARRAY):
                glDisableClientState(array)
            glBindBuffer(GL_ARRAY_BUFFER, 0)
        for matrix, color in self._teapots:
            glColor3f(*color)
            glPushMatrix()
            glMultMatrixf(matrix)
            glCallList(_DL_TEAPOT)
            glPopMatrix()

    def free_buffers(self):
        if self._vbo is not None:
            glDeleteBuffers(1, [self._vbo])
        self._init_gpu_cache()

    def _draw_joint(self, batch, i):
        """Add joint i, and the straight run leading to it, to batch."""
        color = self.color
        n = len(self.joints)
        R = ELBOW_BEND_R
        jt = self.joints[i]
        wx, wy, wz = jt.wx, jt.wy, jt.wz
        d_arrive = jt.d_arrive
        # Cylinder from previous joint to this one, trimmed where elbows/teapots/valves sit
        if i > 0:
            pj = self.joints[i - 1]
            px, py, pz = pj.wx, pj.wy, pj.wz
            # Trim start away from previous joint
            if self._is_elbow(i - 1):
                px += ELBOW_FLANGE_R * d_arrive[0]
                py += ELBOW_FLANGE_R * d_arrive[1]
                pz += ELBOW_FLANGE_R * d_arrive[2]
            elif pj.teapot:
                px += TEAPOT_TRIM * d_arrive[0]
                py += TEAPOT_TRIM * d_arrive[1]
                pz += TEAPOT_TRIM * d_arrive[2]
            elif pj.valve:
                px += VALVE_TRIM * d_arrive[0]
                py += VALVE_TRIM * d_arrive[1]
                pz += VALVE_TRIM * d_arrive[2]
            elif self.is_fork and i == 1:
                # Start past the branch flange on the T-fitting.
                # Always use fork_dir (joints[0].d_arrive), not the current d_arrive,
                # in case the fork turned on its first step.
                trim = TEE_STUB + FLANGE_THICK / 2
                fd = self.joints[0].d_arrive
                px += trim * fd[0]
                py += trim * fd[1]
                pz += trim * fd[2]
            # Trim end away from this joint
            ewx, ewy, ewz = wx, wy, wz
            if self._is_elbow(i):
                ewx -= ELBOW_FLANGE_R * d_arrive[0]
                ewy -= ELBOW_FLANGE_R * d_arrive[1]
                ewz -= ELBOW_FLANGE_R * d_arrive[2]
            elif jt.teapot:
                ewx -= TEAPOT_TRIM * d_arrive[0]
                ewy -= TEAPOT_TRIM * d_arrive[1]
                ewz -= TEAPOT_TRIM * d_arrive[2]
            elif jt.valve:
                ewx -= VALVE_TRIM * d_arrive[0]
                ewy -= VALVE_TRIM * d_arrive[1]
                ewz -= VALVE_TRIM * d_arrive[2]
            # Only draw if the endpoint is still ahead of the start in the
            # travel direction — two consecutive elbows 1 cell apart trim
            # 2*ELBOW_FLANGE_R=1.30 off a 1.0-unit segment, making ewx pass
            # px, which would produce a backwards cylinder through the fittings.
            rdx = ewx - px; rdy = ewy - py; rdz = ewz - pz
            if rdx*d_arrive[0] + rdy*d_arrive[1] + rdz*d_arrive[2] > 1e-6:
                draw_cylinder(batch, color, px, py, pz, ewx, ewy, ewz)

        # Joint piece
        if jt.teapot:
            draw_teapot(batch, color, wx, wy, wz, jt.tsize)
        elif jt.valve:
            draw_valve(batch, color, wx, wy, wz, d_arrive)
        elif use_elbows and 0 < i < n - 1:
            d_in  = d_arrive
            d_out = self.joints[i + 1].d_arrive
            if jt.fork_dir is not None:
                # Fork always wins — draw T fitting regardless of whether the pipe
                # also turns at this joint (the T body hides any cylinder overlap)
                draw_tee(batch, color, wx, wy, wz, d_arrive, jt.fork_dir, jt.fork_color)
            elif d_in is not None and d_in != d_out:
                draw_elbow(batch, color, wx, wy, wz, d_in, d_out)
                # Short tangent stubs from arc endpoints out to flange positions
                ain  = (wx - R*d_in[0],           wy - R*d_in[1],           wz - R*d_in[2])
                aout = (wx + R*d_out[0],           wy + R*d_out[1],           wz + R*d_out[2])
                fin  = (wx - ELBOW_FLANGE_R*d_in[0],  wy - ELBOW_FLANGE_R*d_in[1],  wz - ELBOW_FLANGE_R*d_in[2])
                fout = (wx + ELBOW_FLANGE_R*d_out[0], wy + ELBOW_FLANGE_R*d_out[1], wz + ELBOW_FLANGE_R*d_out[2])
                draw_cylinder(batch, color, *ain, *fin)
                draw_cylinder(batch, color, *aout, *fout)
                draw_flange(batch, color, *fin, d_in)
                draw_flange(batch, color, *fout, d_out)
            elif jt.flange:
                draw_flange(batch, color, wx, wy, wz, d_arrive)
        elif self.is_fork and i == 0:
            pass   # T-fitting drawn by parent covers this point; draw nothing
        elif use_elbows and i == 0 and n > 1 and not self.is_fork:
            d_out = self.joints[1].d_arrive
            draw_end_cap(batch, color, wx, wy, wz, tuple(-v for v in d_out))
        elif use_elbows and i == n - 1 and d_arrive is not None:
            draw_end_cap(batch, color, wx, wy, wz, d_arrive)
        else:
            draw_sphere(batch, color, wx, wy, wz)   # ball joint or end cap


# ── GL setup ───────────────────────────────────────────────────────────────────
def setup_gl(w, h):
    glEnable(GL_DEPTH_TEST)
    glEnable(GL_LIGHTING)
    glEnable(GL_LIGHT0)
    glEnable(GL_LIGHT1)
    glEnable(GL_NORMALIZE)
    glEnable(GL_COLOR_MATERIAL)
    glColorMaterial(GL_FRONT_AND_BACK, GL_AMBIENT_AND_DIFFUSE)
    glShadeModel(GL_SMOOTH)

    # Key light (upper-front) — bright with a warm specular tint
    glLightfv(GL_LIGHT0, GL_POSITION, [ 1.2,  2.2,  1.8, 0.0])
    glLightfv(GL_LIGHT0, GL_DIFFUSE,  [ 1.0,  1.0,  1.0, 1.0])
    glLightfv(GL_LIGHT0, GL_SPECULAR, [ 1.0,  0.96, 0.90, 1.0])  # warm highlight
    glLightfv(GL_LIGHT0, GL_AMBIENT,  [0.10, 0.10, 0.10, 1.0])   # lower = deeper shadows

    # Fill light (lower-back) — cool tint, soft specular for edge definition
    glLightfv(GL_LIGHT1, GL_POSITION, [-1.2, -1.0, -1.8, 0.0])
    glLightfv(GL_LIGHT1, GL_DIFFUSE,  [0.28, 0.30, 0.35, 1.0])   # slightly cool
    glLightfv(GL_LIGHT1, GL_SPECULAR, [0.12, 0.12, 0.15, 1.0])   # faint back-specular

    glClearColor(0.0, 0.0, 0.0, 1.0)
    glMatrixMode(GL_PROJECTION)
    glLoadIdentity()
    gluPerspective(55, w / h, 0.1, 200)
    glMatrixMode(GL_MODELVIEW)

    # Tight, bright specular — gives that shiny-plastic retro look. Ambient and
    # diffuse follow the per-vertex colour through GL_COLOR_MATERIAL.
    glMaterialfv(GL_FRONT_AND_BACK, GL_SPECULAR,  [0.95, 0.92, 0.88, 1.0])
    glMaterialf (GL_FRONT_AND_BACK, GL_SHININESS, 92.0)

    build_teapot_list()


def apply_render_mode():
    if render_mode == MODE_SMOOTH:
        glPolygonMode(GL_FRONT_AND_BACK, GL_FILL)
        glShadeModel(GL_SMOOTH)
        glEnable(GL_LIGHTING)
    elif render_mode == MODE_FLAT:
        glPolygonMode(GL_FRONT_AND_BACK, GL_FILL)
        glShadeModel(GL_FLAT)
        glEnable(GL_LIGHTING)
    else:  # wireframe
        glPolygonMode(GL_FRONT_AND_BACK, GL_LINE)
        glDisable(GL_LIGHTING)


def draw_fade_overlay(alpha):
    """Black full-screen quad blended over the scene — used for the reset fade."""
    glPushAttrib(GL_ENABLE_BIT | GL_COLOR_BUFFER_BIT | GL_CURRENT_BIT)

    glMatrixMode(GL_PROJECTION)
    glPushMatrix()
    glLoadIdentity()
    glOrtho(-1, 1, -1, 1, -1, 1)
    glMatrixMode(GL_MODELVIEW)
    glPushMatrix()
    glLoadIdentity()

    glDisable(GL_LIGHTING)
    glDisable(GL_DEPTH_TEST)
    glEnable(GL_BLEND)
    glBlendFunc(GL_SRC_ALPHA, GL_ONE_MINUS_SRC_ALPHA)
    glColor4f(0.0, 0.0, 0.0, alpha)
    glBegin(GL_QUADS)
    glVertex2f(-1, -1);  glVertex2f(1, -1)
    glVertex2f( 1,  1);  glVertex2f(-1, 1)
    glEnd()

    glMatrixMode(GL_PROJECTION)
    glPopMatrix()
    glMatrixMode(GL_MODELVIEW)
    glPopMatrix()

    glPopAttrib()


# ── Main ───────────────────────────────────────────────────────────────────────
def main():
    global render_mode, use_elbows

    pygame.init()
    glutInit()
    W, H = 1280, 720
    pygame.display.set_mode((W, H), DOUBLEBUF | OPENGL)
    BASE_CAPTION = "3D Pipes  –  S: shading  E: elbows  ESC: quit"
    pygame.display.set_caption(BASE_CAPTION)
    setup_gl(W, H)

    camera       = Camera()
    clock        = pygame.time.Clock()
    total        = GRID ** 3
    step_ms      = 1000 // STEPS_PER_SEC
    last_step    = pygame.time.get_ticks()
    last_frame_t = pygame.time.get_ticks()
    last_fps_update = pygame.time.get_ticks()

    all_pipes    = []   # every pipe ever spawned this session (active + dead)
    active_pipes = []   # pipes currently growing (includes forks)
    occupied     = set()
    prev_color   = None
    reset_at     = None  # ticks timestamp when reset should fire (None = not pending)

    def pick_color():
        nonlocal prev_color
        pool = [c for c in COLORS if c != prev_color]
        c = random.choice(pool)
        prev_color = c
        return c

    def spawn_pipe():
        p = Pipe(occupied, pick_color())
        if p.alive:
            all_pipes.append(p)
            active_pipes.append(p)

    def reset():
        nonlocal all_pipes, occupied
        for p in all_pipes:
            p.free_buffers()
        all_pipes    = []
        occupied     = set()
        active_pipes.clear()
        spawn_pipe()

    reset()

    running = True
    while running:
        now = pygame.time.get_ticks()
        dt  = (now - last_frame_t) / 1000.0
        last_frame_t = now

        for event in pygame.event.get():
            if event.type == pygame.QUIT:
                running = False
            elif event.type == pygame.KEYDOWN:
                if   event.key == pygame.K_ESCAPE: running = False
                elif event.key == pygame.K_s:      render_mode = (render_mode + 1) % 3
                elif event.key == pygame.K_e:      use_elbows  = not use_elbows

        # ── Grow (suppressed during reset pause) ──────────────────────────────
        if reset_at is None and now - last_step >= step_ms:
            last_step = now
            for pipe in list(active_pipes):
                if not pipe.alive:
                    continue
                prev_dir = pipe.dir
                pipe.step(occupied)
                # Brief hesitation after a turn — roughly 30% of the time
                if pipe.alive and pipe.dir != prev_dir:
                    if random.random() < 0.30:
                        last_step += step_ms
                # Collect any fork spawned this step (honour MAX_PIPES cap)
                if pipe.pending_fork is not None:
                    fork = pipe.pending_fork
                    pipe.pending_fork = None
                    if len(active_pipes) < MAX_PIPES:
                        fork_color = pick_color()
                        fork.color = fork_color
                        # Patch fork_color into the parent joint so draw_tee can use it
                        jidx = getattr(pipe, 'pending_fork_joint_idx', None)
                        if jidx is not None and jidx < len(pipe.joints):
                            pipe.joints[jidx] = pipe.joints[jidx]._replace(fork_color=fork_color)
                            pipe._joints_gen += 1
                        all_pipes.append(fork)
                        active_pipes.append(fork)
            active_pipes[:] = [p for p in active_pipes if p.alive]
            if not active_pipes:
                if len(occupied) >= total * FILL_RESET:
                    reset_at = now + RESET_PAUSE_MS   # schedule fade + reset
                else:
                    spawn_pipe()

        # ── Render ─────────────────────────────────────────────────────────────
        camera.update(dt)
        apply_render_mode()
        glClear(GL_COLOR_BUFFER_BIT | GL_DEPTH_BUFFER_BIT)
        camera.apply()
        frustum = extract_frustum_planes()
        for p in all_pipes:
            if aabb_outside_frustum(p._bbox_min, p._bbox_max, frustum):
                continue
            p.draw()

        # Fade overlay + deferred reset
        if reset_at is not None:
            elapsed = now - (reset_at - RESET_PAUSE_MS)
            alpha   = smoothstep(min(elapsed / RESET_PAUSE_MS, 1.0)) * 0.88
            draw_fade_overlay(alpha)
            if now >= reset_at:
                reset()
                reset_at = None
        pygame.display.flip()
        clock.tick(60)
        if now - last_fps_update >= 500:
            pygame.display.set_caption(f"{BASE_CAPTION}  –  {clock.get_fps():.1f} FPS")
            last_fps_update = now

    pygame.quit()
    sys.exit()


if __name__ == "__main__":
    main()
