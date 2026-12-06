#!/usr/bin/env python3
"""
Generate a pseudo-random, non-repeating pixel erase order with O(1) extra RAM.

This uses a keyed Feistel permutation over a power-of-two domain with cycle-walking.
For a screen with N = width * height pixels:
  - pick m = next power of 2 >= N
  - build a reversible permutation on [0, m)
  - for each k in [0, N), apply the permutation repeatedly until the result lands in [0, N)

Because the permutation is bijective, each valid pixel index appears exactly once.
Cycle-walking guarantees exactly N outputs with no rejection — the outer loop runs N times.
"""

from __future__ import annotations

import argparse
import hashlib
import math
import random
from typing import Iterator, Tuple


def _splitmix64(x: int) -> int:
    """Fast 64-bit mixing function for round keys and round function."""
    x = (x + 0x9E3779B97F4A7C15) & 0xFFFFFFFFFFFFFFFF
    x = (x ^ (x >> 30)) * 0xBF58476D1CE4E5B9 & 0xFFFFFFFFFFFFFFFF
    x = (x ^ (x >> 27)) * 0x94D049BB133111EB & 0xFFFFFFFFFFFFFFFF
    return (x ^ (x >> 31)) & 0xFFFFFFFFFFFFFFFF


def _seed_to_u64(seed: str) -> int:
    digest = hashlib.blake2b(seed.encode("utf-8"), digest_size=8).digest()
    return int.from_bytes(digest, "little")


def _round_keys(seed: int, rounds: int) -> list[int]:
    keys = []
    x = seed & 0xFFFFFFFFFFFFFFFF
    for _ in range(rounds):
        x = _splitmix64(x)
        keys.append(x)
    return keys


def _round_constants(rounds: int) -> list[int]:
    return [((i + 1) * 0x9E3779B97F4A7C15) & 0xFFFFFFFFFFFFFFFF for i in range(rounds)]


def _round_mix(value: int, key: int, round_const: int, target_mask: int) -> int:
    """
    Round function for both halves: deterministic keyed mix reduced to target width.
    """
    mixed_in = (value ^ key ^ round_const) & 0xFFFFFFFFFFFFFFFF
    return _splitmix64(mixed_in) & target_mask


def _feistel_permute(x: int, bits: int, keys: list[int], round_consts: list[int] | None = None) -> int:
    """
    Feistel-style permutation over [0, 2^bits), supports odd/even bit counts.

    For odd bits, this uses an unbalanced split (right side has one extra bit).
    """
    if bits < 0:
        raise ValueError("bits must be non-negative")
    if bits == 0:
        return 0
    if bits == 1:
        # Tiny special case: still a bijection over {0,1}.
        return x ^ (keys[0] & 1)
    if round_consts is None:
        round_consts = _round_constants(len(keys))

    left_bits = bits // 2
    right_bits = bits - left_bits
    left_mask = (1 << left_bits) - 1
    right_mask = (1 << right_bits) - 1

    l = (x >> right_bits) & left_mask
    r = x & right_mask

    for i, key in enumerate(keys):
        rc = round_consts[i]
        if i % 2 == 0:
            # Mix right -> left (smaller side for odd bits).
            f = _round_mix(r, key, rc, left_mask)
            l ^= f
        else:
            # Mix left -> right.
            f = _round_mix(l, key, rc, right_mask)
            r ^= f

    return ((l & left_mask) << right_bits) | (r & right_mask)


def _feistel_unpermute(x: int, bits: int, keys: list[int], round_consts: list[int] | None = None) -> int:
    """
    Inverse of _feistel_permute for the same bit width and keys.
    """
    if bits < 0:
        raise ValueError("bits must be non-negative")
    if bits == 0:
        return 0
    if bits == 1:
        return x ^ (keys[0] & 1)
    if round_consts is None:
        round_consts = _round_constants(len(keys))

    left_bits = bits // 2
    right_bits = bits - left_bits
    left_mask = (1 << left_bits) - 1
    right_mask = (1 << right_bits) - 1

    l = (x >> right_bits) & left_mask
    r = x & right_mask

    for i in range(len(keys) - 1, -1, -1):
        key = keys[i]
        rc = round_consts[i]
        if i % 2 == 0:
            f = _round_mix(r, key, rc, left_mask)
            l ^= f
        else:
            f = _round_mix(l, key, rc, right_mask)
            r ^= f

    return ((l & left_mask) << right_bits) | (r & right_mask)


