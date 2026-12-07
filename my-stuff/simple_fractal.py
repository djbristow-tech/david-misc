#!/usr/bin/env python3

import sys, pygame
import math
import random

pygame.init()

maxx = 256
maxy = 256
centx = maxx//2
centy = maxy//2
draw_color = (255,255,255)
black = (0, 0, 0, 255)

offsets = ((-1, 0), (0, -1), (0, 1), (1, 0))

surf = pygame.display.set_mode((maxx, maxy))

surf.fill(black)
surf.set_at((centx, centy), draw_color)
pygame.display.update((centx, centy, 1, 1))

while True:
    for event in pygame.event.get():
        if event.type == pygame.QUIT: sys.exit()

    x, y = 1, 1
    edge = random.randint(0,3)
    if edge == 0:
        x = random.randint(2,maxx-2)
    elif edge == 1:
        x = random.randint(2,maxx-2)
        y = maxy-2
    elif edge == 2:
        y = random.randint(2,maxy-2)
    elif edge == 3:
        x = maxx-2
        y = random.randint(2,maxy-2)

    contact = False
    lastmove = -1
    while True:
        for event in pygame.event.get():
            if event.type == pygame.QUIT: sys.exit()

        update_rect = []
        surf.set_at((x, y), black)
        update_rect.append((x, y, 1, 1))
        dir = random.randint(0,3)
        x += offsets[dir][0]
        y += offsets[dir][1]
        if x <= 1 or x >= maxx-2 or y <= 1 or y >= maxy-2:
            break
        surf.set_at((x, y), draw_color)
        update_rect.append((x, y, 1, 1))
        if ((lastmove != 0 and surf.get_at((x-1, y)) != black) or
            (lastmove != 1 and surf.get_at((x, y-1)) != black) or
            (lastmove != 2 and surf.get_at((x+1, y)) != black) or
            (lastmove != 3 and surf.get_at((x, y+1)) != black)):
            contact = True
        lastmove = 3 - dir;
        pygame.display.update(update_rect)
        if contact:
            break

    if not contact:
        surf.set_at((x,y), black)
        update_rect.append((x, y, 1, 1))

    pygame.display.update(update_rect)

while True:
    event = pygame.event.wait()
    if event.type == pygame.QUIT: sys.exit()
