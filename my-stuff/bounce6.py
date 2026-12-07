#!/usr/bin/env python3

import sys, pygame
import math
import random
import time

pygame.init()

# change this to change the size of the window
maxx = 1024
maxy = 768

# change this to alter the paddle drawing
paddle_width = 10
paddle_length = 75

# how wide the walls are
wall_width = 10

# how big the ball is (square)
ball_width = 10

# the erase and draw colors
black = (0, 0, 0, 255)
draw_color = (255, 255, 255)

# the maximum speed of the ball, and other speeds which depend on it
fastest = 0.00125
speed_list = (fastest*8, fastest*4, fastest*2, fastest)

# how long before the speed changes
max_count = 1000

# initialize the pygame screen, returns a Surface
surf = pygame.display.set_mode((maxx, maxy))

# initial position of the ball
x = ball_width
y = random.randint(ball_width+wall_width, maxy-(1+ball_width+wall_width))

# initial speed of the ball
xveloc = 5
while True:
    yveloc = random.randint(-5, 5)
    if yveloc != 0:
        break

# draw the walls first
pygame.draw.rect(surf, draw_color, (0, 0, maxx, wall_width))
pygame.draw.rect(surf, draw_color, (maxx-wall_width, 0, wall_width, maxy))
pygame.draw.rect(surf, draw_color, (0, maxy-wall_width, maxx, wall_width))

# draw the paddle first time, so the paddle shows before you move it
px, py = pygame.mouse.get_pos()

py -= paddle_length//2
if py < wall_width:
    py = wall_width
elif py > maxy - (paddle_length+wall_width):
    py = maxy - (paddle_length+wall_width)

pygame.draw.rect(surf, draw_color, (0, py,  paddle_width, paddle_length))

# make all changes on the screen visible
pygame.display.update()

# keep track of where the paddle and ball were so they can be erased
opx, opy = px, py
obx, oby = wall_width, wall_width

# count up to max_count then change the speed
count = 0

# go through the speeds.  Notice logic at end that checks fastest
for speed in speed_list:

    # go until something happens (speed, missed ball)
    while True:

        # handle events, so the game can be quitted, redrawn, etc.
        for event in pygame.event.get():
            if event.type == pygame.QUIT: sys.exit()

        # this list holds what was drawn
        update_list = []

        # get the paddle position
        px, py = pygame.mouse.get_pos()

        # fix it to keep it between the walls
        py -= paddle_length//2
        if py < wall_width:
            py = wall_width
        elif py > maxy - (paddle_length+wall_width):
            py = maxy - (paddle_length+wall_width)

        # Did the paddle move?
        if py != opy:
            # erase where it was
            p1 = pygame.draw.rect(surf, black,
                                  (0, opy, paddle_width, paddle_length))
            # draw the new position
            p2 = pygame.draw.rect(surf, draw_color,
                                  (0, py,  paddle_width, paddle_length))

            # track what was drawn so it can be updated
            update_list.append(p1)
            update_list.append(p2)

        # erase the ball
        b1 = pygame.draw.rect(surf, black, (obx, oby, ball_width, ball_width))

        # where is the ball?
        # is it on the left edge of the screen?
        if x < ball_width:
            # if so, is the paddle there?
            if ((y > (py-ball_width)) and
                (y < (py + paddle_length+ball_width))):
                # bounce
                x = ball_width
                xveloc = -xveloc
            else:
                # no, you lose.
                print("you lose.")
                sys.exit()
        # Is it on the right edge of the screen?
        elif x > maxx - (ball_width+wall_width):
            # bounce
            x = maxx - (ball_width+wall_width)
            xveloc = -xveloc

        # is it on the top of the screen?
        if y < ball_width:
            # bounce
            y = ball_width
            yveloc = -yveloc
        # is it on the bottom of the screen?
        elif y > maxy - (ball_width+wall_width):
            # bounce
            y = maxy - (ball_width+wall_width)
            yveloc = -yveloc

        # draw the new position of the ball
        b2 = pygame.draw.rect(surf, draw_color,
                              (x, y, ball_width, ball_width))

        # add these changes to the list
        update_list.append(b1)
        update_list.append(b2)

        # process all drawings so they will be seen
        pygame.display.update(update_list)

        # here is how the speed is done
        time.sleep(speed)

        # record old positions
        opx = px
        opy = py
        obx = x
        oby = y

        # move the ball
        x += xveloc
        y += yveloc

        # check to see if the speed should increase
        count += 1
        if speed != fastest and count > max_count:
            count = 0
            break
