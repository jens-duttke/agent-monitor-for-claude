"""Tests for the resource usage meter: session trees, rates between two readings, orphaned trees and the machine's totals."""
from __future__ import annotations

import unittest
from unittest import mock

from agent_monitor_for_claude import resource_usage
from agent_monitor_for_claude.procinfo import ProcessCounters, UsageCounters, busiest_engine, session_tree
from agent_monitor_for_claude.resource_usage import SystemCounters, UsageMeter, usage_report


def _proc(ppid: int, name: str = 'p', started: float | None = 100.0, cpu: float | None = 0.0, memory: int | None = 0,
          io: int | None = 0) -> ProcessCounters:
    return ProcessCounters(ppid=ppid, name=name, started_at=started, cpu_seconds=cpu, memory_bytes=memory, io_bytes=io)


def _system(at: float, busy: float | None = 0.0, total: float | None = 0.0, disk: int | None = 0,
            network: tuple[tuple[str, int, int], ...] = ()) -> SystemCounters:
    return SystemCounters(at=at, cores=4, cpu_busy_seconds=busy, cpu_total_seconds=total, memory_used=6, memory_total=16, disk_bytes=disk,
                          network=network)


def _no_origin(_pid: int, _started: float | None) -> tuple[str | None, str | None]:
    return None, None


class SessionTreeTest(unittest.TestCase):
    def test_the_whole_tree_counts_the_session_first(self) -> None:
        processes = {10: _proc(1), 11: _proc(10, started=101), 12: _proc(11, started=102), 20: _proc(1)}

        tree = session_tree(10, processes, strict_links=True)

        self.assertEqual(tree[0], 10)
        self.assertEqual(sorted(tree), [10, 11, 12])

    def test_a_child_older_than_its_parent_is_a_recycled_pid(self) -> None:
        processes = {10: _proc(1, started=500), 11: _proc(10, started=100)}

        self.assertEqual(session_tree(10, processes, strict_links=True), (10,))
        self.assertEqual(session_tree(10, processes, strict_links=False), (10,))

    def test_an_unknown_start_keeps_the_link_only_where_orphans_are_reparented(self) -> None:
        processes = {10: _proc(1), 11: _proc(10, started=None)}

        self.assertEqual(session_tree(10, processes, strict_links=True), (10,))
        self.assertEqual(session_tree(10, processes, strict_links=False), (10, 11))

    def test_a_gone_session_has_no_tree_and_a_self_parented_pid_does_not_loop(self) -> None:
        processes = {10: _proc(10)}

        self.assertEqual(session_tree(99, processes, strict_links=True), ())
        self.assertEqual(session_tree(10, processes, strict_links=True), (10,))


class BusiestEngineTest(unittest.TestCase):
    def test_processes_on_one_engine_add_up_and_the_busiest_engine_counts(self) -> None:
        engines = {1: {'3d': 30.0, 'copy': 5.0}, 2: {'3d': 25.0}, 3: {'video': 40.0}}

        self.assertEqual(busiest_engine(engines), 55.0)
        self.assertEqual(busiest_engine(engines, (2, 3)), 40.0)
        self.assertEqual(busiest_engine(engines, (99,)), 0.0)


