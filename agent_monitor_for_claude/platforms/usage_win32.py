"""
Windows Resource Usage Backend
===============================

Reads what the usage meter turns into per-session CPU, memory, GPU and I/O
figures.  One ``NtQuerySystemInformation`` call returns every process's parent,
name, start time, processor time, private working set and transfer counters at
once - the same source the Task Manager reads - so no process is opened.  GPU
figures come from the system's performance counters (``GPU Engine`` and
``GPU Process Memory``), named in English so they resolve on any display
language.  Neither reads a command line, a window or any process memory;
:func:`process_origin` reads one process's working directory and command
line, and only for the root of an orphaned tree the usage view lists.
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes
import os
import re
import threading
import time
from typing import Callable, Iterable

import psutil

from ..procinfo import ProcessCounters, UsageCounters, busiest_engine, clip_arguments, session_tree
from .process_win32 import ticks_match_epoch

__all__ = ['orphan_roots', 'parse_gpu_instance', 'parse_gpu_memory_instance', 'process_origin', 'usage_counters']

# SystemProcessInformation, and the status that asks for a larger buffer.
_SYSTEM_PROCESS_INFORMATION = 5
_STATUS_INFO_LENGTH_MISMATCH = 0xC0000004
# The buffer the process list starts in; it grows to what the call asks for.
_INITIAL_BUFFER_BYTES = 512 * 1024
_MAX_BUFFER_BYTES = 64 * 1024 * 1024

# Process times are 100 ns units; a start time is a FILETIME (since 1601-01-01 UTC).
_TICKS_PER_SECOND = 10_000_000
_FILETIME_UNIX_OFFSET_SECONDS = 11_644_473_600

# The counters the GPU figures come from: each engine's utilization per process,
# and each process's dedicated GPU memory.
_GPU_ENGINE_COUNTER = '\\GPU Engine(*)\\Utilization Percentage'
_GPU_MEMORY_COUNTER = '\\GPU Process Memory(*)\\Dedicated Usage'
# A GPU Engine instance: pid_1234_luid_0x00000000_0x0000C7F1_phys_0_eng_3_engtype_3D.
_ENGINE_INSTANCE = re.compile(r'pid_(\d+)_luid_(0x[0-9a-f]+_0x[0-9a-f]+)_phys_(\d+)_eng_(\d+)', re.IGNORECASE)
# A GPU Process Memory instance: pid_1234_luid_0x00000000_0x0000C7F1_phys_0.
_MEMORY_INSTANCE = re.compile(r'pid_(\d+)_', re.IGNORECASE)

# Orphaned roots that are the logon session and the desktop themselves, not work a session left behind.
_DESKTOP_ROOTS = frozenset({'explorer.exe', 'csrss.exe', 'winlogon.exe'})
# A parent that started this long after its child is a recycled pid, not the parent.
_START_TOLERANCE_SECONDS = 1.0

_PDH_FMT_DOUBLE = 0x00000200
_PDH_FMT_LARGE = 0x00000400
_PDH_FMT_NOCAP100 = 0x00008000
_PDH_MORE_DATA = 0x800007D2
_PDH_CSTATUS_VALID_DATA = 0x0
_PDH_CSTATUS_NEW_DATA = 0x1


def usage_counters(requests: Iterable[tuple[int, int | None]]) -> UsageCounters:
    """Read every process's counters and the GPU's, and each live session's process tree.

    Parameters
    ----------
    requests : iterable of (pid, proc_start_ticks)
        The session processes from the registry, each with its recorded
        ``procStart`` (or ``None``); a pid whose start does not match it was
        recycled and gets no tree.

    Returns
    -------
    UsageCounters
        Covering the whole system.  An unreadable process list is an empty one,
        and unavailable GPU counters leave ``gpu`` ``None``.
    """
    processes, session_ids = _read_processes()
    sessions: dict[int, tuple[int, ...]] = {}
    for pid, proc_start_ticks in requests:
        counters = processes.get(pid)
        if counters is None or counters.started_at is None:
            continue
        if proc_start_ticks and not ticks_match_epoch(proc_start_ticks, counters.started_at):
            continue
        sessions[pid] = session_tree(pid, processes, strict_links=True)

    gpu, gpu_memory = _GPU.read()
    system_gpu = None if gpu is None else busiest_engine(gpu)
    orphans = orphan_roots(processes, session_ids, session_ids.get(os.getpid()))
    return UsageCounters(
        at=time.monotonic(), processes=processes, sessions=sessions, gpu=gpu, gpu_memory=gpu_memory, system_gpu=system_gpu, io_kind='io', complete=True,
        orphan_roots=orphans,
    )


def orphan_roots(processes: dict[int, ProcessCounters], session_ids: dict[int, int], own_session: int | None) -> tuple[int, ...]:
    """The roots of the process trees whose starter is gone, in this user's logon session.

    Windows does not reparent an orphan: its parent pid names a process that
    exited (or, once recycled, one that started after it).  Such a tree - a
    build a cancelled tool call left running - is reachable from no session.
    Services (another logon session) and the desktop shell are left out: they
    are the system's own, not work a session started.  Without a known logon
    session nothing is an orphan.
    """
    if own_session is None:
        return ()

    roots: list[int] = []
    for pid, counters in processes.items():
        if session_ids.get(pid) != own_session or counters.name in _DESKTOP_ROOTS:
            continue
        parent = processes.get(counters.ppid)
        if parent is not None and not _started_after(parent, counters):
            continue
        roots.append(pid)

    return tuple(sorted(roots))


def process_origin(pid: int, started_at: float | None) -> tuple[str | None, str | None]:
    """How one process was started: its working directory and its command line (clipped), each None when denied.

    Asked only for the root of an orphaned tree the usage view lists, so the
    tree says what it is.  A pid now held by another process (its start differs)
    tells nothing.
    """
    try:
        proc = psutil.Process(pid)
        if started_at is not None and abs(proc.create_time() - started_at) > _START_TOLERANCE_SECONDS:
            return None, None
    except (psutil.Error, OSError):
        return None, None

    cwd = _psutil_text(proc.cwd)
    try:
        arguments = [str(argument) for argument in proc.cmdline()]
    except (psutil.Error, OSError):
        arguments = []

    kept, clipped = clip_arguments(arguments)
    command = ' '.join(kept) + (' ...' if clipped else '') if kept else None
    return cwd, command


def _psutil_text(getter: Callable[[], str]) -> str | None:
    """One psutil text accessor, or None when the process is gone or the value denied."""
    try:
        return getter() or None
    except (psutil.Error, OSError):
        return None


def _started_after(parent: ProcessCounters, child: ProcessCounters) -> bool:
    """Whether *parent* started after *child* - a recycled pid, not the real parent."""
    if parent.started_at is None or child.started_at is None:
        return False

    return parent.started_at > child.started_at + _START_TOLERANCE_SECONDS


def parse_gpu_instance(name: str) -> tuple[int, str] | None:
    """Split a ``GPU Engine`` counter instance into its pid and an engine key, or None for another shape."""
    match = _ENGINE_INSTANCE.match(name)
    if match is None:
        return None

    pid, luid, phys, engine = match.groups()
    return int(pid), f'{luid.lower()}:{phys}:{engine}'


def parse_gpu_memory_instance(name: str) -> int | None:
    """The pid a ``GPU Process Memory`` counter instance names, or None for another shape."""
    match = _MEMORY_INSTANCE.match(name)
    return int(match.group(1)) if match else None


class _UnicodeString(ctypes.Structure):
    _fields_ = [
        ('Length', ctypes.c_ushort),
        ('MaximumLength', ctypes.c_ushort),
        ('Buffer', ctypes.c_void_p),
    ]


class _SystemProcessInformation(ctypes.Structure):
    _fields_ = [
        ('NextEntryOffset', ctypes.c_ulong),
        ('NumberOfThreads', ctypes.c_ulong),
        ('WorkingSetPrivateSize', ctypes.c_longlong),
        ('HardFaultCount', ctypes.c_ulong),
        ('NumberOfThreadsHighWatermark', ctypes.c_ulong),
        ('CycleTime', ctypes.c_ulonglong),
        ('CreateTime', ctypes.c_longlong),
        ('UserTime', ctypes.c_longlong),
        ('KernelTime', ctypes.c_longlong),
        ('ImageName', _UnicodeString),
        ('BasePriority', ctypes.c_long),
        ('UniqueProcessId', ctypes.c_void_p),
        ('InheritedFromUniqueProcessId', ctypes.c_void_p),
        ('HandleCount', ctypes.c_ulong),
        ('SessionId', ctypes.c_ulong),
        ('UniqueProcessKey', ctypes.c_size_t),
        ('PeakVirtualSize', ctypes.c_size_t),
        ('VirtualSize', ctypes.c_size_t),
        ('PageFaultCount', ctypes.c_ulong),
        ('PeakWorkingSetSize', ctypes.c_size_t),
        ('WorkingSetSize', ctypes.c_size_t),
        ('QuotaPeakPagedPoolUsage', ctypes.c_size_t),
        ('QuotaPagedPoolUsage', ctypes.c_size_t),
        ('QuotaPeakNonPagedPoolUsage', ctypes.c_size_t),
        ('QuotaNonPagedPoolUsage', ctypes.c_size_t),
        ('PagefileUsage', ctypes.c_size_t),
        ('PeakPagefileUsage', ctypes.c_size_t),
        ('PrivatePageCount', ctypes.c_size_t),
        ('ReadOperationCount', ctypes.c_longlong),
        ('WriteOperationCount', ctypes.c_longlong),
        ('OtherOperationCount', ctypes.c_longlong),
        ('ReadTransferCount', ctypes.c_longlong),
        ('WriteTransferCount', ctypes.c_longlong),
        ('OtherTransferCount', ctypes.c_longlong),
    ]


_ntdll = ctypes.WinDLL('ntdll')
_ntdll.NtQuerySystemInformation.argtypes = [ctypes.c_ulong, ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(ctypes.c_ulong)]
_ntdll.NtQuerySystemInformation.restype = ctypes.c_ulong


def _read_processes() -> tuple[dict[int, ProcessCounters], dict[int, int]]:
    """Every process's counters and logon session from one ``SystemProcessInformation`` query; empty when the query fails."""
    buffer = _query_process_list()
    if buffer is None:
        return {}, {}

    processes: dict[int, ProcessCounters] = {}
    session_ids: dict[int, int] = {}
    base = ctypes.addressof(buffer)
    offset = 0
    entry_size = ctypes.sizeof(_SystemProcessInformation)
    while offset + entry_size <= len(buffer):
        entry = _SystemProcessInformation.from_buffer(buffer, offset)
        pid = int(entry.UniqueProcessId or 0)
        # The Idle process (pid 0) is the processors' free time, not a process.
        if pid:
            processes[pid] = _counters_of(entry, base, len(buffer))
            session_ids[pid] = int(entry.SessionId)
        if not entry.NextEntryOffset:
            break
        offset += entry.NextEntryOffset

    return processes, session_ids


