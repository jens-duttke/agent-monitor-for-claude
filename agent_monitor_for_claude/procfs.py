"""
Procfs Reader
==============

Reads a Linux ``/proc`` tree and answers the questions the process probe asks
of it: which pids exist, how they are related, when each started, and what CPU
and memory each is using.  Per process, ``/proc/[pid]/stat`` is opened - process
names, parent links, start times, and resource counters - and, for a walk down
from known pids (:func:`read_proc_subtree`), the ``task/[tid]/children`` lists.
One process's ``cmdline``, ``exe``, ``cwd`` and ``status`` are read only by
:func:`read_process_details`, for the one process the user selected.  For the
resource usage of a session's own processes, :func:`read_io_bytes` reads
``io`` and :func:`read_drm_usage` the ``fdinfo`` of open GPU devices.

Two callers share it, and they differ only in which ``/proc`` they hand in:

* :mod:`agent_monitor_for_claude.platforms.process_linux` reads the running
  system's own ``/proc`` for a native Linux session;
* :mod:`agent_monitor_for_claude.wsl` reads a WSL distro's ``/proc`` over the
  ``\\\\wsl.localhost`` share, from a Windows host.

Every read degrades rather than raises: an unreachable tree yields an empty
table, and one process whose ``stat`` file cannot be read or parsed is skipped
without affecting the rest of the scan.  A single unreadable process must never
hide every other session.
"""
from __future__ import annotations

import os
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

from .procinfo import SESSION_HELPER_WINDOW_SECONDS, ProcessCounters, ProcessDetails, clip_arguments, program_names

__all__ = [
    'DEFAULT_CLK_TCK', 'DEFAULT_PAGE_SIZE', 'ProcEntry', 'ancestors', 'children_index', 'clk_tck',
    'live_descendants', 'page_size', 'parse_drm_fdinfo', 'parse_io', 'prune_sample_cache', 'process_counters', 'read_btime', 'read_drm_usage',
    'read_io_bytes', 'read_process_details', 'read_proc_subtree', 'read_proc_table', 'sample_cpu', 'start_times',
]

# Linux clock ticks per second, used to interpret /proc/[pid]/stat's tick-based fields (starttime,
# utime, stime here).  The kernel's long-standing default; :func:`clk_tck` queries the real value
# where the tree being read is the running system's own, and callers reading a *foreign* tree (a WSL
# distro) fall back to this constant rather than running a program inside it to ask.  Liveness
# compares starttime values directly and never needs it, so a mismatched tick rate only widens or
# narrows the session-helper window and skews the CPU/uptime figures - it can never make a live
# session read as dead or vice versa.
DEFAULT_CLK_TCK = 100

# Linux's usual page size (bytes), used to convert /proc/[pid]/stat's RSS field (pages) to bytes.
# Queried for the running system by :func:`page_size`, assumed for a foreign tree for the same
# reason as the tick rate above.
DEFAULT_PAGE_SIZE = 4096

_MAX_ANCESTOR_DEPTH = 15

# Files read at once while walking down a process tree (see read_proc_subtree).
_SUBTREE_WORKERS = 16

# The most of a process's cmdline file read; the arguments are cut to less than this anyway.
_CMDLINE_MAX_BYTES = 64 * 1024

# The most open files of one process checked for a GPU device.
_MAX_FDS_CHECKED = 4096
# Where the kernel's GPU devices live; an open file there is a GPU client.
_DRM_DEVICE_PREFIX = '/dev/dri/'
# fdinfo memory units, as the DRM usage stats write them.
_DRM_MEMORY_UNITS = {'': 1, 'KiB': 1024, 'MiB': 1024 * 1024, 'GiB': 1024 * 1024 * 1024}


