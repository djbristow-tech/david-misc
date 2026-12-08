#!/usr/bin/env python3
import time,random

def bubble(array):
   for i in range(-1,len(array)-1):
      for j in range(len(array)-1, i+1, -1):
         if array[j-1]>array[j]: array[j-1], array[j] = array[j], array[j-1]

def select(array):
   for i in range(0,len(array)):
      m=i
      for j in range(i+1, len(array)):
         if array[j]<array[m]: m=j
      array[i], array[m] = array[m], array[i]

# Fill randomness
print("Creating Randomness")
rand = list(range(5000))
random.shuffle(rand)
# Sort it
print("Sorting 5000 numbers...")
tim = time.perf_counter()
select(rand)
print("Time to sort: "+str(time.perf_counter()-tim))