def _query_process_list() -> ctypes.Array[ctypes.c_char] | None:
    """The raw process list, growing the buffer while the system asks for more; None on failure."""
    size = _INITIAL_BUFFER_BYTES
    while size <= _MAX_BUFFER_BYTES:
        buffer = ctypes.create_string_buffer(size)
        needed = ctypes.c_ulong(0)
        status = _ntdll.NtQuerySystemInformation(_SYSTEM_PROCESS_INFORMATION, buffer, size, ctypes.byref(needed))
        if status == 0:
            return buffer
        if status != _STATUS_INFO_LENGTH_MISMATCH:
            return None
        # Processes start between the two calls; leave them room.
        size = max(size * 2, int(needed.value) + 64 * 1024)

    return None


def _counters_of(entry: _SystemProcessInformation, base: int, length: int) -> ProcessCounters:
    """One process entry as :class:`ProcessCounters`."""
    started_at = entry.CreateTime / _TICKS_PER_SECOND - _FILETIME_UNIX_OFFSET_SECONDS if entry.CreateTime > 0 else None
    io_bytes = entry.ReadTransferCount + entry.WriteTransferCount + entry.OtherTransferCount
    return ProcessCounters(
        ppid=int(entry.InheritedFromUniqueProcessId or 0),
        name=_image_name(entry.ImageName, base, length),
        started_at=started_at,
        cpu_seconds=(entry.UserTime + entry.KernelTime) / _TICKS_PER_SECOND,
        memory_bytes=max(0, int(entry.WorkingSetPrivateSize)),
        io_bytes=max(0, int(io_bytes)),
    )