class UsageReportTest(unittest.TestCase):
    def _report(self, before: dict[int, ProcessCounters], after: dict[int, ProcessCounters], sessions: dict[int, tuple[int, ...]],
                **extra: object) -> dict:
        previous = {'local': UsageCounters(at=10.0, processes=before, sessions=sessions)}
        current = {'local': UsageCounters(at=12.0, processes=after, sessions=sessions, **extra)}  # type: ignore[arg-type]  # test keywords
        report, _rates = usage_report(previous, current, _system(10.0), _system(12.0), _no_origin)
        return report

    def test_a_session_sums_its_tree_over_the_time_passed(self) -> None:
        before = {10: _proc(1, cpu=1.0, io=0), 11: _proc(10, cpu=0.0, io=1000), 20: _proc(1, cpu=0.0)}
        after = {10: _proc(1, cpu=2.0, memory=100, io=0), 11: _proc(10, cpu=1.0, memory=50, io=5000), 20: _proc(1, cpu=4.0, memory=7)}

        report = self._report(before, after, {10: (10, 11)})

        session = report['sessions'][0]
        self.assertEqual((session['origin'], session['pid'], session['processes']), ('local', 10, 2))
        # Two processor seconds in two seconds: one core's worth.
        self.assertAlmostEqual(session['cpu'], 100.0)
        self.assertEqual(session['memory'], 150)
        self.assertAlmostEqual(session['io'], 2000.0)
        self.assertIsNone(session['gpu'])
        self.assertAlmostEqual(report['others']['cpu'], 200.0)
        self.assertEqual(report['others']['memory'], 7)

    def test_a_first_reading_and_a_recycled_pid_have_no_rate(self) -> None:
        before = {10: _proc(1, started=50, cpu=0.0)}
        after = {10: _proc(1, started=90, cpu=8.0, memory=4)}
        sessions = {10: (10,)}
        current = {'local': UsageCounters(at=12.0, processes=after, sessions=sessions)}

        first, _rates = usage_report({}, current, None, _system(12.0), _no_origin)
        recycled = self._report(before, after, sessions)

        self.assertIsNone(first['sessions'][0]['cpu'])
        self.assertIsNone(first['system']['cpu'])
        self.assertIsNone(recycled['sessions'][0]['cpu'])
        self.assertEqual(recycled['sessions'][0]['memory'], 4)

    def test_gpu_figures_follow_the_engines_of_the_tree(self) -> None:
        processes = {10: _proc(1), 11: _proc(10, started=101), 20: _proc(1)}
        gpu = {11: {'e0': 30.0}, 20: {'e0': 50.0}}

        report = self._report(processes, processes, {10: (10, 11)}, gpu=gpu, gpu_memory={11: 2048, 20: 1}, system_gpu=80.0)

        self.assertTrue(report['gpu'])
        self.assertEqual(report['sessions'][0]['gpu'], 30.0)
        self.assertEqual(report['sessions'][0]['gpu_memory'], 2048)
        self.assertEqual(report['others']['gpu'], 50.0)
        self.assertEqual(report['system']['gpu'], 80.0)

    def test_an_orphaned_tree_is_listed_once_with_its_origin(self) -> None:
        before = {10: _proc(1), 30: _proc(999, cpu=0.0), 31: _proc(30, started=101, cpu=0.0), 40: _proc(1, cpu=0.0)}
        after = {10: _proc(1), 30: _proc(999, cpu=1.0, memory=10), 31: _proc(30, started=101, cpu=5.0, memory=20), 40: _proc(1, cpu=1.0)}
        previous = {'local': UsageCounters(at=10.0, processes=before, sessions={10: (10,)}, orphan_roots=(30,))}
        current = {'local': UsageCounters(at=12.0, processes=after, sessions={10: (10,)}, orphan_roots=(30,))}
        origin = mock.Mock(return_value=('D:/work', 'bash gate.sh'))

        report, _rates = usage_report(previous, current, _system(10.0), _system(12.0), origin)

        orphans = report['others']['orphans']
        self.assertEqual(len(orphans), 1)
        self.assertEqual((orphans[0]['pid'], orphans[0]['cwd'], orphans[0]['command'], orphans[0]['processes']), (30, 'D:/work', 'bash gate.sh', 2))
        self.assertAlmostEqual(orphans[0]['cpu'], 300.0)
        self.assertEqual(orphans[0]['memory'], 30)
        # The orphan's processes are not listed again among the others.
        self.assertEqual([row['pid'] for row in report['others']['top']], [40])
        origin.assert_called_once_with(30, 100.0)

    def test_an_orphan_root_inside_a_session_tree_is_skipped(self) -> None:
        processes = {10: _proc(1), 11: _proc(10, started=101)}
        report = self._report(processes, processes, {10: (10, 11)}, orphan_roots=(11,))

        self.assertEqual(report['others']['orphans'], [])

    def test_a_partial_reading_names_no_others(self) -> None:
        processes = {10: _proc(1)}
        current = {'wsl:Ubuntu': UsageCounters(at=1.0, processes=processes, sessions={10: (10,)}, io_kind='disk', complete=False)}

        report, _rates = usage_report({}, current, None, _system(1.0), _no_origin)

        self.assertIsNone(report['others'])
        self.assertEqual(report['sessions'][0]['origin'], 'wsl:Ubuntu')
        self.assertFalse(report['gpu'])

    def test_the_machine_totals_come_from_its_own_counters(self) -> None:
        before = _system(10.0, busy=100.0, total=400.0, disk=0, network=(('WLAN', 0, 0), ('Gone', 0, 0)))
        after = _system(12.0, busy=104.0, total=408.0, disk=4000, network=(('WLAN', 2000, 1000), ('New', 9, 9)))
        current = {'local': UsageCounters(at=12.0, processes={}, sessions={})}

        report, _rates = usage_report({}, current, before, after, _no_origin)

        system = report['system']
        # Half the processor time was busy on four cores: two cores' worth.
        self.assertAlmostEqual(system['cpu'], 200.0)
        self.assertEqual((system['memory_used'], system['memory_total']), (6, 16))
        self.assertAlmostEqual(system['disk'], 2000.0)
        self.assertEqual(system['network'], [{'name': 'WLAN', 'rx': 1000.0, 'tx': 500.0}, {'name': 'New', 'rx': None, 'tx': None}])
        self.assertEqual(report['cores'], 4)

    def test_unknown_machine_counters_read_as_unknown(self) -> None:
        current = {'local': UsageCounters(at=12.0, processes={}, sessions={})}

        report, _rates = usage_report({}, current, _system(10.0, busy=None, disk=None), _system(12.0, busy=None, disk=None), _no_origin)

        self.assertIsNone(report['system']['cpu'])
        self.assertIsNone(report['system']['disk'])