@dataclass(frozen=True)
class ProcEntry:
    """One process as read from ``/proc/[pid]/stat``.

    Attributes
    ----------
    comm : str
        The process name (stat field 2).  The kernel caps it at 15 characters,
        so a longer executable name arrives truncated - callers matching against
        a name table must allow for that.
    ppid : int
        Parent process id (field 4).
    starttime : int
        Start time in clock ticks since boot (field 22) - the same unit the
        Claude Code session registry records in ``procStart`` on Linux.
    rss_pages : int or None
        Resident set size in pages (field 24), or ``None`` when it did not parse.
    cpu_ticks : int or None
        Cumulative ``utime + stime`` (fields 14 and 15), or ``None`` when either
        did not parse.
    state : str
        The one-letter state (field 3); ``Z`` (zombie) and ``X`` (dead) mean the
        process has exited and only its entry remains.
    """

    comm: str
    ppid: int
    starttime: int
    rss_pages: int | None
    cpu_ticks: int | None
    state: str = ''


# A process in one of these states has exited; only its /proc entry is left.
_EXITED_STATES = frozenset({'Z', 'X'})


def clk_tck() -> int:
    """Return the running system's clock ticks per second, or the default when unavailable."""
    try:
        value = os.sysconf('SC_CLK_TCK')
    except (AttributeError, ValueError, OSError):
        return DEFAULT_CLK_TCK

    return int(value) if value and value > 0 else DEFAULT_CLK_TCK


def page_size() -> int:
    """Return the running system's page size in bytes, or the default when unavailable."""
    try:
        value = os.sysconf('SC_PAGE_SIZE')
    except (AttributeError, ValueError, OSError):
        return DEFAULT_PAGE_SIZE

    return int(value) if value and value > 0 else DEFAULT_PAGE_SIZE


def read_proc_table(proc_dir: Path, strict: bool = False) -> dict[int, ProcEntry]:
    """Return one :class:`ProcEntry` per numeric entry under *proc_dir*.

    Any ``OSError`` while listing *proc_dir* (the tree unreachable, a share gone) yields an empty
    table rather than raising; likewise a pid whose own ``stat`` file cannot be read, or whose
    ``comm``, ``ppid``, or ``starttime`` do not parse, is skipped rather than aborting the whole
    scan.  ``rss_pages`` and ``cpu_ticks`` feed the resource panel alone, so either degrades to
    ``None`` on its own rather than dropping the whole entry.
    """
    table: dict[int, ProcEntry] = {}

    try:
        entries = list(proc_dir.iterdir())
    except OSError:
        # With *strict*, an unreadable tree is an error, not "no process alive".
        if strict:
            raise
        return table

    for entry in entries:
        if not entry.name.isdigit():
            continue

        parsed_entry = _read_entry(entry)
        if parsed_entry is not None:
            table[int(entry.name)] = parsed_entry

    return table


def read_proc_subtree(proc_dir: Path, roots: Iterable[tuple[int, int | None]], strict: bool = False) -> dict[int, ProcEntry] | None:
    """Return the entries of the *roots* and all their descendants, or None when the kernel lists no children.

    Walks down from each pid through ``task/[tid]/children`` instead of reading every process's
    ``stat``: a WSL distro running containers holds a thousand processes or more, and over the
    ``\\\\wsl.localhost`` share each read costs milliseconds, so the full table took seconds on
    every poll while the sessions' own trees are a few dozen entries.  The result has the shape
    :func:`read_proc_table` returns, restricted to those trees, so :func:`children_index` and
    :func:`live_descendants` answer exactly as they would on the full table.

    Each root is ``(pid, starttime)``, the start time ``None`` when unknown.  The directory listing
    (one cheap read) decides which pids exist, so the registry's many ended sessions cost nothing; a
    pid that exists with another start time was recycled - its entry is kept, so liveness reads it as
    stale, but its unrelated tree is not walked.  A pid whose ``stat`` is gone is simply absent, like
    a vanished process during a full scan.  An unreachable tree yields an empty table.  ``None`` means
    a ``children`` list was missing for a process that exists - a kernel built without
    ``CONFIG_PROC_CHILDREN`` - and the caller falls back to :func:`read_proc_table`.
    """
    table: dict[int, ProcEntry] = {}
    try:
        existing = {name for name in os.listdir(proc_dir) if name.isdigit()}
    except OSError:
        # With *strict*, an unreadable tree is an error, not "no process alive".
        if strict:
            raise
        return table

    candidates = [(pid, starttime) for pid, starttime in roots if str(pid) in existing]
    # One generation of the trees at a time, each read in parallel: over the
    # share every file is a round trip, and a node process alone lists a dozen
    # threads whose children have to be read.
    with ThreadPoolExecutor(max_workers=_SUBTREE_WORKERS) as pool:
        level: list[int] = []
        for (pid, starttime), entry in zip(candidates, pool.map(lambda root: _read_entry(proc_dir / str(root[0])), candidates)):
            if entry is None or pid in table:
                continue
            table[pid] = entry
            if starttime is None or entry.starttime == starttime:
                level.append(pid)

        seen: set[int] = set(level)
        while level:
            # Two flat rounds rather than one nested one: a job waiting on jobs
            # of its own pool would block it once every worker did so.
            task_lists = list(pool.map(lambda pid: _list_tasks(proc_dir / str(pid)), level))
            if any(tasks is None for tasks in task_lists):
                return None
            tasks = [task for task_list in task_lists for task in task_list]
            children_by_task = dict(zip(tasks, pool.map(_read_task_children, tasks)))

            next_level: list[int] = []
            for pid, task_list in zip(level, task_lists):
                lists = [children_by_task[task] for task in task_list]
                if task_list and all(children is None for children in lists):
                    if _exists(proc_dir / str(pid)):
                        return None
                    continue
                next_level.extend(child for children in lists if children for child in children if child not in seen)
            seen.update(next_level)
            entries = list(pool.map(lambda pid: _read_entry(proc_dir / str(pid)), next_level))
            level = []
            for pid, entry in zip(next_level, entries):
                if entry is not None:
                    table[pid] = entry
                    level.append(pid)

    return table