def _image_name(name: _UnicodeString, base: int, length: int) -> str:
    """The process's image name, lowercased; its text lies inside the same buffer, which is checked."""
    if not name.Buffer or not name.Length:
        return ''

    if not base <= name.Buffer < base + length or name.Buffer + name.Length > base + length:
        return ''

    return ctypes.wstring_at(name.Buffer, name.Length // 2).lower()


class _PdhCounterValue(ctypes.Structure):
    _fields_ = [
        ('CStatus', ctypes.wintypes.DWORD),
        ('value', ctypes.c_double),
    ]


class _PdhCounterValueLarge(ctypes.Structure):
    _fields_ = [
        ('CStatus', ctypes.wintypes.DWORD),
        ('value', ctypes.c_longlong),
    ]


class _PdhItem(ctypes.Structure):
    _fields_ = [
        ('szName', ctypes.c_wchar_p),
        ('FmtValue', _PdhCounterValue),
    ]


class _PdhItemLarge(ctypes.Structure):
    _fields_ = [
        ('szName', ctypes.c_wchar_p),
        ('FmtValue', _PdhCounterValueLarge),
    ]


class _GpuCounters:
    """The performance-counter query the GPU figures come from, opened on first use.

    Utilization is a rate the counter library forms between two collections, so
    the query stays open between readings; the first reading has no rate yet.
    A system without the counters (no WDDM 2 driver, the counters disabled)
    reads as unsupported - ``(None, None)`` - and is not asked again.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._query: ctypes.c_void_p | None = None
        self._engine: ctypes.c_void_p | None = None
        self._memory: ctypes.c_void_p | None = None
        self._unavailable = False

    def read(self) -> tuple[dict[int, dict[str, float]] | None, dict[int, int] | None]:
        """Each process's utilization per engine and its dedicated GPU memory, or ``(None, None)`` when unsupported."""
        with self._lock:
            if self._unavailable or not self._open():
                return None, None

            if _pdh.PdhCollectQueryData(self._query) != 0:
                return {}, {}

            engines: dict[int, dict[str, float]] = {}
            for name, value in _counter_array(self._engine, _PDH_FMT_DOUBLE | _PDH_FMT_NOCAP100, _PdhItem):
                parsed = parse_gpu_instance(name)
                if parsed is None or value <= 0:
                    continue
                pid, engine = parsed
                per_engine = engines.setdefault(pid, {})
                per_engine[engine] = per_engine.get(engine, 0.0) + float(value)

            memory: dict[int, int] = {}
            for name, value in _counter_array(self._memory, _PDH_FMT_LARGE, _PdhItemLarge):
                pid = parse_gpu_memory_instance(name)
                if pid is not None and value > 0:
                    memory[pid] = memory.get(pid, 0) + int(value)

            return engines, memory

    def _open(self) -> bool:
        """Open the query and add both counters once; mark the GPU unavailable when that fails."""
        if self._query is not None:
            return True

        query = ctypes.c_void_p()
        if _pdh.PdhOpenQueryW(None, 0, ctypes.byref(query)) != 0:
            self._unavailable = True
            return False

        engine = ctypes.c_void_p()
        memory = ctypes.c_void_p()
        if (_pdh.PdhAddEnglishCounterW(query, _GPU_ENGINE_COUNTER, 0, ctypes.byref(engine)) != 0
                or _pdh.PdhAddEnglishCounterW(query, _GPU_MEMORY_COUNTER, 0, ctypes.byref(memory)) != 0):
            _pdh.PdhCloseQuery(query)
            self._unavailable = True
            return False

        self._query, self._engine, self._memory = query, engine, memory
        # The baseline the first rate is formed against.
        _pdh.PdhCollectQueryData(query)
        return True


def _counter_array(counter: ctypes.c_void_p | None, fmt: int, item_type: type[ctypes.Structure]) -> list[tuple[str, float]]:
    """Every instance of a wildcard counter as ``(instance name, value)``, valid values only."""
    if counter is None:
        return []

    size = ctypes.wintypes.DWORD(0)
    count = ctypes.wintypes.DWORD(0)
    status = _pdh.PdhGetFormattedCounterArrayW(counter, fmt, ctypes.byref(size), ctypes.byref(count), None)
    if status != _PDH_MORE_DATA or size.value == 0:
        return []

    buffer = ctypes.create_string_buffer(size.value)
    status = _pdh.PdhGetFormattedCounterArrayW(counter, fmt, ctypes.byref(size), ctypes.byref(count), buffer)
    if status != 0:
        return []

    items = ctypes.cast(buffer, ctypes.POINTER(item_type))
    values: list[tuple[str, float]] = []
    for index in range(count.value):
        item = items[index]
        if item.FmtValue.CStatus not in (_PDH_CSTATUS_VALID_DATA, _PDH_CSTATUS_NEW_DATA) or not item.szName:
            continue
        values.append((item.szName, item.FmtValue.value))

    return values


_pdh = ctypes.WinDLL('pdh')
_pdh.PdhOpenQueryW.argtypes = [ctypes.c_wchar_p, ctypes.c_size_t, ctypes.POINTER(ctypes.c_void_p)]
_pdh.PdhOpenQueryW.restype = ctypes.c_ulong
_pdh.PdhAddEnglishCounterW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_size_t, ctypes.POINTER(ctypes.c_void_p)]
_pdh.PdhAddEnglishCounterW.restype = ctypes.c_ulong
_pdh.PdhCollectQueryData.argtypes = [ctypes.c_void_p]
_pdh.PdhCollectQueryData.restype = ctypes.c_ulong
_pdh.PdhGetFormattedCounterArrayW.argtypes = [
    ctypes.c_void_p, ctypes.wintypes.DWORD, ctypes.POINTER(ctypes.wintypes.DWORD), ctypes.POINTER(ctypes.wintypes.DWORD), ctypes.c_void_p,
]
_pdh.PdhGetFormattedCounterArrayW.restype = ctypes.c_ulong
_pdh.PdhCloseQuery.argtypes = [ctypes.c_void_p]
_pdh.PdhCloseQuery.restype = ctypes.c_ulong

_GPU = _GpuCounters()
