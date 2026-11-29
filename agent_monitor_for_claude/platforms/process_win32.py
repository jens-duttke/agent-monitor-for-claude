"""
Windows Process Backend
========================

Windows implementation of the process-introspection API; see
:mod:`agent_monitor_for_claude.process_probe` for the dispatch and for what
each function promises.  A single Toolhelp snapshot per scan answers, for every
session at once: is the process alive, is a tool currently executing
(meaningful child process), which application hosts it right now, and is it
driven through the CLI (a shell sits between the session process and its GUI
host).  Only process names, parent links, and start times are inspected by
the scan - never command lines or arguments.  :func:`process_details` reads one
process's command line, executable, working directory and thread count, and
only for the background process the user selected.

When the registry record carries the original process start time (``procStart``,
a 100 ns tick count - see ``ticks_match_epoch`` for the two zero points Claude
Code has used), it is compared against the live process: a mismatch means
Windows recycled the PID for an unrelated process and the registry entry is
stale, so the session is reported as not alive.
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes
import threading
import time
from datetime import datetime, timedelta
from types import MappingProxyType
from typing import Any, Iterable, Mapping

import psutil

from ..procinfo import ChildProcessStat, EntrypointWindow, ProcessDetails, ProcessInfo, SESSION_HELPER_WINDOW_SECONDS, child_processes, clip_arguments, program_names

__all__ = [
    'ENTRYPOINT_WINDOW_OWNERS', 'IGNORED_ANCESTOR_NAMES', 'TERMINAL_WINDOW_OWNERS',
    'ancestry', 'probe_all', 'process_details', 'process_names', 'process_stats', 'ticks_match_epoch', 'vmmem_present',
]

# Child processes that a Claude Code session always owns while idle; their
# presence must not be read as "a tool is running".
_IGNORED_CHILD_NAMES = frozenset({'conhost.exe'})

# WSL relay processes on the Windows side; their presence means the session's
# real work runs inside the WSL2 utility VM, which is surfaced only as the shared
# ``vmmem*`` process below.
_WSL_RELAY_NAMES = frozenset({'wsl.exe', 'wslhost.exe'})

# Editors that host a session in their own window.
_EDITOR_HOSTS = {
    'code.exe': 'VS Code',
    'code - insiders.exe': 'VS Code Insiders',
    'codium.exe': 'VSCodium',
    'cursor.exe': 'Cursor',
    'windsurf.exe': 'Windsurf',
    'devenv.exe': 'Visual Studio',
    'pycharm64.exe': 'PyCharm',
    'idea64.exe': 'IntelliJ IDEA',
    'webstorm64.exe': 'WebStorm',
    'phpstorm64.exe': 'PhpStorm',
    'rider64.exe': 'Rider',
    'clion64.exe': 'CLion',
    'goland64.exe': 'GoLand',
    'rubymine64.exe': 'RubyMine',
    'datagrip64.exe': 'DataGrip',
}

# Terminal emulators that host a session in their own window.
_TERMINAL_HOSTS = {
    'windowsterminal.exe': 'Windows Terminal',
    'wezterm-gui.exe': 'WezTerm',
    'alacritty.exe': 'Alacritty',
    'conemu64.exe': 'ConEmu',
    'conemu.exe': 'ConEmu',
    'hyper.exe': 'Hyper',
    'warp.exe': 'Warp',
    'tabby.exe': 'Tabby',
    'mintty.exe': 'Terminal',
}

# GUI hosts (editors and terminal emulators).
_GUI_HOSTS = {**_EDITOR_HOSTS, **_TERMINAL_HOSTS}

# Console hosts own the window of a classic console session (a child of the
# shell); a terminal emulator owns the window of a session handed to it through
# Windows' default-terminal mechanism, which leaves no process link back to the
# shell.  Either way the window is not on the session's process chain, so
# focusing it relies on matching the session title against these owners.
_CONSOLE_HOST_NAMES = frozenset({'conhost.exe', 'openconsole.exe'})
TERMINAL_WINDOW_OWNERS = frozenset(_TERMINAL_HOSTS) | _CONSOLE_HOST_NAMES

# Host windows of a session that runs inside a WSL distribution, by its registry
# entrypoint.  Such a session has no process on this side, so its window can only
# be found by its owner.  Claude Desktop's main window belongs to ``claude.exe``,
# which is also the native CLI's name - the CLI owns no window of its own, but its
# title keeps any other ``claude.exe`` window out.
ENTRYPOINT_WINDOW_OWNERS: Mapping[str, EntrypointWindow] = MappingProxyType({
    'claude-desktop': EntrypointWindow(owners=frozenset({'claude.exe'}), title='Claude'),
})

# Ancestors that own windows for the whole desktop, never for one session; the
# window search skips them so it never raises the shell instead of the editor.
IGNORED_ANCESTOR_NAMES = frozenset({'explorer.exe'})

# Shells; one appearing between the session process and its GUI host means
# the session is driven through the CLI rather than the editor extension.
_SHELL_HOSTS = {
    'pwsh.exe': 'PowerShell',
    'powershell.exe': 'PowerShell',
    'cmd.exe': 'Command Prompt',
    'bash.exe': 'Git Bash',
}

_MAX_ANCESTOR_DEPTH = 15

# Registry ``procStart`` units: 100 ns ticks, and the seconds between the
# Windows FILETIME zero point (1601-01-01 UTC) and the Unix epoch.
_TICKS_PER_SECOND = 10_000_000
_FILETIME_UNIX_OFFSET_SECONDS = 11_644_473_600


def probe_all(requests: Iterable[tuple[int, int | None]], helper_commands: frozenset[str] = frozenset()) -> dict[int, ProcessInfo]:
    """Probe many sessions from one process-table scan.

    Parameters
    ----------
    requests : iterable of (pid, proc_start_ticks)
        Process IDs from the session registry, each with the recorded process
        start time (the registry's ``procStart``, read by
        :func:`ticks_match_epoch`) or ``None``.
    helper_commands : frozenset of str
        The program names of the servers the installed plugins configure
        (``plugin_servers.server_commands``): a direct child running one is a
        session-lifetime helper, not a tool, whenever it started.

    Returns
    -------
    dict[int, ProcessInfo]
        One entry per requested PID.  A process table that cannot be read raises
        ``OSError``: read as empty, every session would be ended, and the
        deletion guard would delete a running one.
    """
    table = _scan_processes(strict=True)

    children_index: dict[int, list[int]] = {}
    for pid, (ppid, _name) in table.items():
        children_index.setdefault(ppid, []).append(pid)

    # Start times are queried lazily and only for session processes and their
    # ancestors - fetching them for the whole table would need an expensive
    # OpenProcess per running process.
    create_time_cache: dict[int, float | None] = {}

    result: dict[int, ProcessInfo] = {}
    for pid, proc_start_ticks in requests:
        entry = table.get(pid)

        if entry is None:
            result[pid] = ProcessInfo(alive=False, tool_running=False)
            continue

        create_time = _create_time(pid, create_time_cache)
        if create_time is None:
            result[pid] = ProcessInfo(alive=False, tool_running=False)
            continue

        if proc_start_ticks and not ticks_match_epoch(proc_start_ticks, create_time):
            result[pid] = ProcessInfo(alive=False, tool_running=False)
            continue

        ancestor_names = [name for _pid, name in _ancestors(pid, table, create_time_cache)]
        host, via_cli = _classify_ancestry(ancestor_names)
        children = _meaningful_children(pid, table, children_index, create_time_cache, helper_commands)
        parent_of = {child_pid: table[child_pid][0] for child_pid, _name in children}
        parent_of.update(_listed_ancestry(children, table, pid))
        result[pid] = ProcessInfo(
            alive=True,
            tool_running=bool(children),
            host=host,
            via_cli=via_cli,
            child_count=len(children),
            children=child_processes(pid, children, parent_of, create_time_cache),
        )

    return result


def ancestry(pid: int) -> list[tuple[int, str]]:
    """Return the live ancestor chain of *pid* as ``(pid, name_lower)``, nearest first."""
    table = _scan_processes()
    create_time_cache: dict[int, float | None] = {}
    return _ancestors(pid, table, create_time_cache)


def process_names() -> dict[int, str]:
    """Return ``{pid: lowercased executable name}`` for every running process."""
    return {pid: name for pid, (_ppid, name) in _scan_processes().items()}


def vmmem_present() -> bool:
    """Return whether a ``vmmem*`` process (the shared WSL2 utility VM) is currently running.

    One ``_scan_processes()`` pass, reused by ``wsl.py`` as the cheap gate
    before it ever invokes ``wsl.exe``: no VM running means no distro can be
    running either, so WSL discovery costs nothing beyond this scan while WSL
    is unused.
    """
    table = _scan_processes()
    return any(name.startswith('vmmem') for _pid, (_ppid, name) in table.items())


def process_stats(pid: int, proc_start_ticks: int | None = None, helper_commands: frozenset[str] = frozenset()) -> list[ChildProcessStat]:
    """Return live CPU / memory / uptime for a session's descendant processes.

    The descendant set is exactly the one the badge count is built from
    (``_meaningful_children``), so the panel lists precisely the processes the
    badge counts.  CPU is sampled non-blocking (the delta since the previous
    call on the same process), so the first reading of a freshly seen process
    is ``None`` - a real percentage arrives on the next call a second later.
    CPU is the raw per-process figure where 100% is one fully-used core (and a
    multi-threaded process can exceed 100%), so a busy process reads as busy
    instead of being divided down to a few percent on a many-core machine.

    Each descendant is listed and sampled individually, so a worker child's CPU
    shows on its own row rather than being rolled into the parent (psutil's
    per-process figure excludes children).  A process running inside a WSL2
    distribution is not a Windows child at all - it lives in the WSL utility VM.
    When the session uses WSL, that VM's own usage (``vmmem*``) is appended as a
    trailing ``'wsl_vm'`` row so the otherwise-idle relay processes are put in
    context; the figure is machine-wide (shared across all WSL distributions and
    sessions), which the UI labels.

    Parameters
    ----------
    pid : int
        The session process id from the registry.
    proc_start_ticks : int or None
        The registry's ``procStart`` (read by :func:`ticks_match_epoch`); when given, a
        mismatch means Windows recycled the PID and an empty list is returned.

    Returns
    -------
    list[ChildProcessStat]
        One entry per descendant process, ordered by name then pid so the rows
        stay put across refreshes.  Empty when the session process is gone or
        stale.
    """
    table = _scan_processes()
    create_time_cache: dict[int, float | None] = {}
    children = _session_children(pid, proc_start_ticks, table, create_time_cache, helper_commands)
    if children is None:
        return []

    now = time.time()
    stats: list[ChildProcessStat] = []
    live_pids: set[int] = set()
    for child_pid, name in children:
        live_pids.add(child_pid)
        child_start = create_time_cache.get(child_pid)
        cpu, rss = _sample_process(child_pid, child_start)
        uptime = None if child_start is None else max(0.0, now - child_start)
        stats.append(ChildProcessStat(pid=child_pid, name=name, cpu_percent=cpu, rss_bytes=rss, uptime_seconds=uptime))

    stats.sort(key=lambda stat: (stat.name, stat.pid))

    # A WSL session's real work runs inside the WSL2 utility VM, not as a Windows
    # child, so the relay processes above read as idle.  Append the VM's own
    # usage as context - computed before pruning so its handle is not evicted.
    vm_stat = _wsl_vm_stat(children, table, create_time_cache, live_pids)
    _prune_sample_cache(live_pids)
    if vm_stat is not None:
        stats.append(vm_stat)

    return stats


def process_details(pid: int, proc_start_ticks: int | None, child_pid: int, helper_commands: frozenset[str] = frozenset()) -> ProcessDetails | None:
    """Return how one of a session's background processes was started, from where and when.

    Only a process the session's own process panel lists is read - the same
    descendant set ``process_stats`` reports - so no other process on the
    system can be asked for.  Each field degrades to ``None`` on its own when
    Windows denies it (a process running elevated or as another user).

    Parameters
    ----------
    pid : int
        The session process id from the registry.
    proc_start_ticks : int or None
        The recorded process start time; a mismatch means a recycled PID.
    child_pid : int
        The background process asked about.

    Returns
    -------
    ProcessDetails or None
        None when the session is gone or stale, or *child_pid* is not one of its listed processes.
    """
    table = _scan_processes()
    create_time_cache: dict[int, float | None] = {}
    children = _session_children(pid, proc_start_ticks, table, create_time_cache, helper_commands)
    if children is None or child_pid not in {child for child, _name in children}:
        return None

    try:
        proc = psutil.Process(child_pid)
    except psutil.Error:
        return None

    # The handle must be the process the scan listed, not one that took over its PID since.
    listed_start = create_time_cache.get(child_pid)
    started_at = _psutil_value(proc.create_time)
    if listed_start is not None and started_at is not None and abs(started_at - listed_start) > 1.0:
        return None

    arguments = _psutil_value(proc.cmdline)
    command_line, clipped = (None, False) if not arguments else clip_arguments([str(argument) for argument in arguments])

    return ProcessDetails(
        pid=child_pid, command_line=command_line, executable=_psutil_value(proc.exe) or None, cwd=_psutil_value(proc.cwd) or None,
        started_at=started_at, threads=_psutil_value(proc.num_threads), command_line_clipped=clipped,
    )


def _psutil_value(getter: Any) -> Any:
    """Call one psutil accessor, or None when the process is gone or the value denied."""
    try:
        return getter()
    except (psutil.Error, OSError):
        return None


def _session_children(
    pid: int, proc_start_ticks: int | None, table: dict[int, tuple[int, str]], create_time_cache: dict[int, float | None],
    helper_commands: frozenset[str] = frozenset(),
) -> list[tuple[int, str]] | None:
    """The session's counted descendants, or None when its process is gone or its PID was recycled."""
    if table.get(pid) is None:
        return None

    create_time = _create_time(pid, create_time_cache)
    if create_time is None:
        return None

    if proc_start_ticks and not ticks_match_epoch(proc_start_ticks, create_time):
        return None

    children_index: dict[int, list[int]] = {}
    for child_pid, (ppid, _name) in table.items():
        children_index.setdefault(ppid, []).append(child_pid)

    return _meaningful_children(pid, table, children_index, create_time_cache, helper_commands)


