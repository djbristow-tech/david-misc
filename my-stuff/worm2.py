#!/usr/bin/env python3

import sys, pygame
import math
import random
import collections
import time

pygame.init()

maxx = 1024
maxy = 768
max_len = 10000
black = (0, 0, 0, 255)

surf = pygame.display.set_mode((maxx, maxy))

points = collections.deque()

newx = random.randint(0, maxx-1)
newy = random.randint(0, maxy-1)
t = 1.0

def draw_point(surf, x, y, on, off):
    this_color = surf.get_at((x, y))
    if this_color != off:
        surf.set_at((x, y), off)
    else:
        surf.set_at((x, y), on)

while True:

    for event in pygame.event.get():
        if event.type == pygame.QUIT: sys.exit()

    updates = []

    if t >= 1.0:

        red = random.randint(50, 255)
        green = random.randint(50, 255)
        blue = random.randint(50, 255)
        draw_color = (red, green, blue)

        oldx = newx
        oldy = newy
        newx = random.randint(0, maxx-1)
        newy = random.randint(0, maxy-1)
        xdist = abs(oldx - newx)
        ydist = abs(oldy - newy)
        if xdist > ydist:
            dist = xdist
        else:
            dist = ydist
        t = 0.0

    else:

        x = int((1-t)*oldx + t*newx)
        y = int((1-t)*oldy + t*newy)
        t += 1.0/dist
        draw_point(surf, x, y, draw_color, black)
        points.append((x, y))
        updates.append((x, y, 1, 1))

    if len(points) > max_len:
        prevx, prevy = points.popleft()
        draw_point(surf, prevx, prevy, draw_color, black)
        updates.append((prevx, prevy, 1, 1))

    pygame.display.update(updates)
