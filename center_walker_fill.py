#!/usr/bin/env python3
# Diffusion-like center walker fill:
# start from one lit center pixel, then keep a walker moving and painting as it finds unlit pixels.

import argparse
import colorsys
import random
import sys
import time

import pygame

DEFAULT_WIDTH, DEFAULT_HEIGHT = 800, 600
DEFAULT_STEPS_PER_FRAME = 20000
DEFAULT_FPS = 60
TITLE_UPDATE_INTERVAL = 0.25

WALK_STEP_CHOICES_8 = (
    (-1, -1), (0, -1), (1, -1),
    (-1, 0),           (1, 0),
    (-1, 1),  (0, 1),  (1, 1),
)
WALK_STEP_CHOICES_4 = (
    (0, -1),
    (-1, 0), (1, 0),
    (0, 1),
)

RED = (220, 40, 40)
WHITE = (255, 255, 255)
BLACK = (0, 0, 0)
BASE_PALETTE = (
    (255, 80, 80),
    (255, 170, 80),
    (255, 230, 80),
    (150, 255, 90),
    (90, 230, 255),
    (120, 170, 255),
    (200, 120, 255),
    (255, 120, 200),
)


def idx_of(x, y, w):
    return y * w + x


def color_for_shell(shell, radius, palette):
    if radius <= 0:
        return palette[0]
    idx = int((shell / radius) * (len(palette) - 1))
    if idx < 0:
        idx = 0
    if idx >= len(palette):
        idx = len(palette) - 1
    return palette[idx]


def generate_palette():
    start_hue = random.uniform(0.0, 360.0)
    hue_step = random.uniform(18.0, 52.0)
    sat = random.uniform(0.55, 0.90)
    val_start = random.uniform(0.72, 0.92)
    val_end = random.uniform(0.85, 1.00)
    out = []
    for i in range(8):
        t = i / 7.0
        hue = (start_hue + hue_step * i) % 360.0
        val = val_start + (val_end - val_start) * t
        r, g, b = colorsys.hsv_to_rgb(hue / 360.0, sat, val)
        out.append((int(r * 255), int(g * 255), int(b * 255)))
    return tuple(out)


def build_circle_mask(w, h):
    cx, cy = w // 2, h // 2
    radius = min(w, h) // 2 - 20
    r2 = radius * radius
    inner2 = max(0, radius - 2) ** 2

    in_circle = bytearray(w * h)
    boundary_mask = bytearray(w * h)
    shell_of_i = [-1] * (w * h)
    circle_pixels = []
    boundary_pixels = []

    for y in range(h):
        dy = y - cy
        dy2 = dy * dy
        for x in range(w):
            dx = x - cx
            d2 = dx * dx + dy2
            if d2 <= r2:
                i = idx_of(x, y, w)
                in_circle[i] = 1
                circle_pixels.append(i)
                shell = int(d2 ** 0.5)
                if shell > radius:
                    shell = radius
                shell_of_i[i] = shell
                if d2 >= inner2:
                    boundary_mask[i] = 1
                    boundary_pixels.append(i)
    return cx, cy, radius, in_circle, boundary_mask, shell_of_i, circle_pixels, boundary_pixels


def parse_args():
    p = argparse.ArgumentParser(description="Center-walker circle fill.")
    p.add_argument("--width", type=int, default=DEFAULT_WIDTH)
    p.add_argument("--height", type=int, default=DEFAULT_HEIGHT)
    p.add_argument("--dirs", type=int, choices=(4, 8), default=8)
    p.add_argument("--color", action=argparse.BooleanOptionalAction, default=True)
    p.add_argument("--palette-mode", choices=("fixed", "random"), default="random")
    p.add_argument("--steps-per-frame", type=int, default=DEFAULT_STEPS_PER_FRAME)
    p.add_argument("--fps", type=int, default=DEFAULT_FPS, help="0 = uncapped")
    p.add_argument("--render-every", type=int, default=1)
    p.add_argument("--max-walk-steps", type=int, default=0, help="0 disables")
    p.add_argument(
        "--momentum",
        type=float,
        default=0.90,
        help="Probability to keep current direction (0..1, higher = longer streaks)",
    )
    args = p.parse_args()
    argv = sys.argv[1:]
    width_set = any(a == "--width" or a.startswith("--width=") for a in argv)
    height_set = any(a == "--height" or a.startswith("--height=") for a in argv)
    if width_set != height_set:
        p.error("--width and --height must be provided together (or neither).")
    return args