# Live psutil handles kept between calls so cpu_percent() can report the delta
# since the previous sample.  Keyed by pid and validated against the process
# start time, so a recycled PID never inherits the old handle's baseline.
_sample_lock = threading.Lock()
_sample_cache: dict[int, tuple[float, Any]] = {}


def _sample_process(pid: int, create_time: float | None) -> tuple[float | None, int | None]:
    """Return ``(cpu_percent, rss_bytes)`` for one process.

    ``cpu_percent`` is the raw per-process figure (100% is one fully-used core)
    and is ``None`` on the first sample of a newly seen process (the baseline
    call), then a real percentage once a prior sample exists.  A vanished or
    inaccessible process yields ``(None, None)``.
    """
    with _sample_lock:
        cached = _sample_cache.get(pid)
        fresh = cached is None or (create_time is not None and abs(cached[0] - create_time) > 1.0)
        if fresh:
            try:
                proc = psutil.Process(pid)
            except psutil.Error:
                _sample_cache.pop(pid, None)
                return None, None
            _sample_cache[pid] = (create_time if create_time is not None else 0.0, proc)
        proc = _sample_cache[pid][1]

    try:
        raw_cpu = proc.cpu_percent(interval=None)
        rss = int(proc.memory_info().rss)
    except psutil.Error:
        with _sample_lock:
            _sample_cache.pop(pid, None)
        return None, None

    cpu = None if fresh else raw_cpu
    return cpu, rss


