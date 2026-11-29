"""
Resource Usage
==============

What each live session costs the machine right now: processor, memory, GPU and
I/O, summed over the session's whole process tree, next to the machine's own
totals and the processes no session owns.  The page asks for it every few
seconds while it shows the figures (``Api.get_resource_usage``).

A reading holds cumulative counters (``process_probe.usage_counters`` per
process, :func:`read_system_counters` for the machine); :class:`UsageMeter`
keeps the previous reading and turns the difference into rates, so the first
reading after a start has no processor or I/O rate yet.  Processor figures are
percent of one core (100 is one fully used core) - the page scales them to the
whole machine with ``cores``.  Numbers and process names leave this module,
and for the root of an orphaned process tree its working directory and command
line, so the tree can be named and matched to a session.
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Mapping

import psutil

from .paths import SessionRoot
from .procinfo import UsageCounters, busiest_engine, session_tree
from .process_probe import process_origin, usage_counters
from .roots import session_roots
from .sessions import list_sessions
from .wsl import wsl_usage_counters

__all__ = ['OriginReader', 'SystemCounters', 'UsageMeter', 'read_system_counters', 'read_usage', 'usage_report']

# How many processes outside every session are listed by name, and how many orphaned trees.
_TOP_OTHERS = 6
_TOP_ORPHANS = 8
# How many orphan roots' working directory and command line are remembered.
_ORIGINS_KEPT = 256
# Network adapters that carry no traffic of the machine's own.
_LOOPBACK_PREFIXES = ('lo', 'loopback')

# Reads an orphaned root's working directory and command line: (pid, started_at) -> (cwd, command).
OriginReader = Callable[[int, float | None], tuple[str | None, str | None]]


@dataclass(frozen=True)
class SystemCounters:
    """One reading of the machine's own counters.

    ``cpu_busy_seconds`` and ``cpu_total_seconds`` are summed over every
    logical processor; ``disk_bytes`` is read plus written since boot;
    ``network`` holds ``(adapter, bytes received, bytes sent)`` per adapter that
    is up.  Any figure the system would not tell is ``None``.
    """

    at: float
    cores: int
    cpu_busy_seconds: float | None
    cpu_total_seconds: float | None
    memory_used: int | None
    memory_total: int | None
    disk_bytes: int | None
    network: tuple[tuple[str, int, int], ...] = ()


def read_usage() -> tuple[dict[str, UsageCounters], SystemCounters]:
    """Read the counters of every root's live sessions and of the machine, one reading per root.

    The local root covers the whole process table; a WSL root only its
    sessions' trees.  A root whose read fails is left out of this reading.
    """
    readings: dict[str, UsageCounters] = {}
    for root in session_roots():
        requests = _session_requests(root)
        try:
            readings[root.origin] = usage_counters(requests) if root.proc_dir is None else wsl_usage_counters(root, requests)
        except Exception:
            continue

    return readings, read_system_counters()


def read_system_counters() -> SystemCounters:
    """The machine's processor time, memory, disk transfers and network traffic, through psutil."""
    cores = psutil.cpu_count(logical=True) or 1
    busy = total = None
    try:
        times = psutil.cpu_times()
        idle = float(getattr(times, 'idle', 0.0)) + float(getattr(times, 'iowait', 0.0))
        total = float(sum(times))
        busy = max(0.0, total - idle)
    except (OSError, RuntimeError):
        pass

    memory_used = memory_total = None
    try:
        memory = psutil.virtual_memory()
        memory_used, memory_total = int(memory.total - memory.available), int(memory.total)
    except (OSError, RuntimeError):
        pass

    return SystemCounters(
        at=time.monotonic(), cores=int(cores), cpu_busy_seconds=busy, cpu_total_seconds=total, memory_used=memory_used, memory_total=memory_total,
        disk_bytes=_disk_bytes(), network=_network_counters(),
    )


def usage_report(
    previous: Mapping[str, UsageCounters], current: Mapping[str, UsageCounters], previous_system: SystemCounters | None, system: SystemCounters,
    origin_of: OriginReader,
) -> tuple[dict[str, Any], dict[str, dict[int, dict[str, float | None]]]]:
    """Turn two readings into what the page shows, and every process's own rates.

    Parameters
    ----------
    previous, current : mapping of origin to UsageCounters
        The last reading and this one; an origin missing from *previous* has
        no rates yet.
    previous_system, system : SystemCounters
        The machine's counters at the same two moments.
    origin_of : callable
        ``(pid, started_at) -> (cwd, command line)`` of an orphaned tree's root.

    Returns
    -------
    tuple[dict, dict]
        The report (``cores``, ``io_kind``, ``gpu``, ``system``, ``sessions``,
        ``others`` with its ``orphans`` and ``top``) and, per origin, each
        process's ``cpu``, ``io`` and ``gpu``.
    """
    sessions: list[dict[str, Any]] = []
    rates_by_origin: dict[str, dict[int, dict[str, float | None]]] = {}
    others: dict[str, Any] | None = None
    local = current.get('local')

    for origin, reading in current.items():
        rates = _process_rates(previous.get(origin), reading)
        rates_by_origin[origin] = rates
        for pid, tree in reading.sessions.items():
            sessions.append({'origin': origin, 'pid': pid, **_tree_figures(reading, rates, tree)})
        if reading.complete:
            others = _others(reading, rates, origin_of)

    report = {
        'cores': system.cores,
        'io_kind': local.io_kind if local is not None else 'io',
        'gpu': bool(local is not None and local.gpu is not None),
        'system': _system_figures(previous_system, system, local),
        'sessions': sessions,
        'others': others,
    }
    return report, rates_by_origin