def _next_power_of_two(n: int) -> int:
    if n <= 1:
        return 1
    return 1 << (n - 1).bit_length()


def pixel_order(width: int, height: int, seed: str = "demo", rounds: int = 8) -> Iterator[Tuple[int, int]]:
    """
    Yield (x, y) pixels in pseudo-random order without repeats.

    Memory usage is O(1) besides a few integers and round keys.
    Uses cycle-walking: for each k in [0, N) apply the permutation until the result
    lands in [0, N). Produces exactly N outputs with no rejection sampling.
    """
    if width <= 0 or height <= 0:
        raise ValueError("width and height must be positive")
    if rounds <= 0:
        raise ValueError("rounds must be positive")

    n = width * height
    m = _next_power_of_two(n)
    bits = m.bit_length() - 1

    seed_u64 = _seed_to_u64(seed)
    keys = _round_keys(seed_u64, rounds)
    round_consts = _round_constants(rounds)

    for k in range(n):
        x = k
        while True:
            x = _feistel_permute(x, bits, keys, round_consts=round_consts)
            if x < n:
                break
        py, px = divmod(x, width)
        yield px, py


def pixel_order_fisher_yates(width: int, height: int, seed: str = "demo") -> Iterator[Tuple[int, int]]:
    """
    Yield (x, y) in shuffled deck-of-cards order.

    Uses O(N) memory for the shuffled index list.
    """
    if width <= 0 or height <= 0:
        raise ValueError("width and height must be positive")

    n = width * height
    rng = random.Random(_seed_to_u64(seed))
    indices = list(range(n))
    rng.shuffle(indices)
    for idx in indices:
        py, px = divmod(idx, width)
        yield px, py


def _affine_params(n: int, seed: str) -> tuple[int, int]:
    """
    Choose affine permutation params for x = (a*k + b) mod n.
    Requires gcd(a, n) == 1 for a true permutation.
    """
    if n <= 0:
        raise ValueError("n must be positive")

    s0 = _seed_to_u64(seed)
    # Start from an odd candidate to improve odds of coprimality for even n.
    a = ((s0 | 1) % n) or 1
    while math.gcd(a, n) != 1:
        a = (a + 2) % n
        if a == 0:
            a = 1

    b = _splitmix64(s0 ^ 0xA5A5A5A5A5A5A5A5) % n
    return a, b


def pixel_order_affine(width: int, height: int, seed: str = "demo") -> Iterator[Tuple[int, int]]:
    """
    Yield (x, y) via affine permutation over [0, N): x = (a*k + b) mod N.

    O(1) extra memory, no rejection sampling.
    """
    if width <= 0 or height <= 0:
        raise ValueError("width and height must be positive")

    n = width * height
    a, b = _affine_params(n, seed)
    for k in range(n):
        idx = (a * k + b) % n
        py, px = divmod(idx, width)
        yield px, py


