#!/usr/bin/env python3

import sys, pygame
import math
import random

pygame.init()

maxx = 1024
maxy = 768
scale = 32
max_already_drawn = 1000
centx = maxx*scale//2
centy = maxy*scale//2
black = (0, 0, 0, 255)

surf = pygame.display.set_mode((maxx, maxy))

while True:

    surf.fill(black)
    pygame.display.update()

    red = random.randint(50, 255)
    green = random.randint(50, 255)
    blue = random.randint(50, 255)
    draw_color = (red, green, blue)

    x = random.randint(0, maxx-1)*scale
    y = random.randint(0, maxy-1)*scale

    xa = 0
    ya = 0
    count = 0

    while count < max_already_drawn:

        for event in pygame.event.get():
            if event.type == pygame.QUIT: sys.exit()

        if x < centx:
            xa += 1
        else:
            xa -= 1
        if y < centy:
            ya += 1
        else:
            ya -= 1

        ix = x // scale
        iy = y // scale

        if surf.get_at((ix, iy)) != black:
            count += 1
        else:
            count = 0

        surf.set_at((ix, iy), draw_color)
        pygame.display.update((ix, iy, 1, 1))

        x += xa
        y += ya

    while True:
        event = pygame.event.wait()
        if event.type == pygame.QUIT:
            sys.exit()
        elif event.type == pygame.KEYDOWN:
            break
