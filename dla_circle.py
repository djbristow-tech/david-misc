#!/usr/bin/env python3
# Diffusion-limited aggregation (DLA) grows clusters by random walkers sticking on contact.
# See: https://en.wikipedia.org/wiki/Diffusion-limited_aggregation

import atexit
import argparse
import colorsys
import math
import os
import random
import signal
import sys
import time

# -------- Tunables --------
DEFAULT_WIDTH, DEFAULT_HEIGHT = 800, 600
WIDTH, HEIGHT = DEFAULT_WIDTH, DEFAULT_HEIGHT
DEFAULT_FPS = 60
DEFAULT_STEPS_PER_FRAME = 4000
SIM_STEP_CHUNK = 20000
TITLE_UPDATE_INTERVAL = 0.25
START_HIT_STREAK_LIMIT = 1000
WALK_STEP_CHOICES_8 = (
    (-1, -1), (0, -1), (1, -1),
    (-1,  0),          (1,  0),
    (-1,  1), (0,  1), (1,  1),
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
pygame = None


def idx_of(x, y):
    return y * WIDTH + x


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


def save_png(surface, elapsed_seconds=None, lit_count=None, options_text=None):
    ts = time.strftime("%Y%m%d-%H%M%S")
    fname = f"dla_circle_{ts}.png"
    out = surface.copy()
    if elapsed_seconds is not None or lit_count is not None or options_text:
        parts = [f"{out.get_width()}x{out.get_height()}"]
        if elapsed_seconds is not None:
            parts.append(f"Time {format_duration(elapsed_seconds)}")
        if lit_count is not None:
            parts.append(f"Lit {lit_count}")
        lines = [" | ".join(parts)]
        if options_text:
            lines.append(options_text)
        font = pygame.font.SysFont(None, 20)
        rendered = [font.render(line, True, WHITE, BLACK) for line in lines]
        block_h = sum(t.get_height() for t in rendered)
        footer_h = block_h + 8
        composed = pygame.Surface((out.get_width(), out.get_height() + footer_h))
        composed.fill(BLACK)
        composed.blit(out, (0, 0))
        y = out.get_height() + 4
        for text in rendered:
            composed.blit(text, (4, y))
            y += text.get_height()
        out = composed
    pygame.image.save(out, fname)
    print("Saved", fname)


def render_surface_from_lit(lit, boundary_pixels):
    out = pygame.Surface((WIDTH, HEIGHT))
    out.fill(BLACK)
    for i in boundary_pixels:
        x = i % WIDTH
        y = i // WIDTH
        out.set_at((x, y), RED)
    for i, v in enumerate(lit):
        if v:
            x = i % WIDTH
            y = i // WIDTH
            out.set_at((x, y), WHITE)
    return out


def format_duration(seconds):
    total = max(0, int(seconds))
    h = total // 3600
    m = (total % 3600) // 60
    s = total % 60
    if h > 0:
        return f"{h:02d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def update_title(fps, lit_count, paused, elapsed_seconds, saved_recent):
    elapsed_text = format_duration(elapsed_seconds)
    if paused:
        pygame.display.set_caption(
            f"Done. Time: {elapsed_text} | Lit pixels: {lit_count} | ESC/Q quit, S save"
        )
    else:
        pygame.display.set_caption(
            f"Growing... Time: {elapsed_text} | Lit pixels: {lit_count} | FPS: {fps:5.1f} | ESC/Q quit, S save"
        )


def safe_fps(clock):
    fps = float(clock.get_fps())
    if not math.isfinite(fps) or fps < 0.0:
        return 0.0
    return fps


def build_circle_mask(cx, cy, radius):
    in_circle = bytearray(WIDTH * HEIGHT)
    boundary_mask = bytearray(WIDTH * HEIGHT)
    shell_of_i = [-1] * (WIDTH * HEIGHT)
    circle_pixels = []
    boundary_pixels = []
    shell_pixels = [[] for _ in range(radius + 1)]
    prev_nonempty = [-1] * (radius + 1)
    next_nonempty = [-1] * (radius + 1)
    r2 = radius * radius
    inner2 = (radius - 2) * (radius - 2)
    for y in range(HEIGHT):
        dy = y - cy
        dy2 = dy * dy
        for x in range(WIDTH):
            dx = x - cx
            d2 = dx * dx + dy2
            if d2 <= r2:
                i = idx_of(x, y)
                in_circle[i] = 1
                circle_pixels.append(i)
                shell = int(d2 ** 0.5)
                if shell > radius:
                    shell = radius
                shell_of_i[i] = shell
                shell_pixels[shell].append(i)
                if d2 >= inner2:
                    boundary_pixels.append(i)
                    boundary_mask[i] = 1
    last = -1
    for s in range(radius + 1):
        if shell_pixels[s]:
            last = s
        prev_nonempty[s] = last
    last = -1
    for s in range(radius, -1, -1):
        if shell_pixels[s]:
            last = s
        next_nonempty[s] = last
    return (
        in_circle,
        boundary_mask,
        shell_of_i,
        circle_pixels,
        boundary_pixels,
        shell_pixels,
        prev_nonempty,
        next_nonempty,
    )


def reset_run(screen, cx, cy, radius):
    screen.fill(BLACK)
    pygame.draw.circle(screen, RED, (cx, cy), radius, 1)

    lit = bytearray(WIDTH * HEIGHT)
    center_i = idx_of(cx, cy)
    lit[center_i] = 1
    screen.set_at((cx, cy), WHITE)

    return lit, None


def reset_run_numba(screen, cx, cy, radius, np_mod):
    screen.fill(BLACK)
    pygame.draw.circle(screen, RED, (cx, cy), radius, 1)

    lit = np_mod.zeros(WIDTH * HEIGHT, dtype=np_mod.uint8)
    center_i = idx_of(cx, cy)
    lit[center_i] = 1
    screen.set_at((cx, cy), WHITE)

    return lit, None


def flatten_shell_pixels(shell_pixels):
    starts = [0] * len(shell_pixels)
    lens = [0] * len(shell_pixels)
    total = 0
    for s, pix in enumerate(shell_pixels):
        starts[s] = total
        lp = len(pix)
        lens[s] = lp
        total += lp
    flat = [0] * total
    at = 0
    for pix in shell_pixels:
        lp = len(pix)
        if lp:
            flat[at : at + lp] = pix
            at += lp
    return flat, starts, lens


def has_lit_neighbor_i(i, x, y, lit, skip_i, dirs, w, h):
    if dirs == 4:
        if y > 0:
            up = i - w
            if up != skip_i and lit[up]:
                return True
        if x > 0 and (i - 1) != skip_i and lit[i - 1]:
            return True
        if x < w - 1 and (i + 1) != skip_i and lit[i + 1]:
            return True
        if y < h - 1:
            dn = i + w
            if dn != skip_i and lit[dn]:
                return True
        return False

    if y > 0:
        up = i - w
        if up != skip_i and lit[up]:
            return True
        if x > 0 and (up - 1) != skip_i and lit[up - 1]:
            return True
        if x < w - 1 and (up + 1) != skip_i and lit[up + 1]:
            return True
    if x > 0 and (i - 1) != skip_i and lit[i - 1]:
        return True
    if x < w - 1 and (i + 1) != skip_i and lit[i + 1]:
        return True
    if y < h - 1:
        dn = i + w
        if dn != skip_i and lit[dn]:
            return True
        if x > 0 and (dn - 1) != skip_i and lit[dn - 1]:
            return True
        if x < w - 1 and (dn + 1) != skip_i and lit[dn + 1]:
            return True
    return False


def parse_args():
    parser = argparse.ArgumentParser(description="DLA circle random-walk growth.")
    parser.add_argument(
        "--width",
        type=int,
        default=DEFAULT_WIDTH,
        help=f"Window width in pixels. Default: {DEFAULT_WIDTH}.",
    )
    parser.add_argument(
        "--height",
        type=int,
        default=DEFAULT_HEIGHT,
        help=f"Window height in pixels. Default: {DEFAULT_HEIGHT}.",
    )
    parser.add_argument(
        "--steps-per-frame",
        type=int,
        default=DEFAULT_STEPS_PER_FRAME,
        help=f"Simulation steps per rendered frame. Default: {DEFAULT_STEPS_PER_FRAME}.",
    )
    parser.add_argument(
        "--fps",
        type=int,
        default=DEFAULT_FPS,
        help=f"Frame cap for presentation/update loop (0 = uncapped). Default: {DEFAULT_FPS}.",
    )
    parser.add_argument(
        "--render-every",
        type=int,
        default=1,
        help="Present to screen every N loop iterations while running (default: 1).",
    )
    parser.add_argument(
        "--dirs",
        type=int,
        choices=(4, 8),
        default=8,
        help="Neighborhood and movement directions (4 or 8). Default: 8.",
    )
    parser.add_argument(
        "--spawn-mode",
        choices=("boundary", "anywhere"),
        default="boundary",
        help="Where new walkers start. Default: boundary.",
    )
    parser.add_argument(
        "--dynamic-spawn",
        action=argparse.BooleanOptionalAction,
        default=False,
        help="Start near center and move spawn radius outward as lit area grows (default: off).",
    )
    parser.add_argument(
        "--dynamic-spawn-margin",
        type=int,
        default=6,
        help="When --dynamic-spawn is on, spawn near (growth_front + margin).",
    )
    parser.add_argument(
        "--color",
        action=argparse.BooleanOptionalAction,
        default=False,
        help="Colorize growth bands based on spawn radius progression (default: off).",
    )
    parser.add_argument(
        "--color-source",
        choices=("spawn", "stuck"),
        default="spawn",
        help="When --color is on, color by walker spawn shell or final stuck shell (default: spawn).",
    )
    parser.add_argument(
        "--palette-mode",
        choices=("fixed", "random"),
        default="random",
        help="Color palette selection: fixed base palette or randomized each run (default: random).",
    )
    parser.add_argument(
        "--render-mode",
        choices=("set_at", "blit"),
        default="set_at",
        help="Rendering mode: per-pixel set_at (default) or surfarray blit.",
    )
    parser.add_argument(
        "--render",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Enable rendering to the window (use --no-render for sim-only benchmarking).",
    )
    parser.add_argument(
        "--max-walk-steps",
        type=int,
        default=0,
        help="Respawn a walker after this many steps without sticking (0 disables).",
    )
    parser.add_argument(
        "--start-hit-streak",
        type=int,
        default=START_HIT_STREAK_LIMIT,
        help="Stop after this many consecutive start pixels are already lit.",
    )
    parser.add_argument(
        "--batch",
        action="store_true",
        help="Continuously run, auto-save each completed image, and restart.",
    )
    parser.add_argument(
        "--exit-on-complete",
        action="store_true",
        help="Exit automatically after one completed run (ignored with --batch).",
    )
    parser.add_argument(
        "--stop-on-boundary",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Stop when a newly stuck pixel reaches the circle boundary (default: on).",
    )
    parser.add_argument(
        "--numba",
        action=argparse.BooleanOptionalAction,
        default=False,
        help="Use Numba-accelerated neighbor checks (default: off).",
    )
    parser.add_argument(
        "--numba-chunk",
        type=int,
        default=SIM_STEP_CHUNK,
        help=f"Chunk size for Numba simulation loop (default: {SIM_STEP_CHUNK}).",
    )
    parser.add_argument(
        "--n-walkers",
        type=int,
        default=8,
        help="Number of simultaneous walkers in --numba mode (default: 8).",
    )
    parser.add_argument(
        "--bench",
        action="store_true",
        help="Print periodic performance metrics (steps/s, sticks/s).",
    )
    parser.add_argument(
        "--bench-interval",
        type=float,
        default=1.0,
        help="Seconds between benchmark log lines when --bench is enabled (default: 1.0).",
    )
    parser.add_argument(
        "--auto-tune-numba-chunk",
        action="store_true",
        help="Auto-tune --numba-chunk at startup (requires --numba).",
    )
    parser.add_argument(
        "--auto-tune-seconds",
        type=float,
        default=2.0,
        help="Total seconds to spend auto-tuning chunk size (default: 2.0).",
    )
    args = parser.parse_args()
    argv = sys.argv[1:]
    width_set = any(a == "--width" or a.startswith("--width=") for a in argv)
    height_set = any(a == "--height" or a.startswith("--height=") for a in argv)
    if width_set != height_set:
        parser.error("--width and --height must be provided together (or neither).")
    return args


def main():
    global WIDTH, HEIGHT
    args = parse_args()
    WIDTH = max(100, args.width)
    HEIGHT = max(100, args.height)
    dirs = args.dirs
    spawn_mode = args.spawn_mode
    dynamic_spawn = args.dynamic_spawn
    dynamic_spawn_margin = max(0, args.dynamic_spawn_margin)
    steps_per_frame = max(1, args.steps_per_frame)
    fps_cap = max(0, args.fps)
    render_every = max(1, args.render_every)
    color_mode = args.color
    color_source = args.color_source
    palette_mode = args.palette_mode
    render_mode = args.render_mode
    render_enabled = args.render
    max_walk_steps = max(0, args.max_walk_steps)
    start_hit_streak_limit = max(1, args.start_hit_streak)
    batch_mode = args.batch
    exit_on_complete = args.exit_on_complete
    stop_on_boundary = args.stop_on_boundary
    use_numba = args.numba
    numba_chunk = max(1, args.numba_chunk)
    configured_numba_chunk = numba_chunk
    n_walkers = max(1, args.n_walkers)
    bench_mode = args.bench
    bench_interval = max(0.1, float(args.bench_interval))
    auto_tune_numba_chunk = args.auto_tune_numba_chunk
    auto_tune_seconds = max(0.1, float(args.auto_tune_seconds))
    if not render_enabled:
        fps_cap = 0
    if spawn_mode == "anywhere":
        start_hit_streak_limit = None
    walk_step_choices = WALK_STEP_CHOICES_4 if dirs == 4 else WALK_STEP_CHOICES_8
    step_dx = tuple(d[0] for d in walk_step_choices)
    step_dy = tuple(d[1] for d in walk_step_choices)
    hit_text = "n/a" if spawn_mode == "anywhere" else str(start_hit_streak_limit)
    options_text = (
        f"dirs={dirs} spawn={spawn_mode} stop_edge={'on' if stop_on_boundary else 'off'} "
        f"steps={steps_per_frame} "
        f"fps={fps_cap} render_every={render_every} "
        f"max_walk={max_walk_steps} hit_streak={hit_text} dyn_spawn={'on' if dynamic_spawn else 'off'} "
        f"dyn_margin={dynamic_spawn_margin} color={'on' if color_mode else 'off'} "
        f"color_src={color_source} "
        f"palette={palette_mode} "
        f"render={render_mode} "
        f"render_enabled={'on' if render_enabled else 'off'} "
        f"numba={'on' if use_numba else 'off'} "
        f"n_walkers={n_walkers} "
        f"numba_chunk={numba_chunk} "
        f"eff_numba_chunk={min(numba_chunk, steps_per_frame)} "
        f"bench={'on' if bench_mode else 'off'} "
        f"bench_interval={bench_interval:.2f} "
        f"exit_on_complete={'on' if (exit_on_complete and not batch_mode) else 'off'} "
        f"auto_tune={'on' if (auto_tune_numba_chunk and use_numba) else 'off'}"
    )

    global pygame
    if not render_enabled:
        os.environ.setdefault("SDL_VIDEODRIVER", "dummy")
    import pygame as _pygame
    pygame = _pygame

    pygame.init()
    atexit.register(pygame.quit)
    screen = pygame.display.set_mode((WIDTH, HEIGHT), pygame.RESIZABLE)
    pygame.display.set_caption(f"DLA Circle ({dirs}-dir) (ESC/Q quits, S saves)")
    clock = pygame.time.Clock()

    print("SDL video driver:", pygame.display.get_driver())
    print("DISPLAY:", os.environ.get("DISPLAY"))
    print("WAYLAND_DISPLAY:", os.environ.get("WAYLAND_DISPLAY"))
    print(f"Window size: {WIDTH}x{HEIGHT}")
    if spawn_mode == "anywhere":
        print("Note: --start-hit-streak is ignored when --spawn-mode anywhere is selected.")
    if auto_tune_numba_chunk and not use_numba:
        print("Note: --auto-tune-numba-chunk requires --numba; auto-tune is ignored.")

    np_mod = None
    has_lit_neighbor_i_numba = None
    simulate_steps_numba = None
    if use_numba:
        import numpy as np
        from numba import njit

        np_mod = np

        @njit(cache=True, inline='always')
        def has_lit_neighbor_i_numba(i, x, y, lit, skip_i, dirs, w, h):
            if dirs == 4:
                if y > 0:
                    up = i - w
                    if up != skip_i and lit[up] != 0:
                        return True
                if x > 0 and (i - 1) != skip_i and lit[i - 1] != 0:
                    return True
                if x < w - 1 and (i + 1) != skip_i and lit[i + 1] != 0:
                    return True
                if y < h - 1:
                    dn = i + w
                    if dn != skip_i and lit[dn] != 0:
                        return True
                return False

            if y > 0:
                up = i - w
                if up != skip_i and lit[up] != 0:
                    return True
                if x > 0 and (up - 1) != skip_i and lit[up - 1] != 0:
                    return True
                if x < w - 1 and (up + 1) != skip_i and lit[up + 1] != 0:
                    return True
            if x > 0 and (i - 1) != skip_i and lit[i - 1] != 0:
                return True
            if x < w - 1 and (i + 1) != skip_i and lit[i + 1] != 0:
                return True
            if y < h - 1:
                dn = i + w
                if dn != skip_i and lit[dn] != 0:
                    return True
                if x > 0 and (dn - 1) != skip_i and lit[dn - 1] != 0:
                    return True
                if x < w - 1 and (dn + 1) != skip_i and lit[dn + 1] != 0:
                    return True
            return False

        @njit(cache=True, inline='always')
        def rng_next_u64(state):
            # XorShift64 — caller guarantees state != 0
            state ^= state << np.uint64(13)
            state ^= state >> np.uint64(7)
            state ^= state << np.uint64(17)
            return state

        @njit(cache=True, inline='always')
        def rng_rand_below(state, n):
            state = rng_next_u64(state)
            return state, int(state % np.uint64(n))

        @njit(cache=True)
        def simulate_steps_numba(
            lit,
            walker_is,         # int32[:] size n_walkers; -1 = inactive
            prev_is,           # int32[:] size n_walkers
            walker_steps_arr,  # int32[:] size n_walkers
            spawn_shells,      # int32[:] size n_walkers
            n_walkers,
            start_hit_streak,
            lit_count,
            max_shell_reached,
            rng_state,
            chunk_steps,
            dirs,
            w,
            h,
            step_dx,
            step_dy,
            in_circle,
            boundary_mask,
            shell_of_i,
            dynamic_spawn,
            dynamic_spawn_margin,
            radius,
            prev_nonempty,
            next_nonempty,
            circle_pixels,
            circle_len,
            start_pixels,
            start_len,
            shell_flat,
            shell_starts,
            shell_lens,
            start_hit_streak_limit,
            use_start_hit_limit,
            max_walk_steps,
            stop_on_boundary,
            color_mode,
            color_source_spawn,
            palette_r,
            palette_g,
            palette_b,
            palette_last,
            white_r,
            white_g,
            white_b,
            stuck_indices,
            stuck_r,
            stuck_g,
            stuck_b,
        ):
            stuck_cap = stuck_indices.shape[0]
            stuck_n = 0
            done_flag = 0
            steps_done = 0
            step_n = step_dx.shape[0]
            # step_n is always 4 or 8 (power of 2), so bitmask is valid
            step_mask = np.uint64(step_n - 1)

            for step_idx in range(chunk_steps):
                wi = step_idx % n_walkers
                walker_i = walker_is[wi]
                prev_i = prev_is[wi]
                walker_step = walker_steps_arr[wi]
                spawn_shell = spawn_shells[wi]
                steps_done += 1

                if walker_i < 0:
                    # Spawn a new walker for slot wi
                    pool_start = np.int32(0)
                    pool_len = np.int32(0)
                    use_shell = 0
                    if dynamic_spawn and circle_len > 0:
                        target_shell = max_shell_reached + dynamic_spawn_margin
                        if target_shell > radius:
                            target_shell = radius
                        lo = prev_nonempty[target_shell]
                        hi = next_nonempty[target_shell]
                        if lo < 0 and hi < 0:
                            pool_start = np.int32(0)
                            pool_len = np.int32(circle_len)
                            use_shell = 0
                        elif lo < 0:
                            pool_start = shell_starts[hi]
                            pool_len = shell_lens[hi]
                            use_shell = 1
                        elif hi < 0:
                            pool_start = shell_starts[lo]
                            pool_len = shell_lens[lo]
                            use_shell = 1
                        else:
                            lo_dist = target_shell - lo
                            hi_dist = hi - target_shell
                            if lo_dist < hi_dist:
                                pick_shell = lo
                            elif hi_dist < lo_dist:
                                pick_shell = hi
                            else:
                                rng_state = rng_next_u64(rng_state)
                                if (rng_state & np.uint64(1)) == np.uint64(0):
                                    pick_shell = lo
                                else:
                                    pick_shell = hi
                            pool_start = shell_starts[pick_shell]
                            pool_len = shell_lens[pick_shell]
                            use_shell = 1

                        if pool_len <= 0:
                            rng_state, ri = rng_rand_below(rng_state, circle_len)
                            candidate_i = circle_pixels[ri]
                        elif use_shell == 1:
                            rng_state, ri = rng_rand_below(rng_state, pool_len)
                            candidate_i = shell_flat[pool_start + ri]
                        else:
                            rng_state, ri = rng_rand_below(rng_state, pool_len)
                            candidate_i = circle_pixels[ri]
                    else:
                        rng_state, ri = rng_rand_below(rng_state, start_len)
                        candidate_i = start_pixels[ri]

                    if lit[candidate_i] != 0:
                        if use_start_hit_limit:
                            start_hit_streak += 1
                            if start_hit_streak >= start_hit_streak_limit:
                                done_flag = 1
                                break
                        continue

                    walker_i = candidate_i
                    spawn_shell = shell_of_i[candidate_i]
                    prev_i = np.int32(-1)
                    walker_step = np.int32(0)
                    if use_start_hit_limit:
                        start_hit_streak = 0

                x = walker_i % w
                y = walker_i // w

                if lit[walker_i] == 0 and has_lit_neighbor_i_numba(
                    walker_i, x, y, lit, prev_i, dirs, w, h
                ):
                    lit[walker_i] = 1
                    lit_count += 1
                    stuck_shell = shell_of_i[walker_i]
                    if stuck_shell > max_shell_reached:
                        max_shell_reached = stuck_shell

                    if color_source_spawn:
                        color_shell = spawn_shell if spawn_shell >= 0 else stuck_shell
                    else:
                        color_shell = stuck_shell

                    if stuck_n < stuck_cap:
                        stuck_indices[stuck_n] = walker_i
                        if color_mode:
                            if radius > 0:
                                palette_idx = (color_shell * palette_last) // radius
                            else:
                                palette_idx = 0
                            if palette_idx < 0:
                                palette_idx = 0
                            elif palette_idx > palette_last:
                                palette_idx = palette_last
                            stuck_r[stuck_n] = palette_r[palette_idx]
                            stuck_g[stuck_n] = palette_g[palette_idx]
                            stuck_b[stuck_n] = palette_b[palette_idx]
                        else:
                            stuck_r[stuck_n] = white_r
                            stuck_g[stuck_n] = white_g
                            stuck_b[stuck_n] = white_b
                    stuck_n += 1

                    # Deactivate this walker slot
                    walker_is[wi] = np.int32(-1)
                    prev_is[wi] = np.int32(-1)
                    walker_steps_arr[wi] = np.int32(0)
                    spawn_shells[wi] = np.int32(-1)

                    if stop_on_boundary and boundary_mask[walker_i] != 0:
                        done_flag = 1
                        break

                    continue

                # Move walker — inline XorShift + bitmask (step_n is power of 2)
                moved = False
                ni = np.int32(0)
                for _try in range(step_n):
                    rng_state ^= rng_state << np.uint64(13)
                    rng_state ^= rng_state >> np.uint64(7)
                    rng_state ^= rng_state << np.uint64(17)
                    step_i = int(rng_state & step_mask)
                    nx = x + step_dx[step_i]
                    ny = y + step_dy[step_i]
                    if 0 <= nx < w and 0 <= ny < h:
                        ni = np.int32(ny * w + nx)
                        if in_circle[ni] != 0:
                            moved = True
                            break

                if not moved:
                    walker_is[wi] = np.int32(-1)
                    prev_is[wi] = np.int32(-1)
                    walker_steps_arr[wi] = np.int32(0)
                    spawn_shells[wi] = np.int32(-1)
                    continue

                new_step = walker_step + np.int32(1)
                if max_walk_steps > 0 and new_step >= max_walk_steps:
                    walker_is[wi] = np.int32(-1)
                    prev_is[wi] = np.int32(-1)
                    walker_steps_arr[wi] = np.int32(0)
                    spawn_shells[wi] = np.int32(-1)
                else:
                    walker_is[wi] = ni
                    prev_is[wi] = walker_i
                    walker_steps_arr[wi] = new_step
                    spawn_shells[wi] = spawn_shell

            return (
                start_hit_streak,
                lit_count,
                max_shell_reached,
                rng_state,
                done_flag,
                stuck_n if stuck_n < stuck_cap else stuck_cap,
                steps_done,
            )

        print("Numba mode: enabled")

    has_lit_neighbor_fn = has_lit_neighbor_i_numba if use_numba else has_lit_neighbor_i
    current_palette = generate_palette() if palette_mode == "random" else BASE_PALETTE
    palette_r = [c[0] for c in current_palette]
    palette_g = [c[1] for c in current_palette]
    palette_b = [c[2] for c in current_palette]
    palette_last = len(current_palette) - 1
    nb_palette_r = None
    nb_palette_g = None
    nb_palette_b = None
    if use_numba:
        nb_palette_r = np_mod.asarray(palette_r, dtype=np_mod.uint8)
        nb_palette_g = np_mod.asarray(palette_g, dtype=np_mod.uint8)
        nb_palette_b = np_mod.asarray(palette_b, dtype=np_mod.uint8)
    canvas = pygame.Surface((WIDTH, HEIGHT)) if render_enabled and render_mode == "blit" else None
    frame_rgb = None
    render_dirty = False

    def refresh_blit_buffer():
        nonlocal frame_rgb, render_dirty, canvas
        if render_mode == "blit":
            if frame_rgb is not None:
                del frame_rgb
            frame_rgb = None
            render_dirty = True

    def flush_render():
        nonlocal render_dirty, frame_rgb
        if render_mode == "blit" and render_dirty and canvas is not None:
            # Release the surfarray view before blitting; pixels3d() locks the surface.
            if frame_rgb is not None:
                del frame_rgb
            frame_rgb = None
            screen.blit(canvas, (0, 0))
            render_dirty = False

    cx, cy = WIDTH // 2, HEIGHT // 2
    radius = min(WIDTH, HEIGHT) // 2 - 20
    (
        in_circle,
        boundary_mask,
        shell_of_i,
        circle_pixels,
        boundary_pixels,
        shell_pixels,
        prev_nonempty,
        next_nonempty,
    ) = build_circle_mask(cx, cy, radius)
    start_pixels = boundary_pixels if spawn_mode == "boundary" else circle_pixels
    start_len = len(start_pixels)
    circle_len = len(circle_pixels)
    shell_lens = [len(p) for p in shell_pixels]
    nb_in_circle = None
    nb_boundary_mask = None
    nb_shell_of_i = None
    nb_prev_nonempty = None
    nb_next_nonempty = None
    nb_circle_pixels = None
    nb_start_pixels = None
    nb_shell_flat = None
    nb_shell_starts = None
    nb_shell_lens = None
    nb_step_dx = None
    nb_step_dy = None
    if use_numba:
        shell_flat, shell_starts, shell_lens_flat = flatten_shell_pixels(shell_pixels)
        nb_in_circle = np_mod.asarray(in_circle, dtype=np_mod.uint8)
        nb_boundary_mask = np_mod.asarray(boundary_mask, dtype=np_mod.uint8)
        nb_shell_of_i = np_mod.asarray(shell_of_i, dtype=np_mod.int32)
        nb_prev_nonempty = np_mod.asarray(prev_nonempty, dtype=np_mod.int32)
        nb_next_nonempty = np_mod.asarray(next_nonempty, dtype=np_mod.int32)
        nb_circle_pixels = np_mod.asarray(circle_pixels, dtype=np_mod.int32)
        nb_start_pixels = np_mod.asarray(start_pixels, dtype=np_mod.int32)
        nb_shell_flat = np_mod.asarray(shell_flat, dtype=np_mod.int32)
        nb_shell_starts = np_mod.asarray(shell_starts, dtype=np_mod.int32)
        nb_shell_lens = np_mod.asarray(shell_lens_flat, dtype=np_mod.int32)
        nb_step_dx = np_mod.asarray(step_dx, dtype=np_mod.int32)
        nb_step_dy = np_mod.asarray(step_dy, dtype=np_mod.int32)

    draw_surface = canvas if render_mode == "blit" and canvas is not None else screen
    if use_numba:
        lit, walker_i = reset_run_numba(draw_surface, cx, cy, radius, np_mod)
    else:
        lit, walker_i = reset_run(draw_surface, cx, cy, radius)
    rng_state = np_mod.uint64(random.getrandbits(64) | 1) if use_numba else None

    # Multi-walker state arrays (Numba path only)
    nb_walker_is = None
    nb_prev_is = None
    nb_walker_steps_arr = None
    nb_spawn_shells = None
    if use_numba:
        nb_walker_is = np_mod.full(n_walkers, -1, dtype=np_mod.int32)
        nb_prev_is = np_mod.full(n_walkers, -1, dtype=np_mod.int32)
        nb_walker_steps_arr = np_mod.zeros(n_walkers, dtype=np_mod.int32)
        nb_spawn_shells = np_mod.full(n_walkers, -1, dtype=np_mod.int32)

    nb_stuck_indices = None
    nb_stuck_r = None
    nb_stuck_g = None
    nb_stuck_b = None
    if auto_tune_numba_chunk and use_numba:
        max_chunk = steps_per_frame
        candidate_chunks = sorted(
            set(c for c in [5000, 10000, 20000, 50000, 100000, 200000, numba_chunk, max_chunk] if c <= max_chunk)
        )
        if not candidate_chunks:
            candidate_chunks = [max_chunk]
        per_candidate = max(0.2, auto_tune_seconds / len(candidate_chunks))
        best_chunk = numba_chunk
        best_rate = 0.0
        print(
            f"Auto-tuning Numba chunk over {len(candidate_chunks)} candidates "
            f"({per_candidate:.2f}s each)..."
        )
        tune_buf_cap = max(candidate_chunks)
        tune_stuck_indices = np_mod.empty(tune_buf_cap, dtype=np_mod.int32)
        tune_stuck_r = np_mod.empty(tune_buf_cap, dtype=np_mod.uint8)
        tune_stuck_g = np_mod.empty(tune_buf_cap, dtype=np_mod.uint8)
        tune_stuck_b = np_mod.empty(tune_buf_cap, dtype=np_mod.uint8)
        tune_rng_state = np_mod.uint64(random.getrandbits(64) | 1)
        # Temporary walker arrays for tuning
        tune_walker_is = np_mod.full(n_walkers, -1, dtype=np_mod.int32)
        tune_prev_is = np_mod.full(n_walkers, -1, dtype=np_mod.int32)
        tune_walker_steps_arr = np_mod.zeros(n_walkers, dtype=np_mod.int32)
        tune_spawn_shells = np_mod.full(n_walkers, -1, dtype=np_mod.int32)
        # One warmup call so compile/first-call overhead doesn't skew the first candidate result.
        warm_chunk = min(10000, max_chunk)
        lit_warm = lit.copy()
        _ = simulate_steps_numba(
            lit_warm,
            tune_walker_is,
            tune_prev_is,
            tune_walker_steps_arr,
            tune_spawn_shells,
            n_walkers,
            0,
            1,
            0,
            tune_rng_state,
            warm_chunk,
            dirs,
            WIDTH,
            HEIGHT,
            nb_step_dx,
            nb_step_dy,
            nb_in_circle,
            nb_boundary_mask,
            nb_shell_of_i,
            dynamic_spawn,
            dynamic_spawn_margin,
            radius,
            nb_prev_nonempty,
            nb_next_nonempty,
            nb_circle_pixels,
            circle_len,
            nb_start_pixels,
            start_len,
            nb_shell_flat,
            nb_shell_starts,
            nb_shell_lens,
            0,
            False,
            max_walk_steps,
            False,
            color_mode,
            color_source == "spawn",
            nb_palette_r,
            nb_palette_g,
            nb_palette_b,
            palette_last,
            WHITE[0],
            WHITE[1],
            WHITE[2],
            tune_stuck_indices,
            tune_stuck_r,
            tune_stuck_g,
            tune_stuck_b,
        )
        for cand in candidate_chunks:
            lit_tmp = lit.copy()
            tune_walker_is[:] = -1
            tune_prev_is[:] = -1
            tune_walker_steps_arr[:] = 0
            tune_spawn_shells[:] = -1
            start_hit_streak_tmp = 0
            lit_count_tmp = 1
            max_shell_reached_tmp = 0
            tune_rng_state = np_mod.uint64(random.getrandbits(64) | 1)
            steps_accum = 0
            t0 = time.perf_counter()
            while time.perf_counter() - t0 < per_candidate:
                (
                    start_hit_streak_tmp,
                    lit_count_tmp,
                    max_shell_reached_tmp,
                    tune_rng_state,
                    _done_flag,
                    _stuck_n,
                    steps_done,
                ) = simulate_steps_numba(
                    lit_tmp,
                    tune_walker_is,
                    tune_prev_is,
                    tune_walker_steps_arr,
                    tune_spawn_shells,
                    n_walkers,
                    start_hit_streak_tmp,
                    lit_count_tmp,
                    max_shell_reached_tmp,
                    tune_rng_state,
                    cand,
                    dirs,
                    WIDTH,
                    HEIGHT,
                    nb_step_dx,
                    nb_step_dy,
                    nb_in_circle,
                    nb_boundary_mask,
                    nb_shell_of_i,
                    dynamic_spawn,
                    dynamic_spawn_margin,
                    radius,
                    nb_prev_nonempty,
                    nb_next_nonempty,
                    nb_circle_pixels,
                    circle_len,
                    nb_start_pixels,
                    start_len,
                    nb_shell_flat,
                    nb_shell_starts,
                    nb_shell_lens,
                    0,
                    False,
                    max_walk_steps,
                    False,
                    color_mode,
                    color_source == "spawn",
                    nb_palette_r,
                    nb_palette_g,
                    nb_palette_b,
                    palette_last,
                    WHITE[0],
                    WHITE[1],
                    WHITE[2],
                    tune_stuck_indices,
                    tune_stuck_r,
                    tune_stuck_g,
                    tune_stuck_b,
                )
                tune_rng_state = np_mod.uint64(tune_rng_state)
                steps_accum += int(steps_done)
            dt = time.perf_counter() - t0
            steps_rate = (steps_accum / dt) if dt > 0 else 0.0
            print(f"  chunk={cand:>6} -> {steps_rate:,.0f} steps/s")
            if steps_rate > best_rate:
                best_rate = steps_rate
                best_chunk = cand
        numba_chunk = best_chunk
        options_text = options_text.replace(
            f"numba_chunk={configured_numba_chunk}",
            f"numba_chunk={numba_chunk}",
            1,
        )
        options_text = options_text.replace(
            f"eff_numba_chunk={min(configured_numba_chunk, steps_per_frame)}",
            f"eff_numba_chunk={min(numba_chunk, steps_per_frame)}",
            1,
        )
        print(f"Selected --numba-chunk {numba_chunk} ({best_rate:,.0f} steps/s)")
    if use_numba:
        nb_stuck_indices = np_mod.empty(numba_chunk, dtype=np_mod.int32)
        nb_stuck_r = np_mod.empty(numba_chunk, dtype=np_mod.uint8)
        nb_stuck_g = np_mod.empty(numba_chunk, dtype=np_mod.uint8)
        nb_stuck_b = np_mod.empty(numba_chunk, dtype=np_mod.uint8)
    refresh_blit_buffer()
    run_start_time = time.perf_counter()
    run_steps_total = 0
    run_sticks_total = 0
    bench_window_steps = 0
    bench_window_sticks = 0
    bench_last_at = run_start_time
    done_elapsed = None
    saved_notice_until = 0.0
    prev_i = -1
    walker_steps = 0
    spawn_shell = None
    start_hit_streak = 0
    lit_count = 1
    paused_for_restart = False
    running = True
    frame_no = 0
    next_title_at = 0.0
    last_title_state = None
    batch_count = 0
    max_shell_reached = 0

    def _request_exit(_signum, _frame):
        nonlocal running
        running = False

    signal.signal(signal.SIGINT, _request_exit)
    signal.signal(signal.SIGTERM, _request_exit)

    try:
        while running:
            resize_to = None
            for e in pygame.event.get():
                if e.type == pygame.QUIT:
                    running = False
                elif e.type in (pygame.VIDEORESIZE, pygame.WINDOWSIZECHANGED):
                    new_w = max(100, int(getattr(e, "w", getattr(e, "x", WIDTH))))
                    new_h = max(100, int(getattr(e, "h", getattr(e, "y", HEIGHT))))
                    if new_w != WIDTH or new_h != HEIGHT:
                        resize_to = (new_w, new_h)
                elif e.type == pygame.KEYDOWN:
                    if e.key in (pygame.K_ESCAPE, pygame.K_q):
                        running = False
                    elif e.key == pygame.K_s:
                        now = time.perf_counter()
                        elapsed_now = done_elapsed if done_elapsed is not None else (now - run_start_time)
                        if render_enabled:
                            flush_render()
                            save_png(screen, elapsed_now, lit_count, options_text)
                        else:
                            save_png(render_surface_from_lit(lit, boundary_pixels), elapsed_now, lit_count, options_text)
                        saved_notice_until = now + 2.0
                    elif paused_for_restart:
                        draw_surface = canvas if render_mode == "blit" and canvas is not None else screen
                        if use_numba:
                            lit, walker_i = reset_run_numba(draw_surface, cx, cy, radius, np_mod)
                        else:
                            lit, walker_i = reset_run(draw_surface, cx, cy, radius)
                        refresh_blit_buffer()
                        run_start_time = time.perf_counter()
                        run_steps_total = 0
                        run_sticks_total = 0
                        bench_window_steps = 0
                        bench_window_sticks = 0
                        bench_last_at = run_start_time
                        done_elapsed = None
                        saved_notice_until = 0.0
                        prev_i = -1
                        walker_steps = 0
                        spawn_shell = None
                        if use_numba:
                            nb_walker_is[:] = -1
                            nb_prev_is[:] = -1
                            nb_walker_steps_arr[:] = 0
                            nb_spawn_shells[:] = -1
                        current_palette = generate_palette() if palette_mode == "random" else BASE_PALETTE
                        palette_r = [c[0] for c in current_palette]
                        palette_g = [c[1] for c in current_palette]
                        palette_b = [c[2] for c in current_palette]
                        palette_last = len(current_palette) - 1
                        if use_numba:
                            nb_palette_r = np_mod.asarray(palette_r, dtype=np_mod.uint8)
                            nb_palette_g = np_mod.asarray(palette_g, dtype=np_mod.uint8)
                            nb_palette_b = np_mod.asarray(palette_b, dtype=np_mod.uint8)
                        start_hit_streak = 0
                        lit_count = 1
                        max_shell_reached = 0
                        paused_for_restart = False
                elif e.type == pygame.MOUSEBUTTONDOWN and paused_for_restart:
                    draw_surface = canvas if render_mode == "blit" and canvas is not None else screen
                    if use_numba:
                        lit, walker_i = reset_run_numba(draw_surface, cx, cy, radius, np_mod)
                    else:
                        lit, walker_i = reset_run(draw_surface, cx, cy, radius)
                    refresh_blit_buffer()
                    run_start_time = time.perf_counter()
                    run_steps_total = 0
                    run_sticks_total = 0
                    bench_window_steps = 0
                    bench_window_sticks = 0
                    bench_last_at = run_start_time
                    done_elapsed = None
                    saved_notice_until = 0.0
                    prev_i = -1
                    walker_steps = 0
                    spawn_shell = None
                    if use_numba:
                        nb_walker_is[:] = -1
                        nb_prev_is[:] = -1
                        nb_walker_steps_arr[:] = 0
                        nb_spawn_shells[:] = -1
                    current_palette = generate_palette() if palette_mode == "random" else BASE_PALETTE
                    palette_r = [c[0] for c in current_palette]
                    palette_g = [c[1] for c in current_palette]
                    palette_b = [c[2] for c in current_palette]
                    palette_last = len(current_palette) - 1
                    if use_numba:
                        nb_palette_r = np_mod.asarray(palette_r, dtype=np_mod.uint8)
                        nb_palette_g = np_mod.asarray(palette_g, dtype=np_mod.uint8)
                        nb_palette_b = np_mod.asarray(palette_b, dtype=np_mod.uint8)
                    start_hit_streak = 0
                    lit_count = 1
                    max_shell_reached = 0
                    paused_for_restart = False

            if not running:
                break

            if resize_to is not None:
                WIDTH, HEIGHT = resize_to
                screen = pygame.display.set_mode((WIDTH, HEIGHT), pygame.RESIZABLE)
                if render_enabled and render_mode == "blit":
                    canvas = pygame.Surface((WIDTH, HEIGHT))
                else:
                    canvas = None
                cx, cy = WIDTH // 2, HEIGHT // 2
                radius = min(WIDTH, HEIGHT) // 2 - 20
                (
                    in_circle,
                    boundary_mask,
                    shell_of_i,
                    circle_pixels,
                    boundary_pixels,
                    shell_pixels,
                    prev_nonempty,
                    next_nonempty,
                ) = build_circle_mask(cx, cy, radius)
                start_pixels = boundary_pixels if spawn_mode == "boundary" else circle_pixels
                start_len = len(start_pixels)
                circle_len = len(circle_pixels)
                shell_lens = [len(p) for p in shell_pixels]
                if use_numba:
                    shell_flat, shell_starts, shell_lens_flat = flatten_shell_pixels(shell_pixels)
                    nb_in_circle = np_mod.asarray(in_circle, dtype=np_mod.uint8)
                    nb_boundary_mask = np_mod.asarray(boundary_mask, dtype=np_mod.uint8)
                    nb_shell_of_i = np_mod.asarray(shell_of_i, dtype=np_mod.int32)
                    nb_prev_nonempty = np_mod.asarray(prev_nonempty, dtype=np_mod.int32)
                    nb_next_nonempty = np_mod.asarray(next_nonempty, dtype=np_mod.int32)
                    nb_circle_pixels = np_mod.asarray(circle_pixels, dtype=np_mod.int32)
                    nb_start_pixels = np_mod.asarray(start_pixels, dtype=np_mod.int32)
                    nb_shell_flat = np_mod.asarray(shell_flat, dtype=np_mod.int32)
                    nb_shell_starts = np_mod.asarray(shell_starts, dtype=np_mod.int32)
                    nb_shell_lens = np_mod.asarray(shell_lens_flat, dtype=np_mod.int32)
                draw_surface = canvas if render_mode == "blit" and canvas is not None else screen
                if use_numba:
                    lit, walker_i = reset_run_numba(draw_surface, cx, cy, radius, np_mod)
                else:
                    lit, walker_i = reset_run(draw_surface, cx, cy, radius)
                refresh_blit_buffer()
                run_start_time = time.perf_counter()
                run_steps_total = 0
                run_sticks_total = 0
                bench_window_steps = 0
                bench_window_sticks = 0
                bench_last_at = run_start_time
                done_elapsed = None
                saved_notice_until = 0.0
                prev_i = -1
                walker_steps = 0
                spawn_shell = None
                if use_numba:
                    nb_walker_is[:] = -1
                    nb_prev_is[:] = -1
                    nb_walker_steps_arr[:] = 0
                    nb_spawn_shells[:] = -1
                current_palette = generate_palette() if palette_mode == "random" else BASE_PALETTE
                palette_r = [c[0] for c in current_palette]
                palette_g = [c[1] for c in current_palette]
                palette_b = [c[2] for c in current_palette]
                palette_last = len(current_palette) - 1
                if use_numba:
                    nb_palette_r = np_mod.asarray(palette_r, dtype=np_mod.uint8)
                    nb_palette_g = np_mod.asarray(palette_g, dtype=np_mod.uint8)
                    nb_palette_b = np_mod.asarray(palette_b, dtype=np_mod.uint8)
                start_hit_streak = 0
                lit_count = 1
                max_shell_reached = 0
                paused_for_restart = False
                last_title_state = None
                next_title_at = 0.0
                print(f"Window resized to {WIDTH}x{HEIGHT}; restarting run.")
                if render_enabled:
                    flush_render()
                    pygame.display.flip()
                continue

            if paused_for_restart:
                if not batch_mode and (exit_on_complete or not render_enabled):
                    if done_elapsed is None:
                        done_elapsed = time.perf_counter() - run_start_time
                    break
                if batch_mode:
                    if done_elapsed is None:
                        done_elapsed = time.perf_counter() - run_start_time
                        print(f"Run complete in {format_duration(done_elapsed)}")
                        if bench_mode:
                            print(
                                f"[bench] total_steps={run_steps_total:,} total_sticks={run_sticks_total:,} "
                                f"avg_steps/s={((run_steps_total / done_elapsed) if done_elapsed > 0 else 0.0):,.0f} "
                                f"avg_sticks/s={((run_sticks_total / done_elapsed) if done_elapsed > 0 else 0.0):,.0f}"
                            )
                    if render_enabled:
                        save_png(screen, done_elapsed, lit_count, options_text)
                    else:
                        save_png(render_surface_from_lit(lit, boundary_pixels), done_elapsed, lit_count, options_text)
                    batch_count += 1
                    draw_surface = canvas if render_mode == "blit" and canvas is not None else screen
                    if use_numba:
                        lit, walker_i = reset_run_numba(draw_surface, cx, cy, radius, np_mod)
                    else:
                        lit, walker_i = reset_run(draw_surface, cx, cy, radius)
                    refresh_blit_buffer()
                    run_start_time = time.perf_counter()
                    run_steps_total = 0
                    run_sticks_total = 0
                    bench_window_steps = 0
                    bench_window_sticks = 0
                    bench_last_at = run_start_time
                    done_elapsed = None
                    saved_notice_until = 0.0
                    prev_i = -1
                    walker_steps = 0
                    spawn_shell = None
                    if use_numba:
                        nb_walker_is[:] = -1
                        nb_prev_is[:] = -1
                        nb_walker_steps_arr[:] = 0
                        nb_spawn_shells[:] = -1
                    current_palette = generate_palette() if palette_mode == "random" else BASE_PALETTE
                    palette_r = [c[0] for c in current_palette]
                    palette_g = [c[1] for c in current_palette]
                    palette_b = [c[2] for c in current_palette]
                    palette_last = len(current_palette) - 1
                    if use_numba:
                        nb_palette_r = np_mod.asarray(palette_r, dtype=np_mod.uint8)
                        nb_palette_g = np_mod.asarray(palette_g, dtype=np_mod.uint8)
                        nb_palette_b = np_mod.asarray(palette_b, dtype=np_mod.uint8)
                    start_hit_streak = 0
                    lit_count = 1
                    max_shell_reached = 0
                    paused_for_restart = False
                    now = time.perf_counter()
                    fps_now = safe_fps(clock)
                    title_state = ("batch", batch_count, lit_count, int(fps_now * 10))
                    if now >= next_title_at and title_state != last_title_state:
                        pygame.display.set_caption(
                            f"DLA Circle ({dirs}-dir) batch: {batch_count} saved | "
                            f"Lit pixels: {lit_count} | ESC/Q quit, S save"
                        )
                        last_title_state = title_state
                        next_title_at = now + TITLE_UPDATE_INTERVAL
                    flush_render()
                    if render_enabled:
                        pygame.display.flip()
                    if fps_cap > 0:
                        clock.tick(fps_cap)
                    else:
                        clock.tick(0)
                    continue

                now = time.perf_counter()
                elapsed_now = done_elapsed if done_elapsed is not None else (now - run_start_time)
                saved_recent = now < saved_notice_until
                fps_now = safe_fps(clock)
                title_state = (True, lit_count, int(fps_now * 10), int(elapsed_now), saved_recent)
                if now >= next_title_at and title_state != last_title_state:
                    update_title(fps_now, lit_count, True, elapsed_now, saved_recent)
                    last_title_state = title_state
                    next_title_at = now + TITLE_UPDATE_INTERVAL
                flush_render()
                if render_enabled and saved_recent:
                    pygame.draw.rect(screen, (20, 35, 20), (8, 8, 22, 16))
                    pygame.draw.rect(screen, (90, 180, 90), (8, 8, 22, 16), 1)
                    pygame.draw.circle(screen, (140, 255, 140), (19, 16), 4)
                if render_enabled:
                    pygame.display.flip()
                if fps_cap > 0:
                    clock.tick(fps_cap)
                else:
                    clock.tick(0)
                continue

            randrange = random.randrange
            random_random = random.random
            step_n = len(walk_step_choices)
            w = WIDTH
            h = HEIGHT
            in_circle_local = in_circle
            lit_local = lit
            boundary_mask_local = boundary_mask
            shell_of_i_local = shell_of_i
            stop_on_boundary_local = stop_on_boundary
            color_mode_local = color_mode
            color_source_local = color_source
            color_source_spawn_local = color_source_local == "spawn"
            render_mode_local = render_mode
            canvas_local = canvas
            radius_local = radius
            white_r, white_g, white_b = WHITE
            steps_left = steps_per_frame
            if use_numba:
                use_start_hit_limit = start_hit_streak_limit is not None
                start_hit_limit_val = start_hit_streak_limit if start_hit_streak_limit is not None else 0
                while steps_left > 0 and not paused_for_restart:
                    chunk = numba_chunk if steps_left > numba_chunk else steps_left
                    (
                        start_hit_streak,
                        lit_count,
                        max_shell_reached,
                        rng_state,
                        done_flag,
                        stuck_n,
                        steps_done,
                    ) = simulate_steps_numba(
                        lit_local,
                        nb_walker_is,
                        nb_prev_is,
                        nb_walker_steps_arr,
                        nb_spawn_shells,
                        n_walkers,
                        start_hit_streak,
                        lit_count,
                        max_shell_reached,
                        rng_state,
                        chunk,
                        dirs,
                        w,
                        h,
                        nb_step_dx,
                        nb_step_dy,
                        nb_in_circle,
                        nb_boundary_mask,
                        nb_shell_of_i,
                        dynamic_spawn,
                        dynamic_spawn_margin,
                        radius_local,
                        nb_prev_nonempty,
                        nb_next_nonempty,
                        nb_circle_pixels,
                        circle_len,
                        nb_start_pixels,
                        start_len,
                        nb_shell_flat,
                        nb_shell_starts,
                        nb_shell_lens,
                        start_hit_limit_val,
                        use_start_hit_limit,
                        max_walk_steps,
                        stop_on_boundary_local,
                        color_mode_local and render_enabled,
                        color_source_spawn_local,
                        nb_palette_r,
                        nb_palette_g,
                        nb_palette_b,
                        palette_last,
                        white_r,
                        white_g,
                        white_b,
                        nb_stuck_indices,
                        nb_stuck_r,
                        nb_stuck_g,
                        nb_stuck_b,
                    )
                    rng_state = np_mod.uint64(rng_state)

                    if render_enabled and stuck_n:
                        if render_mode_local == "blit" and canvas_local is not None:
                            if frame_rgb is None:
                                frame_rgb = pygame.surfarray.pixels3d(canvas_local)
                            stuck_slice = nb_stuck_indices[:stuck_n]
                            xs = stuck_slice % w
                            ys = stuck_slice // w
                            frame_rgb[xs, ys, 0] = nb_stuck_r[:stuck_n]
                            frame_rgb[xs, ys, 1] = nb_stuck_g[:stuck_n]
                            frame_rgb[xs, ys, 2] = nb_stuck_b[:stuck_n]
                            render_dirty = True
                        else:
                            # set_at has no efficient bulk API, so keep a small Python fallback.
                            for j in range(stuck_n):
                                stuck_i = int(nb_stuck_indices[j])
                                x = stuck_i % w
                                y = stuck_i // w
                                screen.set_at((x, y), (int(nb_stuck_r[j]), int(nb_stuck_g[j]), int(nb_stuck_b[j])))
                    if bench_mode:
                        run_steps_total += int(steps_done)
                        run_sticks_total += int(stuck_n)
                        bench_window_steps += int(steps_done)
                        bench_window_sticks += int(stuck_n)

                    if done_flag:
                        done_elapsed = time.perf_counter() - run_start_time
                        print(f"Run complete in {format_duration(done_elapsed)}")
                        if bench_mode:
                            print(
                                f"[bench] total_steps={run_steps_total:,} total_sticks={run_sticks_total:,} "
                                f"avg_steps/s={((run_steps_total / done_elapsed) if done_elapsed > 0 else 0.0):,.0f} "
                                f"avg_sticks/s={((run_sticks_total / done_elapsed) if done_elapsed > 0 else 0.0):,.0f}"
                            )
                        paused_for_restart = True
                        nb_walker_is[:] = -1
                        nb_prev_is[:] = -1
                        nb_walker_steps_arr[:] = 0
                        nb_spawn_shells[:] = -1
                    steps_left -= chunk
                    if steps_left > 0 and not paused_for_restart:
                        pygame.event.pump()
            else:
                while steps_left > 0 and not paused_for_restart:
                    chunk = SIM_STEP_CHUNK if steps_left > SIM_STEP_CHUNK else steps_left
                    for _ in range(chunk):
                        if bench_mode:
                            run_steps_total += 1
                            bench_window_steps += 1
                        if walker_i is None:
                            if dynamic_spawn and circle_pixels:
                                target_shell = max_shell_reached + dynamic_spawn_margin
                                if target_shell > radius:
                                    target_shell = radius
                                lo = prev_nonempty[target_shell]
                                hi = next_nonempty[target_shell]
                                if lo == -1 and hi == -1:
                                    candidate_pool = circle_pixels
                                    candidate_pool_len = circle_len
                                elif lo == -1:
                                    candidate_pool = shell_pixels[hi]
                                    candidate_pool_len = shell_lens[hi]
                                elif hi == -1:
                                    candidate_pool = shell_pixels[lo]
                                    candidate_pool_len = shell_lens[lo]
                                else:
                                    lo_dist = target_shell - lo
                                    hi_dist = hi - target_shell
                                    if lo_dist < hi_dist:
                                        candidate_pool = shell_pixels[lo]
                                        candidate_pool_len = shell_lens[lo]
                                    elif hi_dist < lo_dist:
                                        candidate_pool = shell_pixels[hi]
                                        candidate_pool_len = shell_lens[hi]
                                    else:
                                        if random_random() < 0.5:
                                            candidate_pool = shell_pixels[lo]
                                            candidate_pool_len = shell_lens[lo]
                                        else:
                                            candidate_pool = shell_pixels[hi]
                                            candidate_pool_len = shell_lens[hi]
                                candidate_i = candidate_pool[randrange(candidate_pool_len)]
                            else:
                                candidate_i = start_pixels[randrange(start_len)]
                            if lit_local[candidate_i]:
                                if start_hit_streak_limit is not None:
                                    start_hit_streak += 1
                                    if start_hit_streak >= start_hit_streak_limit:
                                        done_elapsed = time.perf_counter() - run_start_time
                                        print(f"Run complete in {format_duration(done_elapsed)}")
                                        if bench_mode:
                                            print(
                                                f"[bench] total_steps={run_steps_total:,} total_sticks={run_sticks_total:,} "
                                                f"avg_steps/s={((run_steps_total / done_elapsed) if done_elapsed > 0 else 0.0):,.0f} "
                                                f"avg_sticks/s={((run_sticks_total / done_elapsed) if done_elapsed > 0 else 0.0):,.0f}"
                                            )
                                        paused_for_restart = True
                                        break
                                continue
                            walker_i = candidate_i
                            spawn_shell = shell_of_i_local[candidate_i]
                            prev_i = -1
                            walker_steps = 0
                            if start_hit_streak_limit is not None:
                                start_hit_streak = 0

                        x = walker_i % w
                        y = walker_i // w

                        if lit_local[walker_i] == 0 and has_lit_neighbor_fn(
                            walker_i, x, y, lit_local, prev_i, dirs, w, h
                        ):
                            lit_local[walker_i] = 1
                            lit_count += 1
                            if bench_mode:
                                run_sticks_total += 1
                                bench_window_sticks += 1
                            stuck_shell = shell_of_i_local[walker_i]
                            if stuck_shell > max_shell_reached:
                                max_shell_reached = stuck_shell
                            if color_source_local == "spawn":
                                color_shell = spawn_shell if spawn_shell is not None else stuck_shell
                            else:
                                color_shell = stuck_shell
                            if render_enabled:
                                if color_mode_local:
                                    palette_idx = (color_shell * palette_last) // radius_local if radius_local > 0 else 0
                                    if palette_idx < 0:
                                        palette_idx = 0
                                    elif palette_idx > palette_last:
                                        palette_idx = palette_last
                                    stuck_r = palette_r[palette_idx]
                                    stuck_g = palette_g[palette_idx]
                                    stuck_b = palette_b[palette_idx]
                                    stuck_color = (stuck_r, stuck_g, stuck_b)
                                else:
                                    stuck_r, stuck_g, stuck_b = white_r, white_g, white_b
                                    stuck_color = WHITE
                                if render_mode_local == "blit" and canvas_local is not None:
                                    if frame_rgb is None:
                                        frame_rgb = pygame.surfarray.pixels3d(canvas_local)
                                    frame_rgb[x, y, 0] = stuck_r
                                    frame_rgb[x, y, 1] = stuck_g
                                    frame_rgb[x, y, 2] = stuck_b
                                    render_dirty = True
                                else:
                                    screen.set_at((x, y), stuck_color)
                            if stop_on_boundary_local and boundary_mask_local[walker_i]:
                                done_elapsed = time.perf_counter() - run_start_time
                                print(f"Run complete in {format_duration(done_elapsed)}")
                                if bench_mode:
                                    print(
                                        f"[bench] total_steps={run_steps_total:,} total_sticks={run_sticks_total:,} "
                                        f"avg_steps/s={((run_steps_total / done_elapsed) if done_elapsed > 0 else 0.0):,.0f} "
                                        f"avg_sticks/s={((run_sticks_total / done_elapsed) if done_elapsed > 0 else 0.0):,.0f}"
                                    )
                                paused_for_restart = True
                                walker_i = None
                                prev_i = -1
                                walker_steps = 0
                                spawn_shell = None
                                break
                            walker_i = None
                            prev_i = -1
                            walker_steps = 0
                            spawn_shell = None
                            continue

                        moved = False
                        for _try in range(step_n):
                            step_i = randrange(step_n)
                            dx = step_dx[step_i]
                            dy = step_dy[step_i]
                            nx, ny = x + dx, y + dy
                            if 0 <= nx < w and 0 <= ny < h:
                                ni = ny * w + nx
                                if not in_circle_local[ni]:
                                    continue
                                prev_i = walker_i
                                walker_i = ni
                                walker_steps += 1
                                moved = True
                                break
                        if not moved:
                            walker_i = None
                            prev_i = -1
                            walker_steps = 0
                            spawn_shell = None
                            continue

                        if max_walk_steps > 0 and walker_steps >= max_walk_steps:
                            walker_i = None
                            prev_i = -1
                            walker_steps = 0
                            spawn_shell = None
                    steps_left -= chunk
                    if steps_left > 0 and not paused_for_restart:
                        pygame.event.pump()

            frame_no += 1
            now = time.perf_counter()
            if bench_mode and now - bench_last_at >= bench_interval:
                window_dt = now - bench_last_at
                steps_per_sec = bench_window_steps / window_dt if window_dt > 0 else 0.0
                sticks_per_sec = bench_window_sticks / window_dt if window_dt > 0 else 0.0
                print(
                    f"[bench] t={format_duration(now - run_start_time)} "
                    f"steps/s={steps_per_sec:,.0f} sticks/s={sticks_per_sec:,.0f} "
                    f"total_steps={run_steps_total:,} total_sticks={run_sticks_total:,}"
                )
                bench_window_steps = 0
                bench_window_sticks = 0
                bench_last_at = now
            elapsed_now = now - run_start_time if done_elapsed is None else done_elapsed
            saved_recent = now < saved_notice_until
            do_render = render_enabled and (saved_recent or (frame_no % render_every == 0))
            if do_render:
                fps_now = safe_fps(clock)
                title_state = (False, lit_count, int(fps_now * 10), int(elapsed_now), saved_recent)
                if now >= next_title_at and title_state != last_title_state:
                    update_title(fps_now, lit_count, False, elapsed_now, saved_recent)
                    last_title_state = title_state
                    next_title_at = now + TITLE_UPDATE_INTERVAL
                flush_render()
                if saved_recent:
                    pygame.draw.rect(screen, (20, 35, 20), (8, 8, 22, 16))
                    pygame.draw.rect(screen, (90, 180, 90), (8, 8, 22, 16), 1)
                    pygame.draw.circle(screen, (140, 255, 140), (19, 16), 4)
                pygame.display.flip()
            if fps_cap > 0:
                clock.tick(fps_cap)
            else:
                clock.tick(0)
    finally:
        pygame.quit()


if __name__ == "__main__":
    main()
