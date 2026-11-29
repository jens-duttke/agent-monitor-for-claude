"""
Linux Resource Usage Backend
=============================

Reads what the usage meter turns into per-session CPU, memory, GPU and disk
figures.  One scan of ``/proc`` (:mod:`agent_monitor_for_claude.procfs`, every
process's ``stat``) gives each process's parent, start, processor time and
resident memory.  For the processes of a session's own tree, ``io`` adds the
bytes it moved to and from storage, and the ``fdinfo`` of the GPU devices it
holds open its GPU engine time - written by the amdgpu, i915, xe, msm and
panfrost drivers among others; a driver without those stats (NVIDIA's
proprietary one) leaves the GPU figures unknown.  The machine's GPU load comes
from ``gpu_busy_percent`` in sysfs where the driver writes one.
"""
from __future__ import annotations

import dataclasses
import threading
import time
from pathlib import Path
from typing import Iterable

from .. import procfs
from ..procinfo import UsageCounters, session_tree

__all__ = ['gpu_rates', 'process_origin', 'usage_counters']

# The running system's own process tree, and where the GPUs say how busy they are.
_PROC_DIR = Path('/proc')
_DRM_CLASS_DIR = Path('/sys/class/drm')
_NANOSECONDS_PER_SECOND = 1_000_000_000


def usage_counters(requests: Iterable[tuple[int, int | None]]) -> UsageCounters:
    """Read every process's counters, and the disk and GPU counters of each live session's tree.

    Parameters
    ----------
    requests : iterable of (pid, proc_start_ticks)
        The session processes from the registry, each with its recorded
        ``procStart`` (``/proc/[pid]/stat`` field 22) or ``None``; a pid whose
        start does not match it was recycled and gets no tree.

    Returns
    -------
    UsageCounters
        Covering the whole system; ``gpu`` is ``None`` while no session process
        holds a GPU that reports usage stats.
    """
    table = procfs.read_proc_table(_PROC_DIR)
    processes = procfs.process_counters(table, procfs.clk_tck(), procfs.page_size())

    sessions: dict[int, tuple[int, ...]] = {}
    for pid, proc_start_ticks in requests:
        counters = processes.get(pid)
        if counters is None:
            continue
        if proc_start_ticks is not None and float(proc_start_ticks) != counters.started_at:
            continue
        sessions[pid] = session_tree(pid, processes, strict_links=False)

    now = time.monotonic()
    busy: dict[int, tuple[float | None, dict[str, int]]] = {}
    gpu_memory: dict[int, int] = {}
    for tree in sessions.values():
        for pid in tree:
            counters = processes[pid]
            processes[pid] = dataclasses.replace(counters, io_bytes=procfs.read_io_bytes(_PROC_DIR, pid))
            engines, vram = procfs.read_drm_usage(_PROC_DIR, pid)
            if engines:
                busy[pid] = (counters.started_at, engines)
            if vram:
                gpu_memory[pid] = vram

    gpu = _GPU_SAMPLES.rates(busy, now)
    return UsageCounters(
        at=now, processes=processes, sessions=sessions, gpu=gpu, gpu_memory=gpu_memory if gpu is not None else None,
        system_gpu=_system_gpu_percent(), io_kind='disk', complete=True,
    )


def process_origin(pid: int, started_at: float | None) -> tuple[str | None, str | None]:
    """How one process was started: its working directory and command line; ``(None, None)`` on Linux.

    Linux hands an orphan to init or the nearest subreaper, so no tree is ever
    left without a parent and :func:`usage_counters` names no orphan roots to
    describe.
    """
    return None, None


def gpu_rates(
    previous: dict[int, tuple[float | None, float, dict[str, int]]], busy: dict[int, tuple[float | None, dict[str, int]]], now: float,
) -> dict[int, dict[str, float]]:
    """Each process's utilization per engine since *previous*: busy nanoseconds gained over the time passed.

    *previous* holds ``pid -> (start, read at, {engine: busy ns})``; a process
    first seen, or a recycled pid (another start), has no rate yet.  A counter
    that went back (a client reopened) is no rate either.
    """
    rates: dict[int, dict[str, float]] = {}
    for pid, (started_at, engines) in busy.items():
        before = previous.get(pid)
        if before is None or before[0] != started_at or now <= before[1]:
            continue
        elapsed_ns = (now - before[1]) * _NANOSECONDS_PER_SECOND
        per_engine: dict[str, float] = {}
        for engine, nanoseconds in engines.items():
            gained = nanoseconds - before[2].get(engine, nanoseconds)
            if gained > 0:
                per_engine[engine] = min(100.0, gained / elapsed_ns * 100.0)
        rates[pid] = per_engine

    return rates


class _GpuSamples:
    """The previous engine readings each GPU rate is formed against."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._previous: dict[int, tuple[float | None, float, dict[str, int]]] = {}

    def rates(self, busy: dict[int, tuple[float | None, dict[str, int]]], now: float) -> dict[int, dict[str, float]] | None:
        """The rates since the previous reading, or None while no process reports GPU usage at all."""
        with self._lock:
            rates = gpu_rates(self._previous, busy, now)
            self._previous = {pid: (started_at, now, engines) for pid, (started_at, engines) in busy.items()}

        return rates if busy else None


def _system_gpu_percent() -> float | None:
    """The busiest GPU's load from sysfs ``gpu_busy_percent``, or None when no driver writes one."""
    try:
        cards = [card for card in _DRM_CLASS_DIR.iterdir() if card.name.startswith('card') and '-' not in card.name]
    except OSError:
        return None

    values: list[float] = []
    for card in cards:
        try:
            text = (card / 'device' / 'gpu_busy_percent').read_text(encoding='ascii').strip()
        except OSError:
            continue
        if text.isdigit():
            values.append(float(text))

    return max(values) if values else None


_GPU_SAMPLES = _GpuSamples()