class UsageMeter:
    """Keeps the previous reading, so each call reports the rates since the last one.

    One instance lives with the bridge.  Calls may come from several bridge
    threads: one lock keeps each reading paired with the one before it, and a
    second guards only the latest rates, so the process panel never waits for
    a whole reading (a WSL distro's is read over its share).
    """

    def __init__(self) -> None:
        self._sample_lock = threading.Lock()
        self._rates_lock = threading.Lock()
        self._previous: dict[str, UsageCounters] = {}
        self._previous_system: SystemCounters | None = None
        self._rates: dict[str, dict[int, dict[str, float | None]]] = {}
        self._origins: dict[tuple[int, float | None], tuple[str | None, str | None]] = {}

    def sample(self) -> dict[str, Any]:
        """Take a reading and return the report against the previous one."""
        with self._sample_lock:
            readings, system = read_usage()
            report, rates = usage_report(self._previous, readings, self._previous_system, system, self._origin)
            self._previous, self._previous_system = readings, system
            with self._rates_lock:
                self._rates = rates

        return report

    def process_rates(self, origin: str, pid: int) -> dict[str, float | None]:
        """One process's ``cpu``, ``io`` and ``gpu`` from the latest report; empty when it had none."""
        with self._rates_lock:
            return dict(self._rates.get(origin, {}).get(pid, {}))

    def _origin(self, pid: int, started_at: float | None) -> tuple[str | None, str | None]:
        """An orphan root's working directory and command line, read once per process (pid and start)."""
        key = (pid, started_at)
        if key not in self._origins:
            if len(self._origins) >= _ORIGINS_KEPT:
                self._origins.pop(next(iter(self._origins)))
            self._origins[key] = process_origin(pid, started_at)

        return self._origins[key]


def _session_requests(root: SessionRoot) -> list[tuple[int, int | None]]:
    """The ``(pid, procStart)`` of every registry record of *root*, each pid once."""
    requests: dict[int, int | None] = {}
    for record in list_sessions(root):
        pid = record.get('pid')
        if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0 or pid in requests:
            continue
        ticks = record.get('proc_start_ticks')
        requests[pid] = ticks if isinstance(ticks, int) and not isinstance(ticks, bool) else None

    return list(requests.items())


def _process_rates(previous: UsageCounters | None, current: UsageCounters) -> dict[int, dict[str, float | None]]:
    """Each process's processor (percent of one core) and I/O (bytes per second) since *previous*, and its GPU load."""
    elapsed = None if previous is None else current.at - previous.at
    rates: dict[int, dict[str, float | None]] = {}
    for pid, counters in current.processes.items():
        before = None if previous is None or elapsed is None or elapsed <= 0 else previous.processes.get(pid)
        if before is not None and before.started_at != counters.started_at:
            before = None
        cpu = io = None
        if before is not None and elapsed is not None:
            cpu = _rate(before.cpu_seconds, counters.cpu_seconds, elapsed, 100.0)
            io = _rate(before.io_bytes, counters.io_bytes, elapsed, 1.0)
        gpu = None if current.gpu is None else busiest_engine(current.gpu, (pid,))
        rates[pid] = {'cpu': cpu, 'io': io, 'gpu': gpu}

    return rates


def _rate(before: float | int | None, after: float | int | None, elapsed: float, scale: float) -> float | None:
    """How fast a cumulative counter grew, times *scale*; None when either reading is unknown."""
    if before is None or after is None:
        return None

    return max(0.0, (after - before) / elapsed * scale)


def _tree_figures(reading: UsageCounters, rates: Mapping[int, Mapping[str, float | None]], pids: tuple[int, ...]) -> dict[str, Any]:
    """The summed figures of one group of processes: a session's tree, or everything outside the sessions."""
    gpu_memory = reading.gpu_memory or {}
    return {
        'cpu': _sum_known(rates.get(pid, {}).get('cpu') for pid in pids),
        'memory': _sum_known(reading.processes[pid].memory_bytes for pid in pids if pid in reading.processes),
        'io': _sum_known(rates.get(pid, {}).get('io') for pid in pids),
        'gpu': None if reading.gpu is None else busiest_engine(reading.gpu, pids),
        'gpu_memory': None if reading.gpu is None else sum(gpu_memory.get(pid, 0) for pid in pids),
        'processes': len(pids),
    }


def _sum_known(values: Iterable[float | int | None]) -> float | None:
    """The sum of the values that are known, or None when none is."""
    total = None
    for value in values:
        if value is not None:
            total = (total or 0) + value

    return total


