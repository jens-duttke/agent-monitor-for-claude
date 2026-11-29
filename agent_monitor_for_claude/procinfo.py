"""
Process Introspection Types
============================

The platform-neutral result types the process probe returns, plus the one
timing constant every backend shares.  They live here rather than in
:mod:`agent_monitor_for_claude.process_probe` so that both the per-platform
backends under ``platforms/`` and the WSL probe can import them without
importing the dispatcher that imports *them*.

Nothing in this module touches the operating system - it is data shapes only.
"""
from __future__ import annotations

import ntpath
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

__all__ = [
    'ChildProcess', 'ChildProcessStat', 'EntrypointWindow', 'ProcessCounters', 'ProcessDetails', 'ProcessInfo', 'SESSION_HELPER_WINDOW_SECONDS',
    'UsageCounters', 'busiest_engine', 'child_processes', 'clip_arguments', 'program_names', 'session_tree',
]

# Background processes listed per session; past this many the rest still count.
_MAX_CHILD_PROCESSES = 200
# How far up the tree a listed process looks for the nearest listed ancestor.
_MAX_PARENT_HOPS = 32
# The most of a command line passed on; a longer one is cut after the last whole argument that fits.
_MAX_COMMAND_LINE_CHARS = 16_000
# The most processes one session's tree counts for its resource usage; a runaway fork loop stops there.
_MAX_TREE_PROCESSES = 5_000
# A child whose start time lies this far before its parent's is no real child (a recycled pid).
_START_TOLERANCE_SECONDS = 1.0

# A child that starts together with the session process is a session-lifetime
# helper (a stdio MCP server, a file watcher), not a tool execution: a tool
# child is spawned later, when the tool actually runs.  Descendants that start
# within this window of the session's own start are therefore not counted as
# running tools - otherwise a configured stdio MCP server (node/python/docker,
# common) would make every session read as busy and hide "needs you" prompts
# for its entire lifetime.  The window only affects the first seconds of a
# session's life; a tool run later reads normally, and the transcript-based
# classification still reports a just-started turn as working regardless.
SESSION_HELPER_WINDOW_SECONDS = 10.0

# Programs that run a script named by a later argument, so the script names the program.
_INTERPRETERS = frozenset({'python', 'pythonw', 'py', 'node', 'nodejs', 'bun', 'deno', 'ruby', 'perl', 'php', 'java', 'npx', 'uvx', 'pipx'})
# python3, python3.12, node22 and the like.
_VERSIONED_INTERPRETER = re.compile(r'(?:python|pythonw|node)[0-9][0-9.]*')


@dataclass(frozen=True)
class ChildProcess:
    """One background process of a session: its pid, its name, and the nearest listed process above it (0: the session itself).

    ``started_at`` is when it started (POSIX seconds), or None when the probe
    could not tell - what lets the status tell a process the pending tool call
    started from one an earlier call left running.
    """

    pid: int
    parent: int
    name: str
    started_at: float | None = None


@dataclass(frozen=True)
class EntrypointWindow:
    """Which host windows can belong to a session of one entrypoint when no process chain leads to them.

    ``owners`` are the lowercased process names that may own the window.  ``title``,
    when set, must equal the window title exactly (case-insensitively) - it is what
    tells an application's main window apart from another program of the same
    name.  ``match_project`` prefers, among the matching windows, one whose title
    names the session's project, the way a multi-window editor is picked.
    """

    owners: frozenset[str]
    title: str | None = None
    match_project: bool = False


@dataclass(frozen=True)
class ProcessInfo:
    """Result of probing a session's process."""

    alive: bool
    tool_running: bool
    host: str | None = None
    via_cli: bool = False
    child_count: int = 0
    children: tuple[ChildProcess, ...] = ()