class UsageMeterTest(unittest.TestCase):
    def test_each_sample_is_measured_against_the_previous_one(self) -> None:
        readings = [
            ({'local': UsageCounters(at=0.0, processes={10: _proc(1, cpu=0.0)}, sessions={10: (10,)})}, _system(0.0)),
            ({'local': UsageCounters(at=1.0, processes={10: _proc(1, cpu=0.5)}, sessions={10: (10,)})}, _system(1.0)),
        ]
        meter = UsageMeter()
        with mock.patch.object(resource_usage, 'read_usage', side_effect=readings):
            first = meter.sample()
            second = meter.sample()

        self.assertIsNone(first['sessions'][0]['cpu'])
        self.assertAlmostEqual(second['sessions'][0]['cpu'], 50.0)
        self.assertAlmostEqual(meter.process_rates('local', 10)['cpu'], 50.0)
        self.assertEqual(meter.process_rates('local', 99), {})
        self.assertEqual(meter.process_rates('wsl:x', 10), {})

    def test_an_orphan_root_is_described_once_per_process(self) -> None:
        reading = UsageCounters(at=0.0, processes={30: _proc(999)}, sessions={}, orphan_roots=(30,))
        meter = UsageMeter()
        with mock.patch.object(resource_usage, 'read_usage', return_value=({'local': reading}, _system(0.0))), \
                mock.patch.object(resource_usage, 'process_origin', return_value=('D:/w', 'bash x')) as origin:
            meter.sample()
            report = meter.sample()

        self.assertEqual(report['others']['orphans'][0]['command'], 'bash x')
        origin.assert_called_once_with(30, 100.0)

    def test_a_root_whose_read_fails_is_left_out(self) -> None:
        local = mock.Mock(origin='local', proc_dir=None)
        with mock.patch.object(resource_usage, 'session_roots', return_value=[local]), \
                mock.patch.object(resource_usage, 'list_sessions', return_value=[{'pid': 10, 'proc_start_ticks': 5}, {'pid': 10}, {'pid': True}]), \
                mock.patch.object(resource_usage, 'usage_counters', side_effect=OSError('denied')) as counters:
            readings, _system_counters = resource_usage.read_usage()

        self.assertEqual(readings, {})
        counters.assert_called_once_with([(10, 5)])


if __name__ == '__main__':
    unittest.main()
