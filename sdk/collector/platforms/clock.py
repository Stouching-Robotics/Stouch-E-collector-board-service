"""The host monotonic timestamp domain used by packets and ping requests.

Python 3.10 on Windows uses 15.625 ms GetTickCount64 for monotonic_ns.
QPC (perf_counter_ns) supplies the required resolution. Linux keeps its
existing CLOCK_MONOTONIC calls, including the V4L2 driver timestamp domain.
"""
import sys
import time


def host_time_ns():
    if sys.platform == 'win32':
        return time.perf_counter_ns()
    return time.monotonic_ns()


def host_time():
    if sys.platform == 'win32':
        return time.perf_counter()
    return time.monotonic()
