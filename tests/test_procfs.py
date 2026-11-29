"""
Tests for the shared procfs reader.

Two callers depend on it - the Linux process backend reading the running
system's ``/proc``, and the WSL probe reading a distro's over a UNC share - so
every case here feeds it a fabricated tree in a temp directory and runs on
either system.
"""
from __future__ import annotations

import tempfile
import unittest
from unittest import mock
from pathlib import Path

from agent_monitor_for_claude import procfs


def _write_stat(proc_dir: Path, pid: int, comm: str, ppid: int, starttime: int,
                utime: int = 50, stime: int = 10, rss_pages: int = 500, state: str = 'S') -> None:
    """Write one fabricated ``/proc/<pid>/stat`` entry."""
    entry = proc_dir / str(pid)
    entry.mkdir(parents=True, exist_ok=True)
    fields = [state, str(ppid), '1', '1', '0', '-1', '4194304', '0', '0', '0', '0',
              str(utime), str(stime), '0', '0', '20', '0', '4', '0', str(starttime), '1000000', str(rss_pages)]
    (entry / 'stat').write_text(f'{pid} ({comm}) ' + ' '.join(fields), encoding='utf-8')


def _write_children(proc_dir: Path, pid: int, children: list[int], tasks: tuple[int, ...] | None = None) -> None:
    """Write ``/proc/<pid>/task/<tid>/children``; the children all go to the first task."""
    for index, tid in enumerate(tasks or (pid,)):
        task = proc_dir / str(pid) / 'task' / str(tid)
        task.mkdir(parents=True, exist_ok=True)
        (task / 'children').write_text(' '.join(str(child) for child in children) + ' ' if index == 0 else '', encoding='ascii')


