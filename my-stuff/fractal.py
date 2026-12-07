#!/usr/bin/env python3

import sys, pygame
import math
import random

pygame.init()

maxx = 512
maxy = 512
centx = maxx//2
centy = maxy//2
radius = min(centx, centy) - 1
max_dist = radius*radius
draw_color = (255,255,255)
black = (0, 0, 0, 255)
max_count = 1000

dirs = range(4)
offsets = ((-1, 0), (1, 0), (0, -1), (0, 1))

surf = pygame.display.set_mode((maxx, maxy))

surf.fill(black)

surf.set_at((centx, centy), draw_color)
pygame.display.update((centx, centy, 1, 1))

while True:
    counter = 0
    while counter < max_count:
        for event in pygame.event.get():
            if event.type == pygame.QUIT: sys.exit()

        counter += 1
        angle = random.uniform(0, 2*math.pi)
        x = int(radius * math.cos(angle)) + centx
        y = int(radius * math.sin(angle)) + centy
        if surf.get_at((x, y)) == black:
            break

    if counter >= max_count:
        break

    contact = False

    while not contact:
        for event in pygame.event.get():
            if event.type == pygame.QUIT: sys.exit()

        update_rect = []

        surf.set_at((x, y), black)
        update_rect.append((x, y, 1, 1))

        for i in dirs:
            ox, oy = offsets[i]
            if surf.get_at((x + ox, y + oy)) != black:
                contact = True
                break

        if contact:
            break

        dir = random.randint(0,3)
        ox, oy = offsets[dir]

        x += ox
        y += oy

        distx, disty = x - centx, y - centy

        dist = distx*distx + disty*disty
        if (dist >= max_dist or
            x < 0 or x >= maxx or
            y < 0 or y >= maxy):
            break

        surf.set_at((x, y), draw_color)
        update_rect.append((x, y, 1, 1))

        pygame.display.update(update_rect)

    if contact:
        surf.set_at((x,y), draw_color)
    else:
        surf.set_at((x,y), black)

    update_rect.append((x, y, 1, 1))

    pygame.display.update(update_rect)

while True:
    event = pygame.event.wait()
    if event.type == pygame.QUIT: sys.exit()