def _others(reading: UsageCounters, rates: Mapping[int, Mapping[str, float | None]], origin_of: OriginReader) -> dict[str, Any]:
    """Everything outside the sessions' trees: the summed figures, the busiest orphaned trees and the busiest other processes.

    The summed figures cover every process outside the sessions, the orphaned
    trees included.  An orphaned tree (see ``UsageCounters.orphan_roots``) is
    listed as one entry with its root's working directory and command line, so
    it says what it is and where it runs; the processes it holds are not
    listed again among the busiest others.
    """
    owned: set[int] = set()
    for tree in reading.sessions.values():
        owned.update(tree)

    outside = tuple(pid for pid in reading.processes if pid not in owned)
    figures = _tree_figures(reading, rates, outside)

    claimed = set(owned)
    orphans: list[tuple[float, int, int, tuple[int, ...]]] = []
    for root in reading.orphan_roots:
        if root in claimed:
            continue
        tree = tuple(pid for pid in session_tree(root, reading.processes, strict_links=True) if pid not in claimed)
        claimed.update(tree)
        if not tree:
            continue
        tree_figures = _tree_figures(reading, rates, tree)
        orphans.append((tree_figures['cpu'] or 0.0, tree_figures['memory'] or 0, root, tree))
    orphans.sort(reverse=True)

    figures['orphans'] = []
    for _cpu, _memory, root, tree in orphans[:_TOP_ORPHANS]:
        cwd, command = origin_of(root, reading.processes[root].started_at)
        figures['orphans'].append({'pid': root, 'name': reading.processes[root].name, 'cwd': cwd, 'command': command, **_tree_figures(reading, rates, tree)})

    ranked: list[tuple[float, int, int]] = []
    for pid in outside:
        if pid in claimed:
            continue
        ranked.append((rates.get(pid, {}).get('cpu') or 0.0, reading.processes[pid].memory_bytes or 0, pid))
    ranked.sort(reverse=True)

    figures['top'] = []
    for _cpu, _memory, pid in ranked[:_TOP_OTHERS]:
        process_rates = rates.get(pid, {})
        figures['top'].append({
            'pid': pid, 'name': reading.processes[pid].name, 'cpu': process_rates.get('cpu'), 'memory': reading.processes[pid].memory_bytes,
            'io': process_rates.get('io'), 'gpu': process_rates.get('gpu'),
        })

    return figures


def _system_figures(previous: SystemCounters | None, system: SystemCounters, local: UsageCounters | None) -> dict[str, Any]:
    """The machine's processor (percent of one core, like every processor figure here), memory, GPU, disk and network."""
    elapsed = None if previous is None else system.at - previous.at
    disk = None
    if elapsed and elapsed > 0 and previous is not None:
        disk = _rate(previous.disk_bytes, system.disk_bytes, elapsed, 1.0)

    before = {name: (received, sent) for name, received, sent in previous.network} if previous is not None else {}
    network: list[dict[str, Any]] = []
    for name, received, sent in system.network:
        last = before.get(name)
        rx = tx = None
        if last is not None and elapsed and elapsed > 0:
            rx = _rate(last[0], received, elapsed, 1.0)
            tx = _rate(last[1], sent, elapsed, 1.0)
        network.append({'name': name, 'rx': rx, 'tx': tx})

    return {
        'cpu': _cpu_load(previous, system), 'memory_used': system.memory_used, 'memory_total': system.memory_total,
        'gpu': None if local is None else local.system_gpu, 'disk': disk, 'network': network,
    }


def _cpu_load(previous: SystemCounters | None, system: SystemCounters) -> float | None:
    """The machine's processor load since *previous*, in percent of one core (all cores busy: ``cores * 100``)."""
    if previous is None:
        return None

    busy_before, total_before = previous.cpu_busy_seconds, previous.cpu_total_seconds
    busy_now, total_now = system.cpu_busy_seconds, system.cpu_total_seconds
    if busy_before is None or total_before is None or busy_now is None or total_now is None:
        return None

    span = total_now - total_before
    if span <= 0:
        return None

    return min(1.0, max(0.0, (busy_now - busy_before) / span)) * system.cores * 100.0


def _disk_bytes() -> int | None:
    """The bytes read from and written to every disk since boot, or None when the system keeps no such count."""
    try:
        counters = psutil.disk_io_counters()
    except (OSError, RuntimeError):
        return None

    if counters is None:
        return None

    return int(counters.read_bytes + counters.write_bytes)


def _network_counters() -> tuple[tuple[str, int, int], ...]:
    """``(adapter, received, sent)`` of each adapter that is up, loopback left out."""
    try:
        counters = psutil.net_io_counters(pernic=True)
        stats = psutil.net_if_stats()
    except (OSError, RuntimeError):
        return ()

    adapters: list[tuple[str, int, int]] = []
    for name, counter in counters.items():
        state = stats.get(name)
        if state is None or not state.isup or name.lower().startswith(_LOOPBACK_PREFIXES):
            continue
        adapters.append((name, int(counter.bytes_recv), int(counter.bytes_sent)))

    return tuple(sorted(adapters))
