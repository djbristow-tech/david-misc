#!/usr/bin/env python3
import os
import time
import pygame
import random
import signal
import atexit

try:
    from numba import njit as _njit
    _NUMBA = True
except ImportError:
    _NUMBA = False

# -------- Tunables --------
WIDTH, HEIGHT = 800, 600
FPS = 60
STEPS_PER_FRAME = 8         # '+' / '-' adjust live
SEEK_MULTIPLIER = 64        # extra simulation speed while finding cycle
ACCEL_FP = 26               # ~0.10 * 256
MAX_SPEED_FP = 6 * 256      # ~6 px/step (fixed-point)
SHOW_HUD = True             # on-canvas HUD (FPS + message)
DEBUG_INPUT = False         # print input events to terminal for troubleshooting
MAX_CYCLE_STATES = 3_000_000
OVERDRAW_STREAK_LIMIT = 1000

# -------- Fixed-point helpers (Q8.8) --------
SCALE = 256
def fp_to_int(fp: int) -> int: return fp >> 8

def rand_bright_color():
    return tuple(random.randint(80, 255) for _ in range(3))

def alloc_visited_bitmap():
    return bytearray(WIDTH * HEIGHT)  # 1 byte/pixel

def idx_of(xi, yi): return yi * WIDTH + xi

def advance_state(x, y, vx, vy, cx, cy):
    ax = ACCEL_FP if x < cx else -ACCEL_FP
    ay = ACCEL_FP if y < cy else -ACCEL_FP
    vx += ax
    vy += ay

    if vx >  MAX_SPEED_FP: vx =  MAX_SPEED_FP
    if vx < -MAX_SPEED_FP: vx = -MAX_SPEED_FP
    if vy >  MAX_SPEED_FP: vy =  MAX_SPEED_FP
    if vy < -MAX_SPEED_FP: vy = -MAX_SPEED_FP

    x += vx
    y += vy

    maxx = (WIDTH - 1) * SCALE
    maxy = (HEIGHT - 1) * SCALE
    if x < 0: x = 0; vx = 0
    elif x > maxx: x = maxx; vx = 0
    if y < 0: y = 0; vy = 0
    elif y > maxy: y = maxy; vy = 0

    xi, yi = fp_to_int(x), fp_to_int(y)
    return x, y, vx, vy, xi, yi

if _NUMBA:
    @_njit(cache=True)
    def _step_nb(x, y, vx, vy, cx, cy, accel, maxspd, scale, w, h):
        ax = accel if x < cx else -accel
        ay = accel if y < cy else -accel
        vx += ax; vy += ay
        if vx >  maxspd: vx =  maxspd
        if vx < -maxspd: vx = -maxspd
        if vy >  maxspd: vy =  maxspd
        if vy < -maxspd: vy = -maxspd
        x += vx; y += vy
        maxx = (w - 1) * scale
        maxy = (h - 1) * scale
        if x < 0:      x = 0;    vx = 0
        elif x > maxx: x = maxx; vx = 0
        if y < 0:      y = 0;    vy = 0
        elif y > maxy: y = maxy; vy = 0
        return x, y, vx, vy

    @_njit(cache=True)
    def _find_cycle_nb(x0, y0, vx0, vy0, cx, cy, accel, maxspd, scale, w, h, max_states):
        """Floyd's tortoise-and-hare cycle detection. Returns (cx, cy, cvx, cvy, length)."""
        # Phase 1: detect collision
        tx, ty, tvx, tvy = x0, y0, vx0, vy0
        hx, hy, hvx, hvy = x0, y0, vx0, vy0
        found = False
        for _ in range(max_states):
            tx, ty, tvx, tvy = _step_nb(tx, ty, tvx, tvy, cx, cy, accel, maxspd, scale, w, h)
            hx, hy, hvx, hvy = _step_nb(hx, hy, hvx, hvy, cx, cy, accel, maxspd, scale, w, h)
            hx, hy, hvx, hvy = _step_nb(hx, hy, hvx, hvy, cx, cy, accel, maxspd, scale, w, h)
            if tx == hx and ty == hy and tvx == hvx and tvy == hvy:
                found = True
                break
        if not found:
            return x0, y0, vx0, vy0, 1
        # Phase 2: find cycle start
        tx, ty, tvx, tvy = x0, y0, vx0, vy0
        while not (tx == hx and ty == hy and tvx == hvx and tvy == hvy):
            tx, ty, tvx, tvy = _step_nb(tx, ty, tvx, tvy, cx, cy, accel, maxspd, scale, w, h)
            hx, hy, hvx, hvy = _step_nb(hx, hy, hvx, hvy, cx, cy, accel, maxspd, scale, w, h)
        sx, sy, svx, svy = tx, ty, tvx, tvy
        # Phase 3: measure cycle length
        length = 1
        hx, hy, hvx, hvy = _step_nb(sx, sy, svx, svy, cx, cy, accel, maxspd, scale, w, h)
        while not (hx == sx and hy == sy and hvx == svx and hvy == svy):
            hx, hy, hvx, hvy = _step_nb(hx, hy, hvx, hvy, cx, cy, accel, maxspd, scale, w, h)
            length += 1
        return sx, sy, svx, svy, length