def animate_erase(
    width: int,
    height: int,
    seed: str,
    rounds: int,
    algorithm: str = "permutation",
    scale: int = 4,
    pixels_per_frame: int = 5_000,
    frame_delay_ms: int = 0,
    start_color: Tuple[int, int, int] = (255, 255, 255),
    erase_color: Tuple[int, int, int] = (0, 0, 0),
) -> None:
    """
    Visualize the erase order in a pygame window.
    """
    try:
        import pygame
    except ImportError as exc:
        raise RuntimeError("pygame is required for --animate mode") from exc

    if scale <= 0:
        raise ValueError("scale must be positive")
    if pixels_per_frame <= 0:
        raise ValueError("pixels_per_frame must be positive")
    if frame_delay_ms < 0:
        raise ValueError("frame_delay_ms must be >= 0")

    pygame.init()
    window = pygame.display.set_mode((width * scale, height * scale))
    pygame.display.set_caption("Permutation Erase Demo")

    def _is_focus_gained(ev: object) -> bool:
        # pygame 2 focus events typically come through WINDOWEVENT.
        if hasattr(pygame, "WINDOWEVENT") and getattr(ev, "type", None) == pygame.WINDOWEVENT:
            return getattr(ev, "event", None) == getattr(pygame, "WINDOWEVENT_FOCUS_GAINED", object())
        # Legacy fallbacks.
        if hasattr(pygame, "WINDOWFOCUSGAINED") and getattr(ev, "type", None) == pygame.WINDOWFOCUSGAINED:
            return True
        if getattr(ev, "type", None) == pygame.ACTIVEEVENT:
            return getattr(ev, "gain", 0) == 1 and getattr(ev, "state", 0) != 0
        return False

    # Draw onto a 1:1 surface, then scale to window each frame.
    surf = pygame.Surface((width, height))
    surf.fill(start_color)
    erase_mapped = surf.map_rgb(erase_color)

    try:
        import numpy as np
    except ImportError:
        np = None

    if algorithm == "fisher-yates":
        order = pixel_order_fisher_yates(width, height, seed=seed)
        algo_label = "Fisher-Yates"
    elif algorithm == "affine":
        order = pixel_order_affine(width, height, seed=seed)
        algo_label = "Affine"
    else:
        order = pixel_order(width, height, seed=seed, rounds=rounds)
        algo_label = "Permutation"

    total = width * height
    erased = 0
    clock = pygame.time.Clock()
    running = True
    close_requested = False

    pygame.display.set_caption(f"{algo_label} Erase Demo")

    while running and erased < total:
        for event in pygame.event.get():
            if event.type == pygame.QUIT:
                running = False
            elif event.type == pygame.KEYDOWN and event.key == pygame.K_ESCAPE:
                running = False
            elif event.type in (pygame.MOUSEBUTTONDOWN, pygame.MOUSEBUTTONUP):
                # Remember click so a near-finish click closes at completion.
                close_requested = True

        batch = min(pixels_per_frame, total - erased)
        if np is not None:
            xs = np.empty(batch, dtype=np.intp)
            ys = np.empty(batch, dtype=np.intp)
            for i in range(batch):
                x, y = next(order)
                xs[i] = x
                ys[i] = y
            pix = pygame.surfarray.pixels2d(surf)
            pix[xs, ys] = erase_mapped
            del pix
            erased += batch
        else:
            for _ in range(batch):
                x, y = next(order)
                surf.set_at((x, y), erase_color)
                erased += 1

        scaled = pygame.transform.scale(surf, (width * scale, height * scale))
        window.blit(scaled, (0, 0))
        pygame.display.flip()
        clock.tick(60)
        if frame_delay_ms > 0:
            pygame.time.delay(frame_delay_ms)

    if running and erased >= total:
        if close_requested:
            pygame.quit()
            return
        # Draw final frame once, then wait for a key press or window close.
        scaled = pygame.transform.scale(surf, (width * scale, height * scale))
        window.blit(scaled, (0, 0))
        pygame.display.flip()
        pygame.display.set_caption(f"{algo_label} Erase Demo (complete - press any key/click to close)")

        # If input arrived right as we completed, honor it immediately.
        for event in pygame.event.get():
            if event.type == pygame.QUIT:
                running = False
                break
            if event.type == pygame.KEYDOWN:
                running = False
                break
            if event.type in (pygame.MOUSEBUTTONDOWN, pygame.MOUSEBUTTONUP):
                running = False
                break
            if _is_focus_gained(event):
                running = False
                break

        waiting = running
        key_focused_start = pygame.key.get_focused()
        mouse_focused_start = pygame.mouse.get_focused()
        display_active_start = pygame.display.get_active()
        while waiting:
            events = pygame.event.get()
            for event in events:
                if event.type == pygame.QUIT:
                    waiting = False
                    break
                if event.type == pygame.KEYDOWN:
                    waiting = False
                    break
                if event.type in (pygame.MOUSEBUTTONDOWN, pygame.MOUSEBUTTONUP):
                    waiting = False
                    break
                if _is_focus_gained(event):
                    waiting = False
                    break

            # WSLg may focus the window on first click without forwarding the
            # click event to the app. If we started unfocused, treat focus gain
            # itself as a close signal.
            if waiting and not key_focused_start and pygame.key.get_focused():
                waiting = False
            if waiting and not mouse_focused_start and pygame.mouse.get_focused():
                waiting = False
            if waiting and not display_active_start and pygame.display.get_active():
                waiting = False
            if waiting and any(pygame.mouse.get_pressed(5)):
                waiting = False

            if waiting:
                pygame.time.wait(10)

    pygame.quit()


