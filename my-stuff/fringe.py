#!/usr/bin/env python3

import sys, pygame
import math
import random

pygame.init()

maxx = 1024
maxy = 768
black = (0, 0, 0, 255)
step = 5

surf = pygame.display.set_mode((maxx, maxy))

while True:
    surf.fill(black)
    pygame.display.update()

    red = random.randint(50, 255)
    green = random.randint(50, 255)
    blue = random.randint(50, 255)
    draw_color = (red, green, blue)

    x = random.randint(0, maxx-1)
    y = random.randint(0, maxy-1)

    for i in range(0, maxx, step):
        for event in pygame.event.get():
            if event.type == pygame.QUIT: sys.exit()

        rect = pygame.draw.line(surf, draw_color,
                                (i, 0), (x, y))
        pygame.display.update(rect)

    for i in range(0, maxy, step):
        for event in pygame.event.get():
            if event.type == pygame.QUIT: sys.exit()

        rect = pygame.draw.line(surf, draw_color,
                                (maxx-1, i), (x, y))
        pygame.display.update(rect)

    for i in range(maxx, 0, -step):
        for event in pygame.event.get():
            if event.type == pygame.QUIT: sys.exit()

        rect = pygame.draw.line(surf, draw_color,
                                (i, maxy-1), (x, y))
        pygame.display.update(rect)

    for i in range(maxy, 0, -step):
        for event in pygame.event.get():
            if event.type == pygame.QUIT: sys.exit()

        rect = pygame.draw.line(surf, draw_color,
                                (0, i), (x, y))
        pygame.display.update(rect)

    while True:
        event = pygame.event.wait()
        if event.type == pygame.QUIT:
            sys.exit()
        elif event.type == pygame.KEYDOWN:
            break
