"""
Tests for the Windows resource usage backend: GPU counter instances, orphaned trees and one live reading.

Skipped as a whole off Windows: the backend queries the Windows process list
and performance counters.  The Linux counterpart is ``test_usage_linux.py``.
"""
from __future__ import annotations

import os
import sys
import unittest

from agent_monitor_for_claude.procinfo import ProcessCounters

_WINDOWS_ONLY = unittest.skipUnless(sys.platform == 'win32', 'Windows resource usage backend')

if sys.platform == 'win32':
    from agent_monitor_for_claude.platforms.usage_win32 import (
        orphan_roots, parse_gpu_instance, parse_gpu_memory_instance, process_origin, usage_counters,
    )


def _proc(ppid: int, name: str = 'bash.exe', started: float | None = 100.0) -> ProcessCounters:
    return ProcessCounters(ppid=ppid, name=name, started_at=started, cpu_seconds=0.0, memory_bytes=0, io_bytes=0)


@_WINDOWS_ONLY
class GpuInstanceTest(unittest.TestCase):
    def test_an_engine_instance_names_its_pid_and_engine(self) -> None:
        name = 'pid_1234_luid_0x00000000_0x0000C7F1_phys_0_eng_3_engtype_3D'
        self.assertEqual(parse_gpu_instance(name), (1234, '0x00000000_0x0000c7f1:0:3'))

    def test_another_shape_is_no_engine(self) -> None:
        self.assertIsNone(parse_gpu_instance('_Total'))
        self.assertIsNone(parse_gpu_instance('pid_x_luid'))

    def test_a_memory_instance_names_its_pid(self) -> None:
        self.assertEqual(parse_gpu_memory_instance('pid_77_luid_0x00000000_0x0000C7F1_phys_0'), 77)
        self.assertIsNone(parse_gpu_memory_instance('luid_0x0'))


@_WINDOWS_ONLY
class OrphanRootsTest(unittest.TestCase):
    def test_a_tree_whose_parent_is_gone_or_recycled_is_an_orphan(self) -> None:
        processes = {
            1: _proc(0, 'wininit.exe', 10.0),
            10: _proc(999),
            11: _proc(10, started=101.0),
            20: _proc(30, started=100.0),
            30: _proc(1, 'app.exe', 500.0),
            40: _proc(999, 'explorer.exe'),
            50: _proc(999, 'svc.exe'),
        }
        # 10's parent is gone and 20's was recycled (it started later); 11 has
        # a live parent; explorer.exe is the desktop; 50 runs in another logon session.
        logon_sessions = {1: 1, 10: 1, 11: 1, 20: 1, 30: 1, 40: 1, 50: 0}

        self.assertEqual(orphan_roots(processes, logon_sessions, 1), (1, 10, 20))
        self.assertEqual(orphan_roots(processes, logon_sessions, None), ())


@_WINDOWS_ONLY
class LiveReadingTest(unittest.TestCase):
    def test_this_process_is_read_with_its_tree(self) -> None:
        reading = usage_counters([(os.getpid(), None), (2 ** 31 - 2, None)])

        own = reading.processes[os.getpid()]
        self.assertTrue(own.name.startswith('python'))
        self.assertGreater(own.cpu_seconds or 0, 0)
        self.assertGreater(own.memory_bytes or 0, 0)
        self.assertEqual(reading.sessions[os.getpid()][0], os.getpid())
        self.assertNotIn(2 ** 31 - 2, reading.sessions)
        self.assertEqual((reading.io_kind, reading.complete), ('io', True))

    def test_a_recorded_start_that_does_not_match_gives_no_tree(self) -> None:
        reading = usage_counters([(os.getpid(), 1)])

        self.assertEqual(reading.sessions, {})

    def test_this_process_tells_where_it_runs(self) -> None:
        started = usage_counters([]).processes[os.getpid()].started_at
        cwd, command = process_origin(os.getpid(), started)

        self.assertEqual(os.path.normcase(cwd or ''), os.path.normcase(os.getcwd()))
        self.assertIn('python', (command or '').lower())
        self.assertEqual(process_origin(os.getpid(), (started or 0) + 3600), (None, None))


if __name__ == '__main__':
    unittest.main()