def _main() -> None:
    parser = argparse.ArgumentParser(description="Pseudo-random non-repeating pixel order with O(1) RAM.")
    parser.add_argument("--width", type=int, default=8)
    parser.add_argument("--height", type=int, default=6)
    parser.add_argument("--seed", type=str, default="demo")
    parser.add_argument("--rounds", type=int, default=8, help="Feistel rounds (8 matches FF3; more = better mixing, slower)")
    parser.add_argument(
        "--algorithm",
        choices=("permutation", "fisher-yates", "affine"),
        default="permutation",
        help="Erase order generator; default is low-RAM Feistel permutation",
    )
    parser.add_argument("--show", type=int, default=20, help="How many coordinates to print")
    parser.add_argument("--verify", action="store_true", help="Verify full coverage and no duplicates")
    parser.add_argument("--animate", action="store_true", help="Open a pygame window and animate erase")
    parser.add_argument("--scale", type=int, default=4, help="Window scale factor per pixel for --animate")
    parser.add_argument(
        "--pixels-per-frame",
        type=int,
        default=5_000,
        help="How many pixels to erase each rendered frame in --animate mode",
    )
    parser.add_argument(
        "--frame-delay-ms",
        type=int,
        default=0,
        help="Extra delay per rendered frame in --animate mode (for slower animation)",
    )
    args = parser.parse_args()

    if args.animate:
        animate_erase(
            width=args.width,
            height=args.height,
            seed=args.seed,
            rounds=args.rounds,
            algorithm=args.algorithm,
            scale=args.scale,
            pixels_per_frame=args.pixels_per_frame,
            frame_delay_ms=args.frame_delay_ms,
        )
        return

    if args.algorithm == "fisher-yates":
        gen = pixel_order_fisher_yates(args.width, args.height, seed=args.seed)
    elif args.algorithm == "affine":
        gen = pixel_order_affine(args.width, args.height, seed=args.seed)
    else:
        gen = pixel_order(args.width, args.height, seed=args.seed, rounds=args.rounds)

    shown = []
    for _ in range(min(args.show, args.width * args.height)):
        shown.append(next(gen))

    print(f"screen: {args.width}x{args.height} ({args.width * args.height} pixels)")
    print(f"algorithm={args.algorithm}, seed={args.seed!r}, rounds={args.rounds}")
    print(f"first {len(shown)} coordinates:")
    for i, (x, y) in enumerate(shown):
        print(f"{i:4d}: ({x},{y})")

    if args.verify:
        if args.algorithm == "fisher-yates":
            all_pixels = list(pixel_order_fisher_yates(args.width, args.height, seed=args.seed))
        elif args.algorithm == "affine":
            all_pixels = list(pixel_order_affine(args.width, args.height, seed=args.seed))
        else:
            all_pixels = list(pixel_order(args.width, args.height, seed=args.seed, rounds=args.rounds))
        unique = len(set(all_pixels))
        total = args.width * args.height
        print("\nverification:")
        print(f" generated: {len(all_pixels)}")
        print(f" unique:    {unique}")
        print(f" expected:  {total}")
        print(f" no-dup:    {unique == total}")

        if args.algorithm == "permutation":
            n = args.width * args.height
            m = _next_power_of_two(n)
            bits = m.bit_length() - 1
            keys = _round_keys(_seed_to_u64(args.seed), args.rounds)
            round_consts = _round_constants(args.rounds)
            sample = min(m, 10_000)
            roundtrip_ok = True
            for v in range(sample):
                y = _feistel_permute(v, bits, keys, round_consts=round_consts)
                z = _feistel_unpermute(y, bits, keys, round_consts=round_consts)
                if z != v:
                    roundtrip_ok = False
                    break
            print(f" roundtrip: {roundtrip_ok} (tested {sample} values in [0, 2^{bits}))")

            # Full-domain bijection test on a small fixed bit-size.
            test_bits = 12
            test_m = 1 << test_bits
            probe = [_feistel_permute(v, test_bits, keys, round_consts=round_consts) for v in range(test_m)]
            bijection_ok = len(set(probe)) == test_m
            small_inverse_ok = all(
                _feistel_unpermute(y, test_bits, keys, round_consts=round_consts) == v for v, y in enumerate(probe)
            )
            print(f" bijection: {bijection_ok} (full domain at 2^{test_bits})")
            print(f" inverse:   {small_inverse_ok} (full domain at 2^{test_bits})")


if __name__ == "__main__":
    _main()
