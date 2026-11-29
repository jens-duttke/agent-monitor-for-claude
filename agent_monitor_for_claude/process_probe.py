"""
Process Probe
=============

Isolates the process-introspection side effects and selects the backend for
the running system: :mod:`agent_monitor_for_claude.platforms.process_win32`
reads the Windows process table, :mod:`~agent_monitor_for_claude.platforms.process_linux`
reads ``/proc``.  Both answer the same questions and return the same shapes, so
nothing above this module branches on the operating system.

A single scan of the process table per snapshot answers, for every session at
once: is the process alive, is a tool currently executing (meaningful child
process), which application hosts it right now, and is it driven through the
CLI (a shell sits between the session process and its GUI host).  Working from
one scan keeps the result current on every poll and avoids per-PID process
walks.  Only process names, parent links, and start times are inspected -
never command lines or arguments.

``process_stats`` is a separate, on-demand path: it reports live CPU, memory
(RSS), and uptime for one session's descendant processes, and is used only
while the user has the process panel open.  It inspects a handful of processes
rather than the whole table, which is why it stays out of the per-second
snapshot scan above.  It still reads no command line or argument.

``usage_counters`` is the resource-usage path: one reading of every
process's processor time, memory and transfer counters, the GPU's
per-process engine load, and each live session's whole process tree.  The
usage meter (:mod:`agent_monitor_for_claude.resource_usage`) turns two
readings into rates.  It reads no command line either; ``process_origin``
reads the working directory and command line of one process, and only for the
root of an orphaned tree the usage view lists.

``process_details`` is the one path that does: for the single background
process the user selected, it reports its command line, executable, working
directory, start time and thread count - and only for a process the session's
own panel lists, so no other process on the system can be asked for.

Both backends validate the session registry's recorded process start time
(``procStart``) against the live process: a mismatch means the system recycled
the PID for an unrelated process and the registry entry is stale, so the
session is reported as not alive.  What that field *contains* differs per
system - a 100 ns tick count on Windows, clock ticks since boot on Linux - and
each backend reads it its own way.
"""
from __future__ import annotations

import sys

from .procinfo import ChildProcessStat, EntrypointWindow, ProcessDetails, ProcessInfo, SESSION_HELPER_WINDOW_SECONDS, UsageCounters

if sys.platform == 'win32':
    from .platforms.process_win32 import (
        ENTRYPOINT_WINDOW_OWNERS, IGNORED_ANCESTOR_NAMES, TERMINAL_WINDOW_OWNERS, ancestry, probe_all, process_details, process_names,
        process_stats, vmmem_present,
    )
    from .platforms.usage_win32 import process_origin, usage_counters
else:
    from .platforms.process_linux import (
        ENTRYPOINT_WINDOW_OWNERS, IGNORED_ANCESTOR_NAMES, TERMINAL_WINDOW_OWNERS, ancestry, probe_all, process_details, process_names,
        process_stats, vmmem_present,
    )
    from .platforms.usage_linux import process_origin, usage_counters

__all__ = [
    'ChildProcessStat', 'ENTRYPOINT_WINDOW_OWNERS', 'EntrypointWindow', 'IGNORED_ANCESTOR_NAMES', 'ProcessDetails', 'ProcessInfo',
    'SESSION_HELPER_WINDOW_SECONDS', 'TERMINAL_WINDOW_OWNERS', 'UsageCounters', 'ancestry', 'probe', 'probe_all', 'process_details', 'process_names',
    'process_origin', 'process_stats', 'usage_counters', 'vmmem_present',
]


def probe(pid: int, proc_start_ticks: int | None = None) -> ProcessInfo:
    """Probe a single session process (convenience wrapper around ``probe_all``)."""
    return probe_all([(pid, proc_start_ticks)])[pid]