def main():
    args = parse_args()
    width = max(100, args.width)
    height = max(100, args.height)
    dirs = args.dirs
    steps_per_frame = max(1, args.steps_per_frame)
    fps_cap = max(0, args.fps)
    render_every = max(1, args.render_every)
    max_walk_steps = max(0, args.max_walk_steps)
    momentum = min(1.0, max(0.0, args.momentum))
    walk_steps = WALK_STEP_CHOICES_4 if dirs == 4 else WALK_STEP_CHOICES_8

    pygame.init()
    screen = pygame.display.set_mode((width, height), pygame.RESIZABLE)
    clock = pygame.time.Clock()

    def reset_run():
        nonlocal width, height, palette
        screen.fill(BLACK)
        (
            cx,
            cy,
            radius,
            in_circle,
            boundary_mask,
            shell_of_i,
            circle_pixels,
            boundary_pixels,
        ) = build_circle_mask(width, height)
        for i in boundary_pixels:
            x = i % width
            y = i // width
            screen.set_at((x, y), RED)
        lit = bytearray(width * height)
        center_i = idx_of(cx, cy, width)
        lit[center_i] = 1
        screen.set_at((cx, cy), WHITE)
        palette = generate_palette() if args.palette_mode == "random" else BASE_PALETTE
        return (
            cx,
            cy,
            radius,
            in_circle,
            boundary_mask,
            shell_of_i,
            circle_pixels,
            lit,
            center_i,
            len(circle_pixels) - 1,
        )

    palette = BASE_PALETTE
    (
        cx,
        cy,
        radius,
        in_circle,
        _boundary_mask,
        shell_of_i,
        _circle_pixels,
        lit,
        center_i,
        unlit_left,
    ) = reset_run()

    walker_i = None
    walker_steps = 0
    walker_dir = None
    done = False
    start_time = time.perf_counter()
    frame_no = 0
    next_title_at = 0.0

    running = True
    while running:
        resize_to = None
        for e in pygame.event.get():
            if e.type == pygame.QUIT:
                running = False
            elif e.type in (pygame.VIDEORESIZE, pygame.WINDOWSIZECHANGED):
                new_w = max(100, int(getattr(e, "w", getattr(e, "x", width))))
                new_h = max(100, int(getattr(e, "h", getattr(e, "y", height))))
                if (new_w, new_h) != (width, height):
                    resize_to = (new_w, new_h)
            elif e.type == pygame.KEYDOWN:
                if e.key in (pygame.K_ESCAPE, pygame.K_q):
                    running = False
                elif done:
                    (
                        cx,
                        cy,
                        radius,
                        in_circle,
                        _boundary_mask,
                        shell_of_i,
                        _circle_pixels,
                        lit,
                        center_i,
                        unlit_left,
                    ) = reset_run()
                    walker_i = None
                    walker_steps = 0
                    walker_dir = None
                    done = False
                    start_time = time.perf_counter()

        if not running:
            break

        if resize_to is not None:
            width, height = resize_to
            screen = pygame.display.set_mode((width, height), pygame.RESIZABLE)
            (
                cx,
                cy,
                radius,
                in_circle,
                _boundary_mask,
                shell_of_i,
                _circle_pixels,
                lit,
                center_i,
                unlit_left,
            ) = reset_run()
            walker_i = None
            walker_steps = 0
            walker_dir = None
            done = False
            start_time = time.perf_counter()

        if not done:
            w = width
            h = height
            for _ in range(steps_per_frame):
                if walker_i is None:
                    walker_i = center_i
                    walker_steps = 0
                    walker_dir = random.choice(walk_steps)

                x = walker_i % w
                y = walker_i // w

                moved = False
                for _ in range(len(walk_steps)):
                    if walker_dir is None or random.random() > momentum:
                        walker_dir = random.choice(walk_steps)
                    dx, dy = walker_dir
                    nx, ny = x + dx, y + dy
                    if 0 <= nx < w and 0 <= ny < h:
                        ni = idx_of(nx, ny, w)
                        if in_circle[ni]:
                            walker_i = ni
                            walker_steps += 1
                            moved = True
                            if lit[ni] == 0:
                                lit[ni] = 1
                                unlit_left -= 1
                                color = (
                                    color_for_shell(shell_of_i[ni], radius, palette)
                                    if args.color
                                    else WHITE
                                )
                                screen.set_at((nx, ny), color)
                                if unlit_left <= 0:
                                    done = True
                                break
                            break
                    # Could not take that step; try a fresh heading.
                    walker_dir = random.choice(walk_steps)
                if not moved:
                    walker_i = None
                    walker_steps = 0
                    walker_dir = None
                if max_walk_steps > 0 and walker_steps >= max_walk_steps:
                    walker_i = None
                    walker_steps = 0
                    walker_dir = None
                if done:
                    break

        frame_no += 1
        now = time.perf_counter()
        if now >= next_title_at:
            elapsed = now - start_time
            state = "Done" if done else "Filling"
            pygame.display.set_caption(
                f"{state} | Time {elapsed:0.1f}s | Remaining {unlit_left} | FPS {clock.get_fps():5.1f}"
            )
            next_title_at = now + TITLE_UPDATE_INTERVAL

        if frame_no % render_every == 0 or done:
            pygame.display.flip()
        if fps_cap > 0:
            clock.tick(fps_cap)
        else:
            clock.tick(0)

    pygame.quit()


if __name__ == "__main__":
    main()