def save_png(screen):
    ts = time.strftime("%Y%m%d-%H%M%S")
    fname = f"center_attractor_{ts}.png"
    pygame.image.save(screen, fname)
    print("Saved", fname)

def reset_run(screen):
    screen.fill((0, 0, 0))
    color = rand_bright_color()

    # integer start pixel
    xi = random.randrange(0, WIDTH)
    yi = random.randrange(0, HEIGHT)

    # fixed-point state
    x = xi * SCALE
    y = yi * SCALE
    vx = vy = 0

    visited = alloc_visited_bitmap()
    return x, y, vx, vy, color, visited

def draw_hud(screen, font, fps, paused, steps_per_frame, status_text=None):
    """Draw a status HUD and clear its background so it doesn't smear."""
    # Background behind HUD area (tweak width/height if you change text)
    pygame.draw.rect(screen, (0, 0, 0), (6, 6, 790, 44))  # clear
    # Line 1: FPS & steps
    line1 = font.render(f"FPS: {fps:5.1f}  Steps/frame: {steps_per_frame}", True, (200, 200, 200))
    screen.blit(line1, (10, 10))
    # Line 2: paused or status message
    if status_text:
        line2 = font.render(status_text, True, (255, 255, 255))
        screen.blit(line2, (10, 30))
    elif paused:
        msg = "Done. Press any key to restart (ESC quits, S saves)."
        line2 = font.render(msg, True, (255, 255, 255))
        screen.blit(line2, (10, 30))