def _read_entry(pid_dir: Path) -> ProcEntry | None:
    """Parse one process's ``stat`` file, or None when it is gone or does not parse."""
    try:
        text = (pid_dir / 'stat').read_text(encoding='utf-8', errors='ignore')
    except OSError:
        return None

    parsed = parse_stat(text)
    if parsed is None:
        return None
    comm, fields = parsed

    try:
        ppid = int(fields[1])
        starttime = int(fields[19])
    except (IndexError, ValueError):
        return None

    rss_pages = _optional_int(fields, 21)
    utime = _optional_int(fields, 11)
    stime = _optional_int(fields, 12)
    cpu_ticks = None if utime is None or stime is None else utime + stime

    return ProcEntry(comm, ppid, starttime, rss_pages, cpu_ticks, fields[0] if fields else '')


def _list_tasks(pid_dir: Path) -> list[Path] | None:
    """Return the process's thread directories, ``[]`` when the process is gone, or None when it has no ``task`` directory.

    A child belongs to the thread that forked it, so every thread's ``children`` list is read.  A
    process that exists without a ``task`` directory - or, checked by the caller, without a single
    ``children`` file in it - means the kernel does not provide the lists.
    """
    try:
        return [task for task in (pid_dir / 'task').iterdir() if task.name.isdigit()]
    except OSError:
        return None if _exists(pid_dir) else []


def _exists(path: Path) -> bool:
    """Whether *path* exists; False on any error - ``Path.exists`` lets a permission or share error through."""
    try:
        path.stat()
    except OSError:
        return False

    return True


def _read_task_children(task: Path) -> list[int] | None:
    """Return one thread's child pids, ``[]`` when unreadable, or None when the ``children`` file does not exist."""
    try:
        text = (task / 'children').read_text(encoding='ascii', errors='ignore')
    except FileNotFoundError:
        return None
    except OSError:
        return []

    return [int(value) for value in text.split() if value.isdigit()]


def parse_stat(text: str) -> tuple[str, list[str]] | None:
    """Parse one ``/proc/[pid]/stat`` line into ``(comm, fields)``.

    ``comm`` (field 2) is process-settable (e.g. via ``prctl``/``/proc/self/comm``) and may itself
    contain spaces or parentheses - e.g. ``tmux: server (x)`` - so it cannot be delimited by the
    first ``)``.  Every field after it is numeric or a single letter, so the *last* ``)`` in the line
    is always the real close; everything between the first ``' ('`` and that closing paren is
    ``comm``, and everything after it, split on whitespace, is *fields*, where ``fields[N - 3]``
    holds stat field ``N`` (fields 1-2, pid and comm, are already consumed, so field 3, the state,
    lands at ``fields[0]``).  Returns ``None`` when the line has no ``)`` at all, or nothing shaped
    like ``' ('`` before it - either way too malformed to trust.
    """
    head, _, tail = text.rpartition(')')
    start = head.find(' (')
    if start == -1:
        return None

    comm = head[start + 2:]
    return comm, tail.split()