def _prune_sample_cache(live_pids: set[int]) -> None:
    """Drop cached handles for processes no longer in the current descendant set."""
    with _sample_lock:
        for pid in list(_sample_cache):
            if pid not in live_pids:
                _sample_cache.pop(pid, None)


def _wsl_vm_stat(
    children: list[tuple[int, str]],
    table: dict[int, tuple[int, str]],
    create_time_cache: dict[int, float | None],
    live_pids: set[int],
) -> ChildProcessStat | None:
    """Return the WSL2 utility VM's usage when the session uses WSL, else None.

    The VM (``vmmem*``) is not a child of the session and is shared across every
    WSL distribution and session, so it is returned as a ``'wsl_vm'`` context row
    with no uptime, never as a per-session process.  Its pid is added to
    *live_pids* so the CPU-sample cache keeps its handle across calls.
    """
    if not any(name in _WSL_RELAY_NAMES for _pid, name in children):
        return None

    vm_pid = _find_wsl_vm(table)
    if vm_pid is None:
        return None

    live_pids.add(vm_pid)
    vm_start = _create_time(vm_pid, create_time_cache)
    cpu, rss = _sample_process(vm_pid, vm_start)
    return ChildProcessStat(pid=vm_pid, name=table[vm_pid][1], cpu_percent=cpu, rss_bytes=rss, uptime_seconds=None, kind='wsl_vm')


