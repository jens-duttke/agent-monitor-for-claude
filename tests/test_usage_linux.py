"""
Tests for the Linux resource usage backend: GPU engine rates between two readings.

Skipped as a whole on Windows, like every Linux backend test.  The Windows
counterpart is ``test_usage_win32.py``.
"""
from __future__ import annotations

import os
import sys
import unittest

_LINUX_ONLY = unittest.skipIf(sys.platform == 'win32', 'Linux resource usage backend')

if sys.platform != 'win32':
    from agent_monitor_for_claude.platforms.usage_linux import gpu_rates, process_origin, usage_counters


@_LINUX_ONLY
class GpuRatesTest(unittest.TestCase):
    def test_busy_time_gained_over_the_time_passed(self) -> None:
        previous = {7: (100.0, 10.0, {'0:1:gfx': 1_000_000_000, '0:1:compute': 5})}
        busy = {7: (100.0, {'0:1:gfx': 1_500_000_000, '0:1:compute': 5, '0:1:dec': 9})}

        rates = gpu_rates(previous, busy, 12.0)

        # Half a second busy in two seconds.
        self.assertEqual(rates, {7: {'0:1:gfx': 25.0}})

    def test_a_first_reading_a_recycled_pid_and_a_reset_counter_have_no_rate(self) -> None:
        previous = {7: (100.0, 10.0, {'e': 9_000}), 8: (50.0, 10.0, {'e': 0})}
        busy = {7: (100.0, {'e': 10}), 8: (60.0, {'e': 10 ** 9}), 9: (1.0, {'e': 10 ** 9})}

        self.assertEqual(gpu_rates(previous, busy, 11.0), {7: {}})


@_LINUX_ONLY
class LiveReadingTest(unittest.TestCase):
    def test_this_process_is_read_with_its_tree(self) -> None:
        reading = usage_counters([(os.getpid(), None)])

        self.assertEqual(reading.sessions[os.getpid()][0], os.getpid())
        self.assertGreater(reading.processes[os.getpid()].memory_bytes or 0, 0)
        self.assertEqual((reading.io_kind, reading.orphan_roots), ('disk', ()))

    def test_no_orphan_is_ever_described(self) -> None:
        self.assertEqual(process_origin(os.getpid(), None), (None, None))


if __name__ == '__main__':
    unittest.main()
