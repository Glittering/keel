"""Test fixture: allocate up to 160MB in 4MB chunks, paced so RSS can be sampled.

With a 96MB memory quota, Keel must kill this before it finishes. Without
enforcement it simply finishes after ~160MB and exits 0 (safe for red runs).
"""

import time

chunks = []
for _ in range(40):
    block = bytearray(4 * 1024 * 1024)
    for offset in range(0, len(block), 4096):
        block[offset] = 1
    chunks.append(block)
    time.sleep(0.02)

print("ALLOCATION_FINISHED", len(chunks))