def main():
    pygame.init()
    atexit.register(pygame.quit)
    screen = pygame.display.set_mode((WIDTH, HEIGHT))
    clock  = pygame.time.Clock()
    font   = pygame.font.SysFont(None, 18)

    print("SDL video driver:", pygame.display.get_driver())
    print("DISPLAY:", os.environ.get("DISPLAY"))
    print("WAYLAND_DISPLAY:", os.environ.get("WAYLAND_DISPLAY"))
    if _NUMBA:
        print("Warming up Numba JIT...", end=" ", flush=True)
        _find_cycle_nb(0, 0, 0, 0, 102400, 76800, ACCEL_FP, MAX_SPEED_FP, SCALE, WIDTH, HEIGHT, 200)
        print("done.")

    # centers in fixed-point
    cx = (WIDTH  * SCALE) // 2
    cy = (HEIGHT * SCALE) // 2

    x, y, vx, vy, color, visited = reset_run(screen)
    seen_states = {}
    seek_steps = 0
    draw_steps_left = None
    overdraw_streak = 0
    pygame.display.flip()
    running = True
    paused_for_restart = False

    global STEPS_PER_FRAME

    def _request_exit(_signum, _frame):
        nonlocal running
        running = False

    signal.signal(signal.SIGINT, _request_exit)
    signal.signal(signal.SIGTERM, _request_exit)

    try:
        while running:
            # --- events ---
            for e in pygame.event.get():
                if DEBUG_INPUT and e.type in (pygame.KEYDOWN, pygame.MOUSEBUTTONDOWN, pygame.WINDOWFOCUSGAINED, pygame.WINDOWFOCUSLOST):
                    if e.type == pygame.KEYDOWN:
                        print(f"KEYDOWN key={e.key} name={pygame.key.name(e.key)} mod={e.mod}")
                    elif e.type == pygame.MOUSEBUTTONDOWN:
                        print(f"MOUSEBUTTONDOWN button={e.button} pos={e.pos}")
                    elif e.type == pygame.WINDOWFOCUSGAINED:
                        print("WINDOWFOCUSGAINED")
                    elif e.type == pygame.WINDOWFOCUSLOST:
                        print("WINDOWFOCUSLOST")

                if e.type == pygame.QUIT:
                    running = False
                elif e.type == pygame.KEYDOWN:
                    if e.key in (pygame.K_ESCAPE, pygame.K_q):
                        running = False
                    elif e.key == pygame.K_s:
                        save_png(screen)
                    elif e.key in (pygame.K_PLUS, pygame.K_EQUALS):
                        STEPS_PER_FRAME = min(64, STEPS_PER_FRAME + 1)
                    elif e.key == pygame.K_MINUS:
                        STEPS_PER_FRAME = max(1,  STEPS_PER_FRAME - 1)
                    elif paused_for_restart:
                        x, y, vx, vy, color, visited = reset_run(screen)
                        seen_states = {}
                        seek_steps = 0
                        draw_steps_left = None
                        overdraw_streak = 0
                        pygame.display.flip()
                        paused_for_restart = False
                elif e.type == pygame.MOUSEBUTTONDOWN and paused_for_restart:
                    x, y, vx, vy, color, visited = reset_run(screen)
                    seen_states = {}
                    seek_steps = 0
                    draw_steps_left = None
                    overdraw_streak = 0
                    pygame.display.flip()
                    paused_for_restart = False

            if not running:
                break

            if paused_for_restart:
                # Fallback for environments where KEYDOWN/CLICK events may not fire
                # reliably after pause (focus/backend quirks).
                pygame.event.pump()
                keys = pygame.key.get_pressed()
                mouse_buttons = pygame.mouse.get_pressed(3)
                if keys[pygame.K_ESCAPE] or keys[pygame.K_q]:
                    running = False
                    continue
                if any(keys) or any(mouse_buttons):
                    if DEBUG_INPUT:
                        print("Paused fallback input detected; restarting run.")
                    x, y, vx, vy, color, visited = reset_run(screen)
                    seen_states = {}
                    seek_steps = 0
                    draw_steps_left = None
                    overdraw_streak = 0
                    pygame.display.flip()
                    paused_for_restart = False
                    continue

                # Only HUD text on-canvas; no smearing because we clear its rect
                if SHOW_HUD:
                    draw_hud(screen, font, clock.get_fps(), True, STEPS_PER_FRAME)
                # Also mirror status in titlebar if you prefer:
                pygame.display.set_caption(
                    f"Done. Any key to restart (ESC/Q quits, S saves) | Steps/frame={STEPS_PER_FRAME}"
                )
                pygame.display.flip()
                clock.tick(FPS)
                continue

            # --- fast seek via Numba Floyd's cycle detection ---
            if draw_steps_left is None and _NUMBA:
                nx, ny, nvx, nvy, cycle_len = _find_cycle_nb(
                    x, y, vx, vy, cx, cy,
                    ACCEL_FP, MAX_SPEED_FP, SCALE, WIDTH, HEIGHT, MAX_CYCLE_STATES,
                )
                x, y, vx, vy = nx, ny, nvx, nvy
                draw_steps_left = cycle_len
                screen.fill((0, 0, 0))
                visited = alloc_visited_bitmap()
                overdraw_streak = 0
                xi0, yi0 = fp_to_int(x), fp_to_int(y)
                i0 = idx_of(xi0, yi0)
                visited[i0] = 1
                screen.set_at((xi0, yi0), color)
                draw_steps_left -= 1
                if draw_steps_left <= 0:
                    paused_for_restart = True

            # --- physics (fixed-point), multiple steps per frame ---
            steps_this_frame = STEPS_PER_FRAME if draw_steps_left is not None else STEPS_PER_FRAME * SEEK_MULTIPLIER
            for _ in range(steps_this_frame):
                if draw_steps_left is None:
                    state = (x, y, vx, vy)
                    first_seen_at = seen_states.get(state)
                    if first_seen_at is not None:
                        cycle_len = seek_steps - first_seen_at
                        if cycle_len <= 0:
                            cycle_len = 1
                        draw_steps_left = cycle_len
                        screen.fill((0, 0, 0))
                        visited = alloc_visited_bitmap()
                        overdraw_streak = 0
                        # Draw the first cycle state immediately so the render
                        # starts from its actual starting location.
                        xi0, yi0 = fp_to_int(x), fp_to_int(y)
                        i0 = idx_of(xi0, yi0)
                        visited[i0] = 1
                        screen.set_at((xi0, yi0), color)
                        draw_steps_left -= 1
                        if draw_steps_left <= 0:
                            paused_for_restart = True
                            break
                    else:
                        seen_states[state] = seek_steps
                        seek_steps += 1
                        if seek_steps >= MAX_CYCLE_STATES:
                            draw_steps_left = 1
                        x, y, vx, vy, _, _ = advance_state(x, y, vx, vy, cx, cy)
                        continue

                x, y, vx, vy, xi, yi = advance_state(x, y, vx, vy, cx, cy)
                i = idx_of(xi, yi)
                if visited[i] == 0:
                    visited[i] = 1
                    screen.set_at((xi, yi), color)
                    overdraw_streak = 0
                else:
                    overdraw_streak += 1

                if overdraw_streak >= OVERDRAW_STREAK_LIMIT:
                    paused_for_restart = True
                    break
                draw_steps_left -= 1
                if draw_steps_left <= 0:
                    paused_for_restart = True
                    break

            # HUD: clear area then draw; no smearing
            if SHOW_HUD:
                status = None
                if draw_steps_left is None:
                    status = f"Seeking cycle... {seek_steps} states"
                draw_hud(screen, font, clock.get_fps(), False, STEPS_PER_FRAME, status)

            pygame.display.flip()
            clock.tick(FPS)
    finally:
        pygame.quit()

if __name__ == "__main__":
    main()
