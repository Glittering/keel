"""Test fixture: runaway loop with a 4s safety alarm.

If quota enforcement is missing/broken, the alarm ends this process instead of
letting the test suite hang or leave an orphan behind. With working quotas the
runtime kills it long before the alarm fires.
"""

import signal

signal.alarm(4)

while True:
    pass