def _find_wsl_vm(table: dict[int, tuple[int, str]]) -> int | None:
    """Return the pid of the WSL2 utility VM process, or None if not unambiguous.

    Prefers a ``vmmem`` process whose name names WSL (``vmmemWSL``); falls back to
    a lone ``vmmem*`` process.  When several unrelated VMs run and none clearly
    belongs to WSL, returns None rather than guessing (a wrong VM would mislead).
    """
    candidates = [(pid, name) for pid, (_ppid, name) in table.items() if name.startswith('vmmem')]
    if not candidates:
        return None

    for pid, name in candidates:
        if 'wsl' in name:
            return pid

    if len(candidates) == 1:
        return candidates[0][0]

    return None


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ('dwSize', ctypes.wintypes.DWORD),
        ('cntUsage', ctypes.wintypes.DWORD),
        ('th32ProcessID', ctypes.wintypes.DWORD),
        ('th32DefaultHeapID', ctypes.c_size_t),
        ('th32ModuleID', ctypes.wintypes.DWORD),
        ('cntThreads', ctypes.wintypes.DWORD),
        ('th32ParentProcessID', ctypes.wintypes.DWORD),
        ('pcPriClassBase', ctypes.c_long),
        ('dwFlags', ctypes.wintypes.DWORD),
        ('szExeFile', ctypes.c_wchar * 260),
    ]