def children_index(table: dict[int, ProcEntry]) -> dict[int, list[int]]:
    """Build ``{parent_pid: [child_pid, ...]}`` from a parsed procfs table."""
    index: dict[int, list[int]] = {}
    for pid, entry in table.items():
        index.setdefault(entry.ppid, []).append(pid)

    return index


def ancestors(pid: int, table: dict[int, ProcEntry]) -> list[tuple[int, str]]:
    """Return *pid*'s ancestor chain as ``(pid, comm)``, nearest first.

    A parent that started after its child cannot be the real parent (the pid was recycled), so the
    walk stops there.  The chain is capped at a fixed depth, and a repeated pid ends it, so a
    corrupted table can never loop.
    """
    chain: list[tuple[int, str]] = []
    visited = {pid}
    current = pid

    for _ in range(_MAX_ANCESTOR_DEPTH):
        entry = table.get(current)
        if entry is None:
            break

        parent = table.get(entry.ppid)
        if parent is None or entry.ppid in visited:
            break

        if parent.starttime > entry.starttime:
            break

        chain.append((entry.ppid, parent.comm))
        visited.add(entry.ppid)
        current = entry.ppid

    return chain


def live_descendants(
    pid: int,
    proc_start_ticks: int | None,
    table: dict[int, ProcEntry],
    index: dict[int, list[int]],
    ticks_per_second: int = DEFAULT_CLK_TCK,
    helper_commands: frozenset[str] = frozenset(),
    proc_dir: Path | None = None,
) -> list[tuple[int, str]] | None:
    """Return *pid*'s meaningful descendants, or ``None`` when the session is not alive.

    A direct child whose command line (read from *proc_dir*) runs one of
    *helper_commands* - a server a plugin configures, which Claude Code starts
    on first use and keeps for the session - is a helper whenever it started,
    and so is everything below a helper.

    A pid absent from *table*, or one whose recorded ``starttime`` does not match
    *proc_start_ticks* (the kernel recycled the pid for an unrelated process), is not alive.  The
    comparison only runs when *proc_start_ticks* is not ``None``: ``0`` is a legitimate stat-field
    value (ticks since boot, not since some epoch), never a sentinel for "unknown".

    A descendant that started within :data:`~agent_monitor_for_claude.procinfo.SESSION_HELPER_WINDOW_SECONDS`
    of the session (a stdio MCP server, a watcher started alongside it) is excluded from the result;
    the walk continues *through* it regardless, so a genuine tool child spawned later by that helper
    still counts.

    Unlike the Windows walk, no per-link start-time check is needed: Linux reparents an orphan onto
    init or the nearest subreaper, so a recorded parent is always a real one - where Windows leaves
    the dead parent's pid in place, ready to graft a whole system subtree onto the session once that
    pid is recycled.  The helper window covers what is left of that case anyway, since anything that
    started before the session is excluded by the same comparison.
    """
    entry = table.get(pid)
    if entry is None or entry.state in _EXITED_STATES:
        return None

    if proc_start_ticks is not None and proc_start_ticks != entry.starttime:
        return None

    descendants: list[tuple[int, str]] = []
    visited = {pid}
    pending = [(child_pid, False) for child_pid in index.get(pid, [])]
    helper_window_ticks = SESSION_HELPER_WINDOW_SECONDS * ticks_per_second

    while pending:
        child_pid, under_helper = pending.pop()
        if child_pid in visited:
            continue
        visited.add(child_pid)

        child = table.get(child_pid)
        if child is None:
            continue

        helper = (under_helper or child.starttime - entry.starttime <= helper_window_ticks
                  or (child.ppid == pid and proc_dir is not None and _runs_helper_command(proc_dir, child_pid, child.starttime, helper_commands)))
        # An exited child whose parent has not waited for it yet is no running
        # tool; it has no children left either, so walking on loses nothing.
        if not helper and child.state not in _EXITED_STATES:
            descendants.append((child_pid, child.comm))

        pending.extend((grandchild, helper) for grandchild in index.get(child_pid, []))

    return descendants


