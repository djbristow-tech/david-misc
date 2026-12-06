#!/usr/bin/env python

# save as test_pygame.py
import pygame
pygame.init()
print("Using video driver:", pygame.display.get_driver())
pygame.display.set_mode((400, 300))
pygame.display.set_caption("Pygame Test")
running = True
while running:
    for e in pygame.event.get():
        if e.type == pygame.QUIT:
            running = False
pygame.quit()