_TH32CS_SNAPPROCESS = 0x00000002
_INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

# A private kernel32 handle with explicit prototypes.  Without a HANDLE restype
# the snapshot would marshal through the default c_int, truncating a 64-bit
# handle and letting a failed call slip past the _INVALID_HANDLE_VALUE guard.
_kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)

_kernel32.CreateToolhelp32Snapshot.argtypes = [ctypes.wintypes.DWORD, ctypes.wintypes.DWORD]
_kernel32.CreateToolhelp32Snapshot.restype = ctypes.wintypes.HANDLE

_kernel32.Process32FirstW.argtypes = [ctypes.wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
_kernel32.Process32FirstW.restype = ctypes.wintypes.BOOL

_kernel32.Process32NextW.argtypes = [ctypes.wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
_kernel32.Process32NextW.restype = ctypes.wintypes.BOOL

_kernel32.CloseHandle.argtypes = [ctypes.wintypes.HANDLE]
_kernel32.CloseHandle.restype = ctypes.wintypes.BOOL


def _scan_processes(strict: bool = False) -> dict[int, tuple[int, str]]:
    """Return the current process table as ``pid -> (ppid, name_lower)``.

    Uses one Toolhelp snapshot (a single kernel call) instead of opening a
    handle per process - enumerating names via per-process handles takes
    seconds under antivirus scrutiny, the snapshot takes milliseconds.  A
    snapshot that fails is an empty table, or with *strict* an ``OSError`` -
    for the liveness probe, where an empty table would end every session.
    """
    snapshot = _kernel32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
    if snapshot == _INVALID_HANDLE_VALUE or not snapshot:
        if strict:
            raise OSError(ctypes.get_last_error(), 'The process table could not be read.')
        return {}

    table: dict[int, tuple[int, str]] = {}
    try:
        entry = _PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)

        if _kernel32.Process32FirstW(snapshot, ctypes.byref(entry)):
            while True:
                table[int(entry.th32ProcessID)] = (int(entry.th32ParentProcessID), entry.szExeFile.lower())
                if not _kernel32.Process32NextW(snapshot, ctypes.byref(entry)):
                    break
    finally:
        _kernel32.CloseHandle(snapshot)

    return table


def _create_time(pid: int, cache: dict[int, float | None]) -> float | None:
    """Return a process start time (epoch seconds), cached per scan."""
    if pid not in cache:
        try:
            cache[pid] = psutil.Process(pid).create_time()
        except psutil.Error:
            cache[pid] = None

    return cache[pid]


def _ancestors(pid: int, table: dict[int, tuple[int, str]], create_time_cache: dict[int, float | None]) -> list[tuple[int, str]]:
    """Return ancestors as ``(pid, name_lower)``, nearest first, guarding against PID reuse.

    A parent whose start time is later than its child's cannot be the real
    parent (Windows recycled the PID), so the walk stops there.  Unknown start
    times leave the link accepted - the guard is a heuristic.
    """
    ancestors: list[tuple[int, str]] = []
    visited = {pid}
    current = pid

    for _ in range(_MAX_ANCESTOR_DEPTH):
        entry = table.get(current)
        if entry is None:
            break

        parent_pid = entry[0]
        parent = table.get(parent_pid)
        if parent is None or parent_pid in visited:
            break

        parent_start = _create_time(parent_pid, create_time_cache)
        child_start = _create_time(current, create_time_cache)
        if parent_start is not None and child_start is not None and parent_start > child_start + 1.0:
            break

        ancestors.append((parent_pid, parent[1]))
        visited.add(parent_pid)
        current = parent_pid

    return ancestors


def _classify_ancestry(ancestor_names: list[str]) -> tuple[str | None, bool]:
    """Derive (host, via_cli) from ancestor names ordered nearest first.

    The first GUI host on the chain labels where the session runs right now;
    a shell encountered before it means the session is driven through the CLI.
    Without any GUI host, the nearest shell itself is the host.
    """
    first_shell: str | None = None

    for name in ancestor_names:
        if name in _GUI_HOSTS:
            return _GUI_HOSTS[name], first_shell is not None
        if first_shell is None and name in _SHELL_HOSTS:
            first_shell = _SHELL_HOSTS[name]

    if first_shell is not None:
        return first_shell, True

    return None, False


def _listed_ancestry(children: list[tuple[int, str]], table: dict[int, tuple[int, str]], session_pid: int) -> dict[int, int]:
    """The parent links between the session and its listed descendants, for the processes the walk skipped (a console host)."""
    links: dict[int, int] = {}
    for child_pid, _name in children:
        current = table[child_pid][0]
        for _ in range(32):
            if current == session_pid or current in links or current not in table:
                break
            links[current] = table[current][0]
            current = table[current][0]

    return links


def _meaningful_children(
    pid: int,
    table: dict[int, tuple[int, str]],
    children_index: dict[int, list[int]],
    create_time_cache: dict[int, float | None],
    helper_commands: frozenset[str] = frozenset(),
) -> list[tuple[int, str]]:
    """Return the genuine process tree below *pid* as ``(pid, name)``, excluding the console host.

    Every parent -> child link is validated against PID reuse, exactly like the
    ancestor walk: a real child cannot have started before its parent.  This is
    essential because Windows does not reparent orphaned processes - when a
    parent exits, its children keep the dead parent's PID, and once that PID is
    recycled for the session process, every unrelated orphan (system services
    started at boot, and their whole subtree) would otherwise be counted as a
    child.  A link is accepted only when both start times are known and the
    child is not older than the parent, so those bogus links are pruned before
    the walk can descend into the system process tree.

    Descendants that started together with the session itself are session-
    lifetime helpers (stdio MCP servers, watchers) rather than tool executions,
    and are skipped - see ``SESSION_HELPER_WINDOW_SECONDS``.  So is a direct
    child running one of the *helper_commands* - a language or MCP server a
    plugin configures, which Claude Code starts on first use and keeps for the
    session - whenever it started, and everything below a helper.
    """
    children: list[tuple[int, str]] = []
    visited = {pid}
    session_start = _create_time(pid, create_time_cache)
    pending: list[tuple[int, int, bool]] = [(pid, child_pid, False) for child_pid in children_index.get(pid, [])]

    while pending:
        parent_pid, child_pid, under_helper = pending.pop()
        if child_pid in visited:
            continue
        if not _is_child_link_real(parent_pid, child_pid, create_time_cache):
            continue
        visited.add(child_pid)

        entry = table.get(child_pid)
        if entry is None:
            continue
        helper = (under_helper or _is_session_helper(child_pid, session_start, create_time_cache)
                  or (parent_pid == pid and _runs_helper_command(child_pid, helper_commands, create_time_cache.get(child_pid))))
        if entry[1] not in _IGNORED_CHILD_NAMES and not helper:
            children.append((child_pid, entry[1]))

        pending.extend((child_pid, grandchild, helper) for grandchild in children_index.get(child_pid, []))

    return children


def _runs_helper_command(pid: int, helper_commands: frozenset[str], started: float | None = None) -> bool:
    """Whether *pid*'s program, as its command line names it, is one of *helper_commands* (lowercased stems).

    The names are the executable and, for a script interpreter, the script it
    runs (``procinfo.program_names``).  They are remembered per process (pid
    and start time), so the command line is read once per child, not per poll.
    """
    if not helper_commands:
        return False
    key = (pid, started)
    names = _programs.get(key)
    if names is None:
        names = program_names(_command_line(pid))
        if len(_programs) >= _MAX_PROGRAMS:
            _programs.pop(next(iter(_programs)))
        _programs[key] = names

    return any(name in helper_commands for name in names)


# (pid, start time) -> the names a child's command line runs its program under.
_programs: dict[tuple[int, float | None], tuple[str, ...]] = {}
_MAX_PROGRAMS = 512


def _command_line(pid: int) -> list[str]:
    """*pid*'s command line, or an empty list when the system would not tell."""
    try:
        return psutil.Process(pid).cmdline()
    except (psutil.Error, OSError):
        return []


def _is_session_helper(child_pid: int, session_start: float | None, create_time_cache: dict[int, float | None]) -> bool:
    """Return True if *child_pid* started together with the session process.

    Such a child is a session-lifetime helper (an stdio MCP server, a watcher),
    not a tool execution.  An unknown start time on either side leaves the child
    counted - the guard only suppresses a child provably started with the
    session, never one whose timing cannot be verified.
    """
    if session_start is None:
        return False

    child_start = _create_time(child_pid, create_time_cache)
    if child_start is None:
        return False

    return child_start <= session_start + SESSION_HELPER_WINDOW_SECONDS


def _is_child_link_real(parent_pid: int, child_pid: int, create_time_cache: dict[int, float | None]) -> bool:
    """Return True if *child_pid* can genuinely be a child of *parent_pid*.

    Guards against PID reuse via start times: a real child starts at or after
    its parent.  Both times must be known - an unverifiable link is rejected,
    since the only descendant links we cannot query belong to protected system
    processes that are never real children of a Claude Code session.
    """
    parent_start = _create_time(parent_pid, create_time_cache)
    child_start = _create_time(child_pid, create_time_cache)
    if parent_start is None or child_start is None:
        return False

    return child_start >= parent_start - 1.0


def ticks_match_epoch(ticks: int, epoch_seconds: float, tolerance_seconds: float = 10.0) -> bool:
    """Compare a registry ``procStart`` tick count against a Unix timestamp.

    ``procStart`` is a 100 ns tick count, but its zero point depends on the
    Claude Code version that wrote it: current versions record a Windows
    FILETIME (since 1601-01-01 UTC), earlier ones recorded .NET ticks of the
    local wall clock (since year 1).  Both readings are tried and either one
    within *tolerance_seconds* of the live process start counts as a match.
    Accepting either cannot weaken the recycled-PID guard: the two zero points
    lie about 1600 years apart, so one value can never satisfy both.  A
    corrupted value can push a reading past the representable date range, so
    each conversion degrades to a mismatch (the session is then reported as not
    alive) instead of crashing the snapshot.
    """
    if _filetime_matches(ticks, epoch_seconds, tolerance_seconds):
        return True

    try:
        recorded = datetime(1, 1, 1) + timedelta(microseconds=ticks / 10)
        actual = datetime.fromtimestamp(epoch_seconds)
    except (OverflowError, OSError, ValueError):
        return False

    return abs((recorded - actual).total_seconds()) <= tolerance_seconds


def _filetime_matches(ticks: int, epoch_seconds: float, tolerance_seconds: float) -> bool:
    """Return True if *ticks* read as a Windows FILETIME matches *epoch_seconds*."""
    try:
        recorded = ticks / _TICKS_PER_SECOND - _FILETIME_UNIX_OFFSET_SECONDS
    except OverflowError:
        return False

    return abs(recorded - epoch_seconds) <= tolerance_seconds
