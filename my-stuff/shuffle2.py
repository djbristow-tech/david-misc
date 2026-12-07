#!/usr/bin/env python3

import random

cards_in_deck = 52
cards = list(range(cards_in_deck))

n = cards_in_deck - 1

while n > 0:

    pick = random.randint(0,n)

    cards[pick], cards[n] = cards[n], cards[pick]

    n = n - 1

print(cards)