def _runs_helper_command(proc_dir: Path, pid: int, starttime: int, helper_commands: frozenset[str]) -> bool:
    """Whether *pid*'s program, as its command line names it, is one of *helper_commands* (lowercased stems).

    The names are the executable and, for a script interpreter, the script it
    runs (:func:`~agent_monitor_for_claude.procinfo.program_names`).  They are
    remembered per process (pid and start time), so the command line - a read
    over the share for a WSL distro - is read once per child, not per poll.
    """
    if not helper_commands:
        return False
    key = (str(proc_dir), pid, starttime)
    names = _programs.get(key)
    if names is None:
        try:
            raw = (proc_dir / str(pid) / 'cmdline').read_bytes()
        except OSError:
            raw = b''
        arguments = raw.decode('utf-8', errors='replace').split('\0')
        names = program_names(arguments)
        if len(_programs) >= _MAX_PROGRAMS:
            _programs.pop(next(iter(_programs)))
        _programs[key] = names

    return any(name in helper_commands for name in names)


# (proc dir, pid, start time) -> the names a child's command line runs its program under.
_programs: dict[tuple[str, int, int], tuple[str, ...]] = {}
_MAX_PROGRAMS = 512


def read_process_details(proc_dir: Path, pid: int, starttime: int, btime: int | None, ticks_per_second: int) -> ProcessDetails:
    """Return how *pid* was started, from where and when, read from its own ``/proc`` entry.

    The arguments come from ``cmdline`` (NUL-separated), the executable and the working directory
    from the ``exe`` and ``cwd`` links, the thread count from ``status``, and the start from the
    boot time plus *starttime*.  Each degrades to ``None`` on its own: another user's process hides
    its links, and the ``\\\\wsl.localhost`` share cannot resolve a link at all.
    """
    pid_dir = proc_dir / str(pid)
    started_at = None if btime is None else btime + starttime / ticks_per_second
    arguments, clipped = _read_cmdline(pid_dir)

    return ProcessDetails(
        pid=pid, command_line=arguments, executable=_read_link(pid_dir / 'exe'), cwd=_read_link(pid_dir / 'cwd'),
        started_at=started_at, threads=_read_threads(pid_dir), command_line_clipped=clipped,
    )


def _read_cmdline(pid_dir: Path) -> tuple[tuple[str, ...] | None, bool]:
    """The process's arguments and whether some were cut, or ``(None, False)`` when unreadable or empty (a kernel thread)."""
    try:
        with open(pid_dir / 'cmdline', 'rb') as handle:
            raw = handle.read(_CMDLINE_MAX_BYTES)
    except OSError:
        return None, False

    parts = raw.decode('utf-8', errors='replace').split('\0')
    if parts and parts[-1] == '':
        parts.pop()
    if not parts:
        return None, False

    arguments, clipped = clip_arguments(parts)
    return arguments, clipped or len(raw) >= _CMDLINE_MAX_BYTES


def _read_link(path: Path) -> str | None:
    """Where a ``/proc`` link points, or None when it cannot be resolved."""
    try:
        target = os.readlink(path)
    except (OSError, ValueError):
        return None

    return target or None


def _read_threads(pid_dir: Path) -> int | None:
    """The ``Threads:`` count from the process's ``status`` file, or None."""
    try:
        text = (pid_dir / 'status').read_text(encoding='utf-8', errors='ignore')
    except OSError:
        return None

    for line in text.splitlines():
        if line.startswith('Threads:'):
            return _optional_int(line.split(), 1)

    return None


def start_times(table: dict[int, ProcEntry], btime: int | None, ticks_per_second: int) -> dict[int, float | None]:
    """Each process's start time in POSIX seconds - the boot time plus its ``starttime`` ticks; all None without a boot time."""
    if btime is None or ticks_per_second <= 0:
        return {}

    return {pid: btime + entry.starttime / ticks_per_second for pid, entry in table.items()}


