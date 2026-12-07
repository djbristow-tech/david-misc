#!/usr/bin/env python3
# maze3.py: maze2.py's generator, drawn as classic thin walls.
#
# maze2.py lights up the corridors and leaves the walls as black gaps, and it
# finds where it can go by reading pixels back from the screen. Here the maze
# lives in a grid of cells instead: the screen starts as a full grid of walls,
# and each straight run the generator carves knocks out the walls along it.
# The algorithm is maze2.py's: random start, branch points on a stack, straight
# runs of random length, and at a dead end jump to a random branch point.
# With --color, each run gets its own random colour as in maze2.py: it fills
# the cells it carves and the gaps it knocks through, and the walls stay white.
# Without it, the corridors stay black.

import sys, pygame
import argparse
import random

parser = argparse.ArgumentParser(description="maze2.py's maze generator, drawn with walls.")
parser.add_argument("--color", action="store_true",
                    help="fill each straight run with its own random colour")
parser.add_argument("--width", type=int, metavar="CELLS",
                    help="maze width in cells (default: fill a 1024x768 window)")
parser.add_argument("--height", type=int, metavar="CELLS",
                    help="maze height in cells (default: fill a 1024x768 window)")
parser.add_argument("--cell", type=int, default=16, metavar="PIXELS",
                    help="pixels per cell, wall line included (default 16)")
args = parser.parse_args()
for name in ("width", "height"):
    if getattr(args, name) is not None and getattr(args, name) < 1:
        parser.error(f"--{name} must be at least 1")
if args.cell < 3:
    parser.error("--cell must be at least 3")

pygame.init()

cell = args.cell          # pixels per cell, wall line included
linelen = 32              # longest straight run tried, as in maze2.py
runs_per_second = 60      # carving speed: one run per frame, ~15 s a maze (0 = no limit)
true_maxx = 1024
true_maxy = 768
wall_color = (255, 255, 255)
black = (0, 0, 0)

pad = 8                   # border around a fixed-size maze

# By default the maze fills the window (63x47 cells of 16 px); --width and
# --height fix the maze size instead, and the window is sized to fit it.
if args.width:
    maxx = args.width
    true_maxx = maxx * cell + 1 + 2 * pad
else:
    maxx = (true_maxx - 1) // cell    # cells across
if args.height:
    maxy = args.height
    true_maxy = maxy * cell + 1 + 2 * pad
else:
    maxy = (true_maxy - 1) // cell    # cells down
left = (true_maxx - maxx * cell) // 2     # centre the maze in the window
top = (true_maxy - maxy * cell) // 2

offsets = ((-1, 0), (1, 0), (0, -1), (0, 1))


def is_open(visited, x, y):
    return 0 <= x < maxx and 0 <= y < maxy and not visited[y][x]


def knock_down(surface, x, y, ox, oy, color=black):
    """Erase the wall between cell (x, y) and its neighbour at (x+ox, y+oy),
    painting the gap in color and leaving the corner posts. Returns the
    rectangle that changed."""
    if ox:                                # a vertical wall
        wx = left + (x + max(ox, 0)) * cell
        y0 = top + y * cell
        return pygame.draw.line(surface, color, (wx, y0 + 1), (wx, y0 + cell - 1))
    wy = top + (y + max(oy, 0)) * cell    # a horizontal wall
    x0 = left + x * cell
    return pygame.draw.line(surface, color, (x0 + 1, wy), (x0 + cell - 1, wy))


def fill_cell(surface, x, y, color):
    """Paint the inside of cell (x, y), leaving its walls. Returns the rectangle."""
    return surface.fill(color, (left + x*cell + 1, top + y*cell + 1, cell - 1, cell - 1))


def random_color():
    """A run's colour: with --color maze2.py's colours (each channel 50-255,
    so no run is too dark to see), otherwise black."""
    if not args.color:
        return black
    return (random.randint(50, 255), random.randint(50, 255), random.randint(50, 255))


def draw_full_grid(surface):
    surface.fill(black)
    for i in range(maxx + 1):
        x = left + i * cell
        pygame.draw.line(surface, wall_color, (x, top), (x, top + maxy * cell))
    for j in range(maxy + 1):
        y = top + j * cell
        pygame.draw.line(surface, wall_color, (left, y), (left + maxx * cell, y))
    # entrance top-left, exit bottom-right
    knock_down(surface, 0, 0, 0, -1)
    knock_down(surface, maxx - 1, maxy - 1, 0, 1)


surf = pygame.display.set_mode((true_maxx, true_maxy))
clock = pygame.time.Clock()

while True:

    draw_full_grid(surf)
    pygame.display.update()

    visited = [[False] * maxx for _ in range(maxy)]
    location_stack = []
    x, y = random.randint(0, maxx-1), random.randint(0, maxy-1)
    visited[y][x] = True
    pygame.display.update(fill_cell(surf, x, y, random_color()))

    while True:
        for event in pygame.event.get():
            if event.type == pygame.QUIT: sys.exit()

        dir_list = [i for i, (ox, oy) in enumerate(offsets)
                    if is_open(visited, x + ox, y + oy)]
        dirlen = len(dir_list)
        if dirlen > 1:
            location_stack.append((x, y))
        elif dirlen == 0:
            stacklen = len(location_stack)
            if stacklen == 0:
                break
            newpos = random.randint(0, stacklen-1)
            x, y = location_stack[newpos]
            location_stack[newpos] = location_stack[-1]
            location_stack.pop()
            continue

        ox, oy = offsets[random.choice(dir_list)]

        # how many unvisited cells lie straight ahead (at least 1)
        room = 0
        while room < linelen - 1 and is_open(visited, x + ox*(room+1), y + oy*(room+1)):
            room += 1

        newlen = random.randint(1, room)
        color = random_color()
        rects = []
        for _ in range(newlen):
            rects.append(knock_down(surf, x, y, ox, oy, color))
            x, y = x + ox, y + oy
            visited[y][x] = True
            rects.append(fill_cell(surf, x, y, color))

        pygame.display.update(rects)
        if runs_per_second:
            clock.tick(runs_per_second)

    while True:
        event = pygame.event.wait()
        if event.type == pygame.QUIT:
            sys.exit()
        elif event.type == pygame.KEYDOWN:
            break