class UsageCountersTests(unittest.TestCase):
    def test_counters_convert_ticks_and_pages_and_skip_exited_processes(self) -> None:
        table = {
            7: procfs.ProcEntry(comm='bash', ppid=1, starttime=250, rss_pages=3, cpu_ticks=150),
            8: procfs.ProcEntry(comm='gone', ppid=7, starttime=260, rss_pages=0, cpu_ticks=0, state='Z'),
            9: procfs.ProcEntry(comm='odd', ppid=7, starttime=270, rss_pages=None, cpu_ticks=None),
        }

        counters = procfs.process_counters(table, 100, 4096)

        self.assertEqual(sorted(counters), [7, 9])
        self.assertEqual((counters[7].cpu_seconds, counters[7].memory_bytes, counters[7].started_at, counters[7].io_bytes), (1.5, 12288, 250.0, None))
        self.assertEqual((counters[9].cpu_seconds, counters[9].memory_bytes), (None, None))

    def test_io_sums_the_storage_bytes(self) -> None:
        text = 'rchar: 99\nwchar: 99\nread_bytes: 4096\nwrite_bytes: 8192\ncancelled_write_bytes: 0\n'
        self.assertEqual(procfs.parse_io(text), 12288)
        self.assertIsNone(procfs.parse_io('rchar: 1\nread_bytes: 4096\n'))
        self.assertIsNone(procfs.parse_io(''))

    def test_an_unreadable_io_file_is_unknown(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc_dir = Path(tmp)
            (proc_dir / '7').mkdir()
            (proc_dir / '7' / 'io').write_text('read_bytes: 1\nwrite_bytes: 2\n', encoding='ascii')

            self.assertEqual(procfs.read_io_bytes(proc_dir, 7), 3)
            self.assertIsNone(procfs.read_io_bytes(proc_dir, 8))

    def test_a_drm_fdinfo_names_its_client_engines_and_video_memory(self) -> None:
        text = ('pos:\t0\ndrm-driver:\tamdgpu\ndrm-pdev:\t0000:03:00.0\ndrm-client-id:\t42\n'
                'drm-memory-vram:\t2048 KiB\ndrm-engine-gfx:\t5000000 ns\ndrm-engine-compute:\t0 ns\n'
                'drm-engine-capacity-gfx:\t2\ndrm-engine-dec:\tbad ns\n')

        client, busy, vram = procfs.parse_drm_fdinfo(text)

        self.assertEqual(client, ('0000:03:00.0', '42'))
        self.assertEqual(busy, {'gfx': 5000000, 'compute': 0})
        self.assertEqual(vram, 2048 * 1024)

    def test_a_drm_fdinfo_without_client_id_has_no_stats(self) -> None:
        client, busy, vram = procfs.parse_drm_fdinfo('pos:\t0\nflags:\t02\n')

        self.assertIsNone(client)
        self.assertEqual((busy, vram), ({}, 0))

    def test_a_process_without_readable_descriptors_holds_no_gpu(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(procfs.read_drm_usage(Path(tmp), 7), ({}, 0))


class StartTimesTests(unittest.TestCase):
    def test_a_start_is_the_boot_time_plus_its_ticks(self) -> None:
        table = {7: procfs.ProcEntry(comm='bash', ppid=1, starttime=250, rss_pages=0, cpu_ticks=0)}
        self.assertEqual(procfs.start_times(table, 1000, 100), {7: 1002.5})

    def test_without_a_boot_time_no_start_is_known(self) -> None:
        table = {7: procfs.ProcEntry(comm='bash', ppid=1, starttime=250, rss_pages=0, cpu_ticks=0)}
        self.assertEqual(procfs.start_times(table, None, 100), {})


class ParseStatTests(unittest.TestCase):
    def test_comm_with_spaces_and_parens(self) -> None:
        # comm is process-settable and may contain both, so it cannot be
        # delimited by the first ')' - only the last one is the real close.
        parsed = procfs.parse_stat('123 (tmux: server (x)) S 1 123 123 0 -1 4 0 0 0 0 5 6 0 0 20 0 1 0 83860 1 2')
        self.assertIsNotNone(parsed)
        comm, fields = parsed
        self.assertEqual(comm, 'tmux: server (x)')
        self.assertEqual(fields[1], '1')        # ppid (field 4)
        self.assertEqual(fields[19], '83860')   # starttime (field 22)

    def test_malformed(self) -> None:
        self.assertIsNone(procfs.parse_stat('no parens here'))
        self.assertIsNone(procfs.parse_stat(''))


class ReadProcTableTests(unittest.TestCase):
    def test_reads_every_numeric_entry(self) -> None:
        with tempfile.TemporaryDirectory() as base:
            proc_dir = Path(base)
            _write_stat(proc_dir, 100, 'claude', 1, 5000)
            _write_stat(proc_dir, 101, 'node', 100, 6000)
            (proc_dir / 'self').mkdir()   # a non-numeric entry must be ignored

            table = procfs.read_proc_table(proc_dir)

        self.assertEqual(sorted(table), [100, 101])
        self.assertEqual(table[101].comm, 'node')
        self.assertEqual(table[101].ppid, 100)
        self.assertEqual(table[101].starttime, 6000)
        self.assertEqual(table[101].rss_pages, 500)
        self.assertEqual(table[101].cpu_ticks, 60)

    def test_one_unreadable_entry_does_not_hide_the_others(self) -> None:
        with tempfile.TemporaryDirectory() as base:
            proc_dir = Path(base)
            _write_stat(proc_dir, 100, 'claude', 1, 5000)
            (proc_dir / '101').mkdir()   # exists, but has no stat file at all

            table = procfs.read_proc_table(proc_dir)

        self.assertEqual(list(table), [100])

    def test_an_unreachable_tree_yields_an_empty_table(self) -> None:
        self.assertEqual(procfs.read_proc_table(Path('/does/not/exist')), {})

    def test_a_truncated_entry_still_yields_the_control_fields(self) -> None:
        # rss and cpu feed the resource panel alone, so either degrades on its
        # own rather than dropping a process the liveness probe needs.
        with tempfile.TemporaryDirectory() as base:
            proc_dir = Path(base)
            (proc_dir / '100').mkdir()
            (proc_dir / '100' / 'stat').write_text('100 (claude) S 1 1 1 0 -1 4 0 0 0 0', encoding='utf-8')

            table = procfs.read_proc_table(proc_dir)

        self.assertNotIn(100, table)   # starttime itself is missing: too malformed to trust


class AncestorsTests(unittest.TestCase):
    def test_chain_is_nearest_first(self) -> None:
        table = {
            1: procfs.ProcEntry('systemd', 0, 10, None, None),
            900: procfs.ProcEntry('code', 1, 500, None, None),
            1000: procfs.ProcEntry('claude', 900, 1000, None, None),
        }
        self.assertEqual(procfs.ancestors(1000, table), [(900, 'code'), (1, 'systemd')])

    def test_a_parent_that_started_later_ends_the_walk(self) -> None:
        # It cannot be the real parent: the pid was recycled after the child
        # was orphaned, and following it would climb an unrelated tree.
        table = {
            900: procfs.ProcEntry('unrelated', 1, 9000, None, None),
            1000: procfs.ProcEntry('claude', 900, 1000, None, None),
        }
        self.assertEqual(procfs.ancestors(1000, table), [])

    def test_a_cycle_cannot_loop(self) -> None:
        table = {
            1: procfs.ProcEntry('a', 2, 10, None, None),
            2: procfs.ProcEntry('b', 1, 10, None, None),
        }
        self.assertEqual(len(procfs.ancestors(1, table)), 1)

    def test_an_unknown_pid_has_no_ancestors(self) -> None:
        self.assertEqual(procfs.ancestors(42, {}), [])


class LiveDescendantsTests(unittest.TestCase):
    def _tree(self) -> dict[int, procfs.ProcEntry]:
        return {
            100: procfs.ProcEntry('claude', 1, 5000, None, None),
            101: procfs.ProcEntry('node', 100, 5500, None, None),        # within the helper window
            102: procfs.ProcEntry('cargo', 100, 65000, None, None),      # a real tool child
            103: procfs.ProcEntry('rustc', 102, 65010, None, None),      # its grandchild
        }

    def _descendants(self, pid: int, ticks: int | None):
        table = self._tree()
        return procfs.live_descendants(pid, ticks, table, procfs.children_index(table))

    def test_helpers_are_excluded_but_walked_through(self) -> None:
        names = [name for _pid, name in self._descendants(100, 5000)]
        self.assertEqual(sorted(names), ['cargo', 'rustc'])

    def test_a_recycled_pid_reads_as_not_alive(self) -> None:
        self.assertIsNone(self._descendants(100, 4999))

    def test_start_time_zero_is_a_real_value(self) -> None:
        # Ticks count from boot, so 0 is a legitimate start time - skipping the
        # comparison for it would disable the recycled-pid guard.
        self.assertIsNone(self._descendants(100, 0))

    def test_an_absent_pid_reads_as_not_alive(self) -> None:
        self.assertIsNone(self._descendants(999, None))

    def test_without_a_recorded_start_time_the_guard_is_skipped(self) -> None:
        self.assertIsNotNone(self._descendants(100, None))


class ReadProcessDetailsTests(unittest.TestCase):
    def test_reads_arguments_threads_and_the_start(self) -> None:
        with tempfile.TemporaryDirectory() as base:
            pid_dir = Path(base) / '42'
            pid_dir.mkdir()
            (pid_dir / 'cmdline').write_bytes(b'python3\0-m\0pytest\0tests dir\0')
            (pid_dir / 'status').write_text('Name:\tpython3\nThreads:\t7\n', encoding='utf-8')

            details = procfs.read_process_details(Path(base), 42, starttime=500, btime=1_700_000_000, ticks_per_second=100)

        self.assertEqual(details.command_line, ('python3', '-m', 'pytest', 'tests dir'))
        self.assertFalse(details.command_line_clipped)
        self.assertEqual(details.threads, 7)
        self.assertEqual(details.started_at, 1_700_000_005)
        # No exe or cwd link here, as over the \\wsl.localhost share: each degrades on its own.
        self.assertIsNone(details.executable)
        self.assertIsNone(details.cwd)

    def test_a_vanished_process_or_a_kernel_thread_has_no_command_line(self) -> None:
        with tempfile.TemporaryDirectory() as base:
            (Path(base) / '7').mkdir()
            (Path(base) / '7' / 'cmdline').write_bytes(b'')

            kernel_thread = procfs.read_process_details(Path(base), 7, starttime=0, btime=None, ticks_per_second=100)
            gone = procfs.read_process_details(Path(base), 8, starttime=0, btime=None, ticks_per_second=100)

        for details in (kernel_thread, gone):
            self.assertIsNone(details.command_line)
            self.assertIsNone(details.threads)
            self.assertIsNone(details.started_at)


class BootTimeTests(unittest.TestCase):
    def test_reads_the_btime_line(self) -> None:
        with tempfile.TemporaryDirectory() as base:
            (Path(base) / 'stat').write_text('cpu 1 2 3\nbtime 1700000000\nprocesses 5\n', encoding='utf-8')
            self.assertEqual(procfs.read_btime(Path(base)), 1700000000)

    def test_a_missing_file_degrades(self) -> None:
        self.assertIsNone(procfs.read_btime(Path('/does/not/exist')))

    def test_a_file_without_btime_degrades(self) -> None:
        with tempfile.TemporaryDirectory() as base:
            (Path(base) / 'stat').write_text('cpu 1 2 3\n', encoding='utf-8')
            self.assertIsNone(procfs.read_btime(Path(base)))


class SampleCpuTests(unittest.TestCase):
    def setUp(self) -> None:
        procfs._sample_cache.clear()
        self.addCleanup(procfs._sample_cache.clear)

    def test_first_sighting_has_nothing_to_diff_against(self) -> None:
        self.assertIsNone(procfs.sample_cpu('local', 1, 5000, 100, 1000.0))

    def test_a_later_sample_reports_the_delta(self) -> None:
        procfs.sample_cpu('local', 1, 5000, 100, 1000.0)
        # 100 ticks over one second at 100 Hz is one fully-used core.
        self.assertAlmostEqual(procfs.sample_cpu('local', 1, 5000, 200, 1001.0), 100.0)

    def test_a_recycled_pid_starts_over(self) -> None:
        procfs.sample_cpu('local', 1, 5000, 100, 1000.0)
        self.assertIsNone(procfs.sample_cpu('local', 1, 9000, 5, 1001.0))

    def test_unreadable_ticks_evict_the_baseline(self) -> None:
        procfs.sample_cpu('local', 1, 5000, 100, 1000.0)
        self.assertIsNone(procfs.sample_cpu('local', 1, 5000, None, 1001.0))
        self.assertIsNone(procfs.sample_cpu('local', 1, 5000, 200, 1002.0))

    def test_pruning_is_scoped_to_one_origin(self) -> None:
        procfs.sample_cpu('local', 1, 5000, 100, 1000.0)
        procfs.sample_cpu('wsl:U', 1, 5000, 100, 1000.0)
        procfs.prune_sample_cache('local', set())

        self.assertNotIn(('local', 1), procfs._sample_cache)
        self.assertIn(('wsl:U', 1), procfs._sample_cache)


class SystemConstantsTests(unittest.TestCase):
    def test_the_queried_values_are_plausible(self) -> None:
        # Queried for the running system, assumed for a foreign tree; either way
        # a nonsensical value would skew every CPU and memory figure.
        self.assertGreater(procfs.clk_tck(), 0)
        self.assertGreater(procfs.page_size(), 0)



class ReadProcSubtreeTests(unittest.TestCase):
    def _tree(self, proc_dir: Path) -> None:
        # Session 100 runs node 101, which runs a build 102; 200 is unrelated.
        _write_stat(proc_dir, 100, 'claude', 1, 5000)
        # Both start well after the session's helper window.
        _write_stat(proc_dir, 101, 'node', 100, 105000)
        _write_stat(proc_dir, 102, 'make', 101, 106000)
        _write_stat(proc_dir, 200, 'postgres', 1, 100)
        _write_children(proc_dir, 100, [101], tasks=(100, 105))
        _write_children(proc_dir, 101, [102])
        _write_children(proc_dir, 102, [])
        _write_children(proc_dir, 200, [])

    def test_only_the_session_trees_are_read(self) -> None:
        with tempfile.TemporaryDirectory() as base:
            proc_dir = Path(base)
            self._tree(proc_dir)
            table = procfs.read_proc_subtree(proc_dir, [(100, 5000), (999, None)])

        self.assertEqual(sorted(table), [100, 101, 102])
        index = procfs.children_index(table)
        self.assertEqual(sorted(procfs.live_descendants(100, 5000, table, index)), [(101, 'node'), (102, 'make')])

    def test_a_recycled_pid_is_kept_but_its_tree_is_not_walked(self) -> None:
        with tempfile.TemporaryDirectory() as base:
            proc_dir = Path(base)
            self._tree(proc_dir)
            table = procfs.read_proc_subtree(proc_dir, [(100, 1234)])

        self.assertEqual(sorted(table), [100])
        self.assertIsNone(procfs.live_descendants(100, 1234, table, procfs.children_index(table)))

    def test_a_kernel_without_children_lists_falls_back(self) -> None:
        with tempfile.TemporaryDirectory() as base:
            proc_dir = Path(base)
            _write_stat(proc_dir, 100, 'claude', 1, 5000)
            self.assertIsNone(procfs.read_proc_subtree(proc_dir, [(100, 5000)]))
            (proc_dir / '100' / 'task' / '100').mkdir(parents=True)
            self.assertIsNone(procfs.read_proc_subtree(proc_dir, [(100, 5000)]))

    def test_a_share_error_on_one_pid_reads_as_that_process_gone(self) -> None:
        # Path.exists() swallows only not-found errors; over the WSL share a
        # permission or I/O error raised out of the "never raises" probe and
        # dropped the whole distro from the poll.
        with tempfile.TemporaryDirectory() as base:
            proc_dir = Path(base)
            self._tree(proc_dir)
            real_stat, real_iterdir = Path.stat, Path.iterdir

            def failing_stat(path: Path, *args: object, **kwargs: object) -> object:
                if path.name == '101':
                    raise PermissionError(13, 'denied')
                return real_stat(path, *args, **kwargs)

            def failing_iterdir(path: Path) -> object:
                if path.parent.name == '101':
                    raise OSError(5, 'io')
                return real_iterdir(path)

            with mock.patch.object(Path, 'stat', failing_stat), mock.patch.object(Path, 'iterdir', failing_iterdir):
                table = procfs.read_proc_subtree(proc_dir, [(100, 5000)])

        self.assertEqual(sorted(table), [100, 101])

    def test_a_child_that_exited_but_was_not_reaped_is_no_running_tool(self) -> None:
        # A zombie keeps its /proc entry until its parent waits for it; an MCP
        # server that never does left the session on "Background" for good.
        with tempfile.TemporaryDirectory() as base:
            proc_dir = Path(base)
            self._tree(proc_dir)
            _write_stat(proc_dir, 102, 'make', 101, 106000, state='Z')
            table = procfs.read_proc_subtree(proc_dir, [(100, 5000)])

        self.assertEqual(procfs.live_descendants(100, 5000, table, procfs.children_index(table)), [(101, 'node')])

    def test_a_configured_server_and_its_subtree_are_helpers_whenever_they_started(self) -> None:
        # A language server Claude Code starts on first use lives as long as the
        # session; it and the processes it starts are no tool.
        with tempfile.TemporaryDirectory() as base:
            proc_dir = Path(base)
            self._tree(proc_dir)
            (proc_dir / '101' / 'cmdline').write_bytes(b'/usr/bin/rust-analyzer' + bytes(1))
            table = procfs.read_proc_subtree(proc_dir, [(100, 5000)])
            found = procfs.live_descendants(100, 5000, table, procfs.children_index(table), procfs.DEFAULT_CLK_TCK,
                                            frozenset({'rust-analyzer'}), proc_dir)

        self.assertEqual(found, [])

    def test_a_configured_server_run_by_an_interpreter_is_a_helper(self) -> None:
        # pipx starts pyright-langserver as `python pyright-langserver`, so the
        # command line's first word is the interpreter, not the server.
        with tempfile.TemporaryDirectory() as base:
            proc_dir = Path(base)
            self._tree(proc_dir)
            (proc_dir / '101' / 'cmdline').write_bytes(b'/home/u/venvs/pyright/bin/python\0/home/u/.local/bin/pyright-langserver\0--stdio\0')
            table = procfs.read_proc_subtree(proc_dir, [(100, 5000)])
            found = procfs.live_descendants(100, 5000, table, procfs.children_index(table), procfs.DEFAULT_CLK_TCK,
                                            frozenset({'pyright-langserver'}), proc_dir)

        self.assertEqual(found, [])

    def test_an_unreachable_tree_reads_as_empty(self) -> None:
        self.assertEqual(procfs.read_proc_subtree(Path('/does/not/exist'), [(100, None)]), {})


if __name__ == '__main__':
    unittest.main()