def read_btime(proc_dir: Path) -> int | None:
    """Return the system boot time (epoch seconds) from the ``btime`` line of ``<proc_dir>/stat``.

    A missing or unreadable file, or one with no parseable ``btime`` line, yields ``None`` rather
    than raising - callers degrade the uptime figure instead of failing the whole probe.
    """
    try:
        text = (proc_dir / 'stat').read_text(encoding='utf-8', errors='ignore')
    except OSError:
        return None

    for line in text.splitlines():
        if line.startswith('btime '):
            return _optional_int(line.split(), 1)

    return None


# Live CPU-tick baselines kept between calls so a percentage can be reported as the delta since the
# previous sample.  Keyed by (origin, pid) rather than pid alone - the running system and each WSL
# distro reuse the same pid range independently, so the origin disambiguates them the same way it
# disambiguates every other per-root lookup in this application.
_sample_lock = threading.Lock()
_sample_cache: dict[tuple[str, int], tuple[int, int, float]] = {}


def sample_cpu(
    origin: str, pid: int, starttime: int, cpu_ticks: int | None, now: float, ticks_per_second: int = DEFAULT_CLK_TCK,
) -> float | None:
    """Return one process's CPU percent, sampled against the previous call for the same ``(origin, pid)``.

    ``cpu_ticks`` is the process's cumulative ``utime + stime`` at *now* - procfs has no
    instantaneous CPU figure, only this running total, so a percentage needs two readings to diff.
    The first sighting of a given ``(origin, pid, starttime)`` therefore has nothing to diff against
    and reads ``None``; a later call within the same process's lifetime computes the ticks elapsed
    over the wall time elapsed since the previous sample.  A cached entry whose ``starttime`` no
    longer matches means the pid was recycled, so it is treated as an unseen first sighting rather
    than diffed against the old process's ticks.  ``cpu_ticks`` itself being ``None`` (the stat
    fields failed to parse) reads as ``None`` and evicts any cached baseline, so a later successful
    read starts over cleanly rather than diffing across the unreadable gap.
    """
    key = (origin, pid)
    if cpu_ticks is None:
        with _sample_lock:
            _sample_cache.pop(key, None)
        return None

    with _sample_lock:
        cached = _sample_cache.get(key)
        _sample_cache[key] = (starttime, cpu_ticks, now)

    if cached is None or cached[0] != starttime:
        return None

    _previous_starttime, previous_ticks, previous_wall = cached
    elapsed = now - previous_wall
    if elapsed <= 0:
        return None

    return max(0.0, ((cpu_ticks - previous_ticks) / ticks_per_second) / elapsed * 100.0)


def prune_sample_cache(origin: str, live_pids: set[int]) -> None:
    """Drop cached CPU baselines for *origin* whose pid fell out of the current descendant set.

    Scoped to *origin* alone: two roots' process panels sample independently, so a pid missing from
    *live_pids* here - simply because this call is for a different origin - must never evict that
    other origin's cached baseline.
    """
    with _sample_lock:
        for key in list(_sample_cache):
            if key[0] == origin and key[1] not in live_pids:
                _sample_cache.pop(key, None)


def process_counters(table: dict[int, ProcEntry], ticks_per_second: int, bytes_per_page: int) -> dict[int, ProcessCounters]:
    """The usage meter's counters for every process of *table*; ``io_bytes`` stays ``None`` (see :func:`read_io_bytes`).

    ``started_at`` is the ``starttime`` tick count: it is compared only with
    itself, to tell a recycled pid, and with a parent's, to tell a real child.
    An exited process (a zombie) holds nothing and is left out.
    """
    counters: dict[int, ProcessCounters] = {}
    for pid, entry in table.items():
        if entry.state in _EXITED_STATES:
            continue
        cpu_seconds = None if entry.cpu_ticks is None or ticks_per_second <= 0 else entry.cpu_ticks / ticks_per_second
        memory = None if entry.rss_pages is None else entry.rss_pages * bytes_per_page
        counters[pid] = ProcessCounters(ppid=entry.ppid, name=entry.comm, started_at=float(entry.starttime), cpu_seconds=cpu_seconds,
                                        memory_bytes=memory, io_bytes=None)

    return counters