def child_processes(
    session_pid: int, descendants: list[tuple[int, str]], parent_of: dict[int, int], started_at: Mapping[int, float | None] | None = None,
) -> tuple[ChildProcess, ...]:
    """The session's counted descendants as a tree: each under the nearest of them above it, else under the session.

    *descendants* is the walk's ``(pid, name)`` list and *parent_of* each
    process's parent pid from the same table.  A process whose parent is not
    listed - a console host, a helper started with the session - hangs off the
    first listed process further up, so the tree keeps its shape.  *started_at*
    gives each pid's start time (POSIX seconds) where the probe knows it.
    """
    started = started_at or {}
    listed = {pid for pid, _name in descendants}
    result: list[ChildProcess] = []
    for pid, name in descendants[:_MAX_CHILD_PROCESSES]:
        parent = parent_of.get(pid, session_pid)
        for _ in range(_MAX_PARENT_HOPS):
            if parent in listed or parent == session_pid or parent not in parent_of:
                break
            parent = parent_of[parent]
        result.append(ChildProcess(pid, parent if parent in listed else 0, name, started.get(pid)))

    return tuple(sorted(result, key=lambda child: child.pid))


@dataclass(frozen=True)
class ChildProcessStat:
    """Live resource usage of one process shown in the process panel.

    ``kind`` is ``'process'`` for a real descendant process, or ``'wsl_vm'`` for
    the shared WSL2 utility VM appended as context (see
    ``platforms.process_win32.process_stats``); a VM row's figures are
    machine-wide, not this session's, so the UI labels it.
    """

    pid: int
    name: str
    cpu_percent: float | None
    rss_bytes: int | None
    uptime_seconds: float | None
    kind: str = 'process'


@dataclass(frozen=True)
class ProcessCounters:
    """One process's cumulative resource counters at one moment, as the usage meter reads them.

    ``cpu_seconds`` is the processor time used since the process started (user
    plus kernel), ``io_bytes`` the bytes it read and wrote since then - on
    Windows every transfer (files, pipes, devices), on Linux what reached the
    storage layer.  ``memory_bytes`` is the memory it holds right now: the
    private working set on Windows (the Task Manager's figure), the resident
    set on Linux.  Any figure the system would not tell is ``None``.
    ``started_at`` (POSIX seconds, or a tick count where only that is known)
    tells a recycled pid from the process sampled before.
    """

    ppid: int
    name: str
    started_at: float | None
    cpu_seconds: float | None
    memory_bytes: int | None
    io_bytes: int | None


@dataclass(frozen=True)
class UsageCounters:
    """One reading of everything the usage meter turns into rates, for one process table.

    ``processes`` holds every process the reading covers: the whole system when
    ``complete``, else only the sessions' own trees (a WSL distro, read over its
    share).  ``sessions`` maps each live session pid to the pids of its tree,
    the session first.  ``gpu`` holds each process's utilization per GPU engine
    (percent of that engine) and ``gpu_memory`` its dedicated GPU memory; ``gpu``
    is ``None`` where the system offers no per-process GPU figures.
    ``system_gpu`` is the busiest GPU engine's utilization machine-wide, or
    ``None`` when unknown.  ``io_kind`` says what ``io_bytes`` counts: ``'io'``
    (every transfer) or ``'disk'`` (storage only).  ``orphan_roots`` are the
    roots of process trees whose starter is gone - a shell a cancelled tool
    call left running, say - which no session's tree reaches any more.  ``at``
    is a monotonic clock reading.
    """

    at: float
    processes: Mapping[int, ProcessCounters]
    sessions: Mapping[int, tuple[int, ...]]
    gpu: Mapping[int, Mapping[str, float]] | None = None
    gpu_memory: Mapping[int, int] | None = None
    system_gpu: float | None = None
    io_kind: str = 'io'
    complete: bool = True
    orphan_roots: tuple[int, ...] = ()


def busiest_engine(engines_by_pid: Mapping[int, Mapping[str, float]], pids: Iterable[int] | None = None) -> float:
    """The utilization of the busiest GPU engine over *pids* (all when None): each engine's share summed over the processes.

    That is how the Task Manager reads a GPU's load - an engine is one queue of
    the GPU, so two processes on the same engine add up, and the busiest engine
    is the GPU's figure.
    """
    totals: dict[str, float] = {}
    for pid in (engines_by_pid if pids is None else pids):
        for engine, value in (engines_by_pid.get(pid) or {}).items():
            totals[engine] = totals.get(engine, 0.0) + value

    return max(totals.values(), default=0.0)


