#!/usr/bin/env python3

import sys, pygame
import random

pygame.init()

maxx = 900
maxy = 900

white = (255, 255, 255)
black = (0, 0, 0)

surf = pygame.display.set_mode((maxx, maxy))

for x in range(maxx):
    for y in range(maxy):

        for event in pygame.event.get():
            if event.type == pygame.QUIT: sys.exit()

        if random.randint(0, 1) == 1:
            surf.set_at((x, y), white)
        else:
            surf.set_at((x, y), black)

        pygame.display.update((x, y, 1, 1))

while True:
    event = pygame.event.wait()
    if event.type == pygame.QUIT: sys.exit()