def read_io_bytes(proc_dir: Path, pid: int) -> int | None:
    """The bytes *pid* read from and wrote to storage since it started, from ``/proc/[pid]/io``; None when unreadable.

    Another user's process denies the file, which reads as unknown, not as zero.
    """
    try:
        text = (proc_dir / str(pid) / 'io').read_text(encoding='ascii', errors='ignore')
    except OSError:
        return None

    return parse_io(text)


def parse_io(text: str) -> int | None:
    """``read_bytes`` plus ``write_bytes`` of one ``io`` file, or None when either is missing."""
    values: dict[str, int] = {}
    for line in text.splitlines():
        key, _, value = line.partition(':')
        if key in ('read_bytes', 'write_bytes') and value.strip().isdigit():
            values[key] = int(value.strip())

    if len(values) != 2:
        return None

    return values['read_bytes'] + values['write_bytes']


def read_drm_usage(proc_dir: Path, pid: int) -> tuple[dict[str, int], int]:
    """*pid*'s GPU engine busy time and video memory, from the ``fdinfo`` of the GPU devices it holds open.

    Returns ``({engine key: busy nanoseconds since the client opened}, vram bytes)``.
    Only files whose link points into ``/dev/dri/`` are read.  A client the
    process holds through several descriptors counts once.  A driver that
    writes no usage stats (and a process that is not this user's) yields
    ``({}, 0)``.
    """
    fd_dir = proc_dir / str(pid) / 'fd'
    try:
        fds = os.listdir(fd_dir)[:_MAX_FDS_CHECKED]
    except OSError:
        return {}, 0

    engines: dict[str, int] = {}
    vram = 0
    seen: set[tuple[str, str]] = set()
    for fd in fds:
        try:
            if not os.readlink(fd_dir / fd).startswith(_DRM_DEVICE_PREFIX):
                continue
            text = (proc_dir / str(pid) / 'fdinfo' / fd).read_text(encoding='utf-8', errors='ignore')
        except OSError:
            continue
        client, busy, memory = parse_drm_fdinfo(text)
        if client is None or client in seen:
            continue
        seen.add(client)
        vram += memory
        for engine, nanoseconds in busy.items():
            key = f'{client[0]}:{client[1]}:{engine}'
            engines[key] = engines.get(key, 0) + nanoseconds

    return engines, vram


def parse_drm_fdinfo(text: str) -> tuple[tuple[str, str] | None, dict[str, int], int]:
    """One DRM ``fdinfo`` file as ``((device, client id), {engine: busy ns}, vram bytes)``.

    The client is None when the file names no ``drm-client-id`` - no usage
    stats to read.  Video memory is ``drm-memory-vram`` (or ``drm-resident-vram``).
    """
    client_id = None
    device = ''
    busy: dict[str, int] = {}
    vram = 0
    for line in text.splitlines():
        key, _, value = line.partition(':')
        key = key.strip()
        value = value.strip()
        if key == 'drm-client-id':
            client_id = value
        elif key == 'drm-pdev':
            device = value
        elif key.startswith('drm-engine-') and not key.startswith('drm-engine-capacity-'):
            amount = value.split()[0] if value else ''
            if amount.isdigit():
                busy[key[len('drm-engine-'):]] = int(amount)
        elif key in ('drm-memory-vram', 'drm-resident-vram') and not vram:
            vram = _drm_bytes(value)

    return (None if client_id is None else (device, client_id)), busy, vram


def _drm_bytes(value: str) -> int:
    """A DRM memory figure (``123 KiB``) in bytes; 0 when it does not parse."""
    parts = value.split()
    if not parts or not parts[0].isdigit():
        return 0

    unit = parts[1] if len(parts) > 1 else ''
    return int(parts[0]) * _DRM_MEMORY_UNITS.get(unit, 0)


def _optional_int(fields: list[str], index: int) -> int | None:
    """Parse ``fields[index]`` to an int, or ``None`` when out of range or not numeric."""
    try:
        return int(fields[index])
    except (IndexError, ValueError):
        return None