def session_tree(pid: int, processes: Mapping[int, ProcessCounters], strict_links: bool) -> tuple[int, ...]:
    """Return *pid* and every live process below it, the session first.

    Every process counts, helpers and console hosts included: the tree is what
    the session costs the machine, not what it is running as a tool.  A link
    whose child started before its parent is a recycled pid and is not
    followed.  With *strict_links* (Windows, which never reparents an orphan)
    a link whose start times are not both known is not followed either; Linux
    reparents orphans, so there an unknown start time keeps the link.
    """
    if pid not in processes:
        return ()

    children: dict[int, list[int]] = {}
    for child_pid, counters in processes.items():
        if child_pid != counters.ppid:
            children.setdefault(counters.ppid, []).append(child_pid)

    tree = [pid]
    visited = {pid}
    pending = list(children.get(pid, []))
    while pending and len(tree) < _MAX_TREE_PROCESSES:
        child_pid = pending.pop()
        if child_pid in visited:
            continue
        if not _is_real_child(processes[processes[child_pid].ppid], processes[child_pid], strict_links):
            continue
        visited.add(child_pid)
        tree.append(child_pid)
        pending.extend(children.get(child_pid, []))

    return tuple(tree)


def _is_real_child(parent: ProcessCounters, child: ProcessCounters, strict_links: bool) -> bool:
    """Whether *child* can really be *parent*'s child: it did not start before it."""
    if parent.started_at is None or child.started_at is None:
        return not strict_links

    return child.started_at >= parent.started_at - _START_TOLERANCE_SECONDS


@dataclass(frozen=True)
class ProcessDetails:
    """What one background process is: how it was started, from where, and when.

    Every field but ``pid`` is ``None`` when the system would not tell - an
    access denied, a process gone meanwhile, or a ``/proc`` share that cannot
    resolve its links.  ``command_line_clipped`` says that arguments past
    ``_MAX_COMMAND_LINE_CHARS`` were left out.
    """

    pid: int
    command_line: tuple[str, ...] | None
    executable: str | None
    cwd: str | None
    started_at: float | None
    threads: int | None
    command_line_clipped: bool = False


def program_names(arguments: list[str]) -> tuple[str, ...]:
    """The lowercased stems (no directory, no extension) a command line runs a program under.

    That is the executable, and when it is a script interpreter
    (:data:`_INTERPRETERS`) also the first argument that is no option - the
    script it runs.  A plugin's server is often started that way (pipx runs
    ``pyright-langserver`` through its venv's ``python``, npm installs a
    ``node`` script), so its configured command names the script, not the
    executable.  An empty command line has no name.
    """
    if not arguments or not arguments[0]:
        return ()

    executable = _stem(arguments[0])
    if not _is_interpreter(executable):
        return (executable,)

    for argument in arguments[1:]:
        if argument and not argument.startswith('-'):
            return executable, _stem(argument)

    return (executable,)


def _stem(path: str) -> str:
    """A path's last segment without its extension, lowercased; either slash separates."""
    return ntpath.splitext(ntpath.basename(path))[0].lower()


def _is_interpreter(name: str) -> bool:
    """Whether *name* is a script interpreter, versioned spellings (``python3.12``) included."""
    return name in _INTERPRETERS or _VERSIONED_INTERPRETER.fullmatch(name) is not None


def clip_arguments(arguments: list[str]) -> tuple[tuple[str, ...], bool]:
    """The arguments that fit in ``_MAX_COMMAND_LINE_CHARS``, whole ones only, and whether any were left out."""
    kept: list[str] = []
    used = 0
    for argument in arguments:
        used += len(argument) + 1
        if used > _MAX_COMMAND_LINE_CHARS:
            return tuple(kept), True
        kept.append(argument)

    return tuple(kept), False
