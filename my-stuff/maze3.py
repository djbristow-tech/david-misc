#!/usr/bin/env python3
# maze3.py: maze2.py's generator, drawn as classic thin walls.
#
# maze2.py lights up the corridors and leaves the walls as black gaps, and it
# finds where it can go by reading pixels back from the screen. Here the maze
# lives in a grid of cells instead: the screen starts as a full grid of walls,
# and each straight run the generator carves knocks out the walls along it.
# The algorithm is maze2.py's: random start, branch points on a stack, straight
# runs of random length, and at a dead end jump to a random branch point.

import sys, pygame
import random

pygame.init()

cell = 16                 # pixels per cell, wall line included
linelen = 32              # longest straight run tried, as in maze2.py
true_maxx = 1024
true_maxy = 768
wall_color = (255, 255, 255)
black = (0, 0, 0)

maxx = (true_maxx - 1) // cell        # cells across (63)
maxy = (true_maxy - 1) // cell        # cells down (47)
left = (true_maxx - maxx * cell) // 2     # centre the maze in the window
top = (true_maxy - maxy * cell) // 2

offsets = ((-1, 0), (1, 0), (0, -1), (0, 1))


def is_open(visited, x, y):
    return 0 <= x < maxx and 0 <= y < maxy and not visited[y][x]


def knock_down(surface, x, y, ox, oy):
    """Erase the wall between cell (x, y) and its neighbour at (x+ox, y+oy),
    leaving the corner posts. Returns the rectangle that changed."""
    if ox:                                # a vertical wall
        wx = left + (x + max(ox, 0)) * cell
        y0 = top + y * cell
        return pygame.draw.line(surface, black, (wx, y0 + 1), (wx, y0 + cell - 1))
    wy = top + (y + max(oy, 0)) * cell    # a horizontal wall
    x0 = left + x * cell
    return pygame.draw.line(surface, black, (x0 + 1, wy), (x0 + cell - 1, wy))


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

while True:

    draw_full_grid(surf)
    pygame.display.update()

    visited = [[False] * maxx for _ in range(maxy)]
    location_stack = []
    x, y = random.randint(0, maxx-1), random.randint(0, maxy-1)
    visited[y][x] = True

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
        rects = []
        for _ in range(newlen):
            rects.append(knock_down(surf, x, y, ox, oy))
            x, y = x + ox, y + oy
            visited[y][x] = True

        pygame.display.update(rects)

    while True:
        event = pygame.event.wait()
        if event.type == pygame.QUIT:
            sys.exit()
        elif event.type == pygame.KEYDOWN:
            break
