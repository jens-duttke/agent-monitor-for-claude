"""
Application
===========

Hosts the pywebview window and exposes a small JavaScript bridge.  The UI
polls ``get_snapshot`` on an interval and renders the result; ``get_bootstrap``
supplies static configuration (labels, theme, poll interval) once on load, and
``get_settings``/``save_settings`` serve the settings dialog.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import socket
import sys
import threading
import time
from pathlib import Path
from typing import Any

import webview  # type: ignore[import-untyped]  # no type stubs available

from . import __version__
from .clipboard import copy_text as _copy_text
from .desktop_groups import desktop_groups
from .git_overview import MAX_DIRECTORIES, git_overview
from .git_status import git_diff, git_status
from .history import list_history
from .i18n import T, available_languages, reload_translations
from .paths import SessionRoot, config_dir, host_path, local_root, projects_dir, scratchpad_dir
from .paths import transcript_path as _transcript_path
from .platforms import IS_WINDOWS, prepare_gui_environment, storage_dir
from .plugin_servers import server_commands
from .pricing import load_pricing
from .process_probe import process_details, process_stats
from .resource_usage import UsageMeter
from .roots import root_for_origin
from .search import run_search
from .session_delete import delete_session as _delete_session
from .sessions import list_sessions
from .settings import current_settings, describe_settings, report_load_errors, settings_path
from .settings import save_settings as _save_settings
from .snapshot import (
    build_snapshot, pin_status, registry_fingerprint, session_activity, session_hook_failures, session_media, session_media_image, session_texts,
)
from .subagents import agent_media, agent_media_image, agent_texts
from .tasks import list_tasks
from .tasks import read_task_output as _read_task_output
from .test_results import TestSummary
from .transcript import edited_files
from .transcript import prioritize_session as _prioritize_session
from .update_check import update_status
from .verbose import print_runtime_diagnostics
from .window_background import apply_native_background, window_background_color
from .window_focus import focus_entrypoint_window, focus_session_window, focus_terminal_window, open_directory, open_vscode_session, reveal_in_file_manager
from .window_layout import NORMAL_MIN_SIZE, enter_compact, keep_on_top, leave_compact, show_attention
from .wsl import wsl_process_details, wsl_process_stats

__all__ = ['run']

# Cap on a forwarded UI log line so a runaway message cannot flood the console.
_LOG_MAX_LEN = 2000

# Session ids are UUIDs; validated before a session id is built into a path.
_SESSION_UUID = re.compile(r'\A[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\Z')

# Ports offered to pywebview's own asset server, in order.  The first is the one it would
# pick by itself; the rest sit far apart because Windows reserves whole contiguous blocks
# (4096 ports at a time) for Hyper-V/WSL, and a port inside such a block cannot be bound
# at all - neighbouring fallbacks would share its fate.
_HTTP_PORT_CANDIDATES = (42001, 38401, 31517, 24029)


def _sanitize_log(message: object) -> str:
    """Render an untrusted UI log message safe to print.

    Escapes control characters (except tab/newline), C1 controls, DEL, and lone
    surrogates - so crafted page text cannot retitle the window, clear the
    screen, or overwrite earlier output via ANSI/OSC sequences, nor raise on a
    strict-encoded stream - and caps the length.
    """
    out = []
    for ch in str(message):
        code = ord(ch)
        printable = ch in '\t\n' or (0x20 <= code != 0x7f and not (0x80 <= code <= 0x9f) and not (0xd800 <= code <= 0xdfff))
        out.append(ch if printable else '\\x{:02x}'.format(code))

    cleaned = ''.join(out)
    if len(cleaned) > _LOG_MAX_LEN:
        cleaned = cleaned[:_LOG_MAX_LEN] + '...'
    return cleaned


def _proc_start_ticks_for(records: list[dict[str, Any]], pid_value: int) -> int | None:
    """Return the ``proc_start_ticks`` of the registry record whose ``pid`` matches *pid_value*.

    ``None`` when no record matches - the caller then probes without a recorded start time to
    compare against, rather than rejecting the pid outright.
    """
    for record in records:
        if record.get('pid') == pid_value:
            return record.get('proc_start_ticks')

    return None


def _git_overview_directory(ref: object) -> str | None:
    """The host directory git is asked about for one ``get_git_overview`` ref, or None when the ref is refused.

    Like ``get_git_status``: the session id must be a UUID and the origin a
    currently available root; the worktree the session switched into wins over
    its own directory.
    """
    if not isinstance(ref, dict):
        return None
    session_id, cwd, worktree_cwd, origin = (ref.get('session_id'), ref.get('cwd'), ref.get('worktree_cwd'), ref.get('origin', 'local'))
    if not isinstance(session_id, str) or not _SESSION_UUID.match(session_id) or not isinstance(cwd, str) or not cwd:
        return None
    root = root_for_origin(origin) if isinstance(origin, str) else None
    if root is None:
        return None
    directory = worktree_cwd if isinstance(worktree_cwd, str) and worktree_cwd else cwd

    return host_path(root, directory)


def _media_root(session_id: object, cwd: object, origin: object) -> SessionRoot | None:
    """The root a media request reads from, or None when the session id is no UUID, the cwd is empty or the origin unknown."""
    if not isinstance(session_id, str) or not _SESSION_UUID.match(session_id) or not isinstance(cwd, str) or not cwd:
        return None

    return root_for_origin(origin) if isinstance(origin, str) else None


def _int_or_none(value: object) -> int | None:
    """A bridge argument as an int, or None for a bool, a non-number or a string that is not one."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None

    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return None


def _tests_record(tests: TestSummary | None) -> dict[str, Any] | None:
    """A task's test summary as plain values for the bridge, or None when its output holds none."""
    if tests is None:
        return None

    return {'runner': tests.runner, 'passed': tests.passed, 'failed': tests.failed, 'skipped': tests.skipped}


class _MonitorApi:
    """Methods exposed to JavaScript via pywebview's JS bridge."""

    def __init__(self) -> None:
        # The window is attached once created (run below), so search results can
        # be pushed into the page as they are found. `_search_seq` is the id of
        # the latest search the UI started: a running search whose id no longer
        # matches has been superseded and cancels itself.
        self._window: Any = None
        self._search_seq = 0
        self._search_lock = threading.Lock()
        # Whether the compact view is on, and the size the window had before it
        # was turned on - restored when it is turned off again.
        self._compact = False
        self._normal_size: tuple[int, int] | None = None
        self._layout_lock = threading.Lock()
        # The previous resource reading, which the next one is measured against.
        self._usage = UsageMeter()

    def attach_window(self, window: Any) -> None:
        """Bind the pywebview window used to push streaming search results."""
        self._window = window

    def set_window_background(self, color: object) -> bool:
        """Match the native window's background to the page's content colour.

        The page reports its effective ``--bg`` once its theme is resolved (the
        stored preference Python cannot see) and again on every theme switch, so
        the client area exposed while WebView2 lags a resize shows the content
        colour instead of the wrong-brightness system-theme guess.  Only a
        validated ``#rrggbb`` colour is applied; anything else is a no-op.
        """
        window = self._window
        if window is None or not isinstance(color, str):
            return False

        native = getattr(window, 'native', None)
        return apply_native_background(native, color)

    def set_compact(self, enabled: object) -> bool:
        """Narrow the window for the compact view, or restore its previous size.

        The page owns the preference (localStorage) and reports it on load and on
        every toggle; a repeated report of the state already in force changes
        nothing, so a reloaded page never records the compact size as the one to
        restore.  Anything but a bool is refused.
        """
        window = self._window
        if window is None or not isinstance(enabled, bool):
            return False

        with self._layout_lock:
            if enabled == self._compact:
                return True

            if enabled:
                self._normal_size = enter_compact(window)
            else:
                leave_compact(window, self._normal_size)
                self._normal_size = None

            self._compact = enabled

        return True

    def set_on_top(self, enabled: object) -> bool:
        """Keep the window above all others, or release it.  Anything but a bool is refused."""
        window = self._window
        if window is None or not isinstance(enabled, bool):
            return False

        return keep_on_top(window, enabled)

    def set_attention(self, count: object, flash: object = False) -> bool:
        """Show on the taskbar button how many sessions need you, and flash it for a new one.

        The page counts them (it derives every status) and reports a change of
        the count, with *flash* set when a session newly started waiting.  A
        count must be a non-negative int and *flash* a bool; anything else is
        refused.
        """
        window = self._window
        if window is None or isinstance(count, bool) or not isinstance(count, int) or count < 0 or not isinstance(flash, bool):
            return False

        return show_attention(window, count, flash)

    def get_settings(self) -> dict[str, Any]:
        """Describe the settings for the settings dialog.

        Adds to :func:`settings.describe_settings` the languages a locale file
        exists for and the window's current logical size - the size it had
        before the compact view when that is on - so the dialog can offer it as
        the size to start with (``None`` when the window cannot be measured).
        """
        description = describe_settings()
        description['languages'] = available_languages()
        description['window_size'] = self._window_size()

        return description

    def save_settings(self, values: object) -> dict[str, Any]:
        """Validate and save the settings dialog's values and put them in force.

        A new language refills the translations here; the page reloads itself
        to pick them up (the result's ``reload``).  Anything but a mapping of
        known keys to valid values is refused with the result's ``errors``.
        """
        result = _save_settings(values, {language['code'] for language in available_languages()})
        if result.get('ok') and result.get('reload'):
            reload_translations()

        return result

    def reveal_settings_file(self) -> bool:
        """Show the settings file in the file manager, or its folder when no file was written yet (user-initiated).

        Takes no path from the page: only the one file a save writes is ever
        shown, through the same validated launchers as a session's files.
        """
        path = settings_path()
        if path.is_file():
            return reveal_in_file_manager(str(path))

        return open_directory(str(path.parent))

    def get_update_status(self) -> dict[str, Any]:
        """Report this build's version and, while the ``update_check`` setting is on, the newest release (see :mod:`update_check`)."""
        return update_status()

    def _window_size(self) -> list[int] | None:
        """The window's logical size outside the compact view, or None when it cannot be measured."""
        window = self._window
        if window is None:
            return None

        with self._layout_lock:
            if self._compact:
                return list(self._normal_size) if self._normal_size else None
            try:
                return [int(window.width), int(window.height)]
            except Exception:  # noqa: BLE001  # a window that is closing or not shown yet
                return None

    def log(self, message: object) -> None:
        """Forward a UI-side diagnostic message to stderr.

        The window runs headless (no attached console), and JavaScript errors
        stay inside WebView2 where they are invisible from the terminal.  The
        UI's global error handler calls this so failures surface on stderr
        (visible when the app is launched with ``--verbose``).  In a windowed
        build without ``--verbose`` there is no stderr, so this is a no-op.
        """
        if sys.stderr is None:
            return

        print('[UI]', _sanitize_log(message), file=sys.stderr, flush=True)

    def get_snapshot(self, graph: object = False, keep: object = None) -> dict[str, Any]:
        """Return the current session overview; *graph* adds what only the connection graph shows, *keep* names sessions to retain."""
        return build_snapshot(graph is True, keep)

    def get_fingerprint(self, keep: object = None) -> str:
        """Return the cheap registry/transcript change fingerprint, covering the kept sessions too."""
        return registry_fingerprint(keep)

    def check_pins(self, refs: object) -> dict[str, str]:
        """Return ``present``, ``missing`` or ``unknown`` per pinned session id, so the page drops only the pins that are really gone."""
        return pin_status(refs)

    def get_history(self, max_age_seconds: object = None) -> list[dict[str, Any]]:
        """Return past, non-live sessions for the history listing (on demand).

        The UI calls this only while its history filter is enabled, so the
        ``projects/`` scan never runs on the per-second poll.  pywebview
        dispatches it on a worker thread, so the potentially second-long scan
        does not block the WebView; the JS side awaits the returned promise and
        shows a loading state meanwhile.

        ``max_age_seconds`` is the history window the UI has selected; it also
        bounds the scan itself, so a short window skips out-of-window
        transcripts on their ``stat()`` alone.  A missing or unusable value
        lists every past session - the listing is then merely larger, never
        wrongly empty.
        """
        window = None
        if isinstance(max_age_seconds, (int, float)) and not isinstance(max_age_seconds, bool) and max_age_seconds > 0:
            window = float(max_age_seconds)

        return list_history(window)

    def get_process_stats(self, pid: object, origin: object = 'local') -> list[dict[str, Any]]:
        """Return live CPU / memory / uptime for one session's descendant processes.

        Called only while the process panel is open, on a per-second timer.  Each
        row's GPU load and I/O rate come from the latest ``get_resource_usage``
        reading (None before one).  The session's recorded process start time
        is looked up from the registry so a recycled PID is rejected.  Reports only resource numbers and process
        names - never a command line.  A WSL session's descendants live inside
        the distro's own ``/proc``, not the host's process table, so a WSL
        origin is routed to ``wsl_process_stats`` instead, with the start-time
        lookup read from that same WSL root's own registry records rather than
        the local one.
        """
        if isinstance(pid, bool) or not isinstance(pid, (int, float, str)):
            return []

        if not isinstance(origin, str):
            return []

        try:
            pid_value = int(pid)
        except (TypeError, ValueError, OverflowError):
            return []

        root = root_for_origin(origin)
        if root is None:
            return []

        if root.proc_dir is not None:
            proc_start_ticks = _proc_start_ticks_for(list_sessions(root), pid_value)
            stats = wsl_process_stats(root, pid_value, proc_start_ticks, server_commands(root))
        else:
            proc_start_ticks = _proc_start_ticks_for(list_sessions(local_root()), pid_value)
            stats = process_stats(pid_value, proc_start_ticks, server_commands(local_root()))

        rows: list[dict[str, Any]] = []
        for stat in stats:
            usage = self._usage.process_rates(origin, stat.pid)
            rows.append({
                'pid': stat.pid, 'name': stat.name, 'cpu': stat.cpu_percent, 'rss': stat.rss_bytes, 'uptime': stat.uptime_seconds, 'kind': stat.kind,
                'gpu': usage.get('gpu'), 'io': usage.get('io'),
            })

        return rows

    def get_resource_usage(self) -> dict[str, Any]:
        """Return what every live session's process tree costs the machine right now, next to the machine's totals.

        Called every few seconds while the page shows the figures.  The rates
        are measured against the previous call, so the first one after a start
        has no processor or I/O rate yet.  Reports numbers and process names,
        and for the root of an orphaned process tree its working directory and
        command line.
        """
        return self._usage.sample()

    def get_process_details(self, pid: object, child_pid: object, origin: object = 'local') -> dict[str, Any] | None:
        """Return the command line, executable, working directory, start and thread count of one background process.

        Called once when the user selects that process.  *pid* is the session's
        process; *child_pid* must be one of the processes its own panel lists,
        so no other process on the system can be asked about.  A WSL origin is
        routed to the distro's ``/proc`` like ``get_process_stats``.
        """
        if not isinstance(origin, str):
            return None

        pid_value = _int_or_none(pid)
        child_value = _int_or_none(child_pid)
        if pid_value is None or child_value is None or child_value <= 0:
            return None

        root = root_for_origin(origin)
        if root is None:
            return None

        # Only below a session the registry names: a command line is not read for an arbitrary process tree.
        records = list_sessions(root if root.proc_dir is not None else local_root())
        if not any(record.get('pid') == pid_value for record in records):
            return None

        proc_start_ticks = _proc_start_ticks_for(records, pid_value)
        if root.proc_dir is not None:
            details = wsl_process_details(root, pid_value, proc_start_ticks, child_value, server_commands(root))
        else:
            details = process_details(pid_value, proc_start_ticks, child_value, server_commands(local_root()))

        if details is None:
            return None

        return {
            'pid': details.pid, 'command_line': None if details.command_line is None else list(details.command_line),
            'command_line_clipped': details.command_line_clipped, 'executable': details.executable, 'cwd': details.cwd,
            'started_at': details.started_at, 'threads': details.threads,
        }

    def get_tasks(self, session_id: object, cwd: object, max_age: object = None, origin: object = 'local') -> dict[str, Any]:
        """Return the session's recent background tasks (metadata, plus labels).

        Enumeration returns metadata only - each file's name, size, and
        last-write age, the task's label from the transcript, and the test
        counts found in the last 16 KB of its output (only the counts).  The output
        text is fetched separately, and only when the user expands a task
        (``read_task_output``).  ``max_age`` (seconds, from the UI) drops tasks
        last written before the oldest running process started - those belong to
        an earlier run - so a value <= 0 or missing keeps them all.  ``origin``
        resolves to the session's root (the native Windows install or a WSL
        distro); every task path is then derived from that root, so a WSL
        session's own background tasks are read from its own UNC tree exactly
        like a Windows session's.  An origin naming no currently available root
        refuses with the empty result.
        """
        if not isinstance(session_id, str) or not isinstance(cwd, str):
            return {'tasks': [], 'total': 0}

        if not isinstance(origin, str):
            return {'tasks': [], 'total': 0}

        root = root_for_origin(origin)
        if root is None:
            return {'tasks': [], 'total': 0}

        recent = None
        if isinstance(max_age, (int, float)) and not isinstance(max_age, bool) and max_age > 0:
            recent = float(max_age)

        infos, total = list_tasks(root, session_id, cwd, recent_seconds=recent)
        return {
            'tasks': [
                {'id': info.task_id, 'size': info.size_bytes, 'age': info.age_seconds, 'label': info.label, 'tests': _tests_record(info.tests)}
                for info in infos
            ],
            'total': total,
        }

    def read_task_output(self, session_id: object, cwd: object, task_id: object, origin: object = 'local') -> str | None:
        """Return the tail of one background task's live output (user-initiated).

        The one bridge method that surfaces process output text.  Reached only
        when the user expands a task row; the read is confined to the session's
        task-output directory and both ids are validated (see ``tasks``).
        ``origin`` resolves to the session's root the same way as ``get_tasks``,
        so a WSL session's task output is read from its own root; an origin
        naming no currently available root refuses with ``None``.
        """
        if not isinstance(session_id, str) or not isinstance(cwd, str) or not isinstance(task_id, str):
            return None

        if not isinstance(origin, str):
            return None

        root = root_for_origin(origin)
        if root is None:
            return None

        return _read_task_output(root, session_id, cwd, task_id)

    def start_search(self, query: object, sessions: object, options: object, seq: object) -> bool:
        """Start a streaming content search over the given in-view sessions.

        Content-based and encapsulated (see ``search``): the scan reads
        transcripts locally and pushes back each matching session's id, its hit
        count, and a few short excerpts around the first hits - bounded in
        number and length there, and never leaving this machine.  ``options``
        carries the editor toggles (match case, whole word, regex).  Returns
        immediately; the scan runs on its own daemon thread and reports through
        ``window.__amcSearchPush`` as it goes, so results and the progress bar
        fill in live.  ``seq`` is the UI's monotonic search id: starting a new
        search bumps the active id, which makes any still-running earlier search
        cancel itself.
        """
        try:
            seq_value = int(seq)  # type: ignore[arg-type]  # validated below
        except (TypeError, ValueError):
            return False

        # pywebview dispatches each js_api call on its own worker thread with no
        # ordering guarantee, so a later start_search can arrive before an earlier
        # one. Never regress to an older seq: a stale, lower seq would abort the
        # active search and get its pushes dropped, stranding the UI in
        # "Searching...". A reloaded page counts on from get_bootstrap's
        # search_seq_base, so the guard never rejects it.
        with self._search_lock:
            self._search_seq = max(self._search_seq, seq_value)

        thread = threading.Thread(target=self._run_search, args=(query, sessions, options, seq_value), daemon=True)
        thread.start()
        return True

    def _run_search(self, query: object, sessions: object, options: object, seq: int) -> None:
        """Worker body: scan transcripts and push updates until done or superseded."""
        def cancelled() -> bool:
            return self._search_seq != seq

        def on_update(processed: int, total: int, matches: list[dict[str, Any]], done: bool, error: bool) -> None:
            self._push_search(seq, processed, total, matches, done, error)

        try:
            run_search(query, sessions, options, on_update, cancelled)
        except Exception:
            # A search thread must never crash the app; tell the UI it finished
            # (so it clears its loading/progress state) but as an error, not a
            # clean empty result - otherwise a failed scan reads as a confident
            # "no session contains this text".
            if not cancelled():
                self._push_search(seq, 0, 0, [], True, True)

    def _push_search(self, seq: int, processed: int, total: int, matches: list[dict[str, Any]], done: bool, error: bool) -> None:
        """Push one search update into the page via the window bridge.

        A superseded search (its id no longer current) is dropped, so a stale
        scan cannot write results over a newer one.  What crosses is each
        match's id, hit count and short excerpts, all shaped and bounded by
        ``search`` - this end neither adds to them nor reads them.
        """
        window = self._window
        if window is None or self._search_seq != seq:
            return

        payload = json.dumps({
            'seq': seq, 'processed': processed, 'total': total,
            'matches': list(matches), 'done': done, 'error': error,
        })
        try:
            # run_js, not evaluate_js: the latter wraps the script in an eval()
            # only so it can hand a value back, and nothing here needs one.  The
            # page's policy does permit that wrapper - the host's own bridge
            # cannot work without it (see index.html) - but this is the one place
            # the application itself pushes code into the page, and it has no
            # reason to lean on the relaxation.
            window.run_js('window.__amcSearchPush && window.__amcSearchPush(' + payload + ')')
        except Exception:
            # The window may be closing, or the bridge briefly unavailable - a
            # dropped progress update is harmless.
            pass

    def delete_session(self, session_id: object, cwd: object, origin: object = 'local') -> bool:
        """Delete a past session's transcript and subagent folder (user-initiated).

        Only ever invoked from the row menu of a past session - a History row,
        or an ended pinned or grouped one - after an in-UI confirmation.  All
        safety guards live in ``session_delete``: a UUID check, a refusal for
        any session with a live process, and path confinement to
        ``projects/``.  ``origin`` names the session root the row
        was tagged with (``'local'`` or ``'wsl:<distro>'``) and is passed
        straight through to ``session_delete.delete_session``, which resolves it
        and refuses an origin that no longer names a currently available root.
        """
        if not isinstance(session_id, str) or not isinstance(cwd, str):
            return False

        if not isinstance(origin, str):
            return False

        return _delete_session(session_id, cwd, origin)

    def copy_text(self, text: object) -> bool:
        """Copy the given text to the clipboard (user-initiated)."""
        if not isinstance(text, str) or not text:
            return False

        return _copy_text(text)

    def open_path(self, path: object, origin: object = 'local') -> bool:
        """Open a session's project directory in the file manager (user-initiated).

        ``origin`` resolves to the session's root; the path is translated
        through it first (``paths.host_path``) - on a Windows host a WSL session
        reports a POSIX path, which becomes a readable UNC path before it ever
        reaches the shell.  An origin naming no currently available root refuses
        with False.
        """
        if not isinstance(path, str) or not path:
            return False

        if not isinstance(origin, str):
            return False

        root = root_for_origin(origin)
        if root is None:
            return False

        return open_directory(host_path(root, path))

    def reveal_path(self, path: object, origin: object = 'local') -> bool:
        """Show a session file in the file manager, selected in its folder (user-initiated).

        The file counterpart of ``open_path``, driving the row menu's "show
        transcript" action.  The file is shown, never opened:
        ``window_focus.reveal_in_file_manager`` raises a file-manager window with the
        item selected and refuses anything that is not an existing file, so no
        program is ever launched for it.  The path the UI hands over comes from
        ``transcript_path``, which is where the ``projects/`` confinement lives.
        ``origin`` resolves to the session's root and translates a path a WSL
        session reported into one this host can read, exactly as ``open_path``
        does.
        """
        if not isinstance(path, str) or not path:
            return False

        if not isinstance(origin, str):
            return False

        root = root_for_origin(origin)
        if root is None:
            return False

        return reveal_in_file_manager(host_path(root, path))

    def scratchpad_path(self, session_id: object, cwd: object, origin: object = 'local') -> str:
        """Return the session's scratchpad directory if it exists, else ''.

        Checked on demand when the row menu opens (so no per-poll cost), so the
        UI can offer a "show scratchpad" entry only when there is one.  The
        returned path is validated again by ``open_path`` before the shell sees
        it.  ``origin`` resolves to the session's root; for a WSL root the
        directory is already a path the host can read (built from that root's
        own ``claude_temp_dir``), so no further translation is needed.  An
        origin naming no currently available root refuses with ''.
        """
        if not isinstance(session_id, str) or not _SESSION_UUID.match(session_id) or not isinstance(cwd, str) or not cwd:
            return ''

        if not isinstance(origin, str):
            return ''

        root = root_for_origin(origin)
        if root is None:
            return ''

        directory = scratchpad_dir(root, session_id, cwd)
        try:
            return str(directory) if directory.is_dir() else ''
        except OSError:
            return ''

    def prioritize_session(self, session_id: object, cwd: object, origin: object = 'local') -> bool:
        """Move the selected session's pending first scans to the front of the background queue.

        The UI calls this when a session whose figures are still being read is
        selected, so its cost and details are the next to complete.  Only the
        queue order changes; nothing is read here.  The session id must be a
        UUID and the origin a currently available root.
        """
        if not isinstance(session_id, str) or not _SESSION_UUID.match(session_id) or not isinstance(cwd, str) or not cwd:
            return False

        root = root_for_origin(origin) if isinstance(origin, str) else None
        if root is None:
            return False

        return _prioritize_session(root, session_id, cwd) > 0

    def get_session_texts(self, session_id: object, cwd: object, origin: object = 'local') -> dict[str, Any] | None:
        """Return the selected session's current call and last reply, whole, or None.

        The snapshot carries both cut to a display length; the details ask for
        the whole text of the one session they show, when it changed.  Reads the
        transcript's tail only.  The session id must be a UUID and the origin a
        currently available root.
        """
        if not isinstance(session_id, str) or not _SESSION_UUID.match(session_id) or not isinstance(cwd, str) or not cwd:
            return None

        root = root_for_origin(origin) if isinstance(origin, str) else None
        if root is None:
            return None

        return session_texts(root, session_id, cwd)

    def get_session_activity(self, session_id: object, cwd: object, origin: object = 'local') -> dict[str, Any] | None:
        """Return the selected session's newest steps - each tool call with its input and result, and its replies - or None.

        Read on request for the session the details show, from the end of its
        transcript only (see :func:`snapshot.session_activity`); thinking stays
        unread.  The session id must be a UUID and the origin a currently
        available root.
        """
        if not isinstance(session_id, str) or not _SESSION_UUID.match(session_id) or not isinstance(cwd, str) or not cwd:
            return None

        root = root_for_origin(origin) if isinstance(origin, str) else None
        if root is None:
            return None

        return session_activity(root, session_id, cwd)

    def get_agent_texts(self, session_id: object, agent_id: object, origin: object = 'local') -> dict[str, Any] | None:
        """Return the whole task one of the session's subagents was given, its result and its steps, or None.

        Read on request for the agent the details show: its own transcript's
        first line, its result, and each tool call with its input and result
        and each reply between them - its thinking stays unread.  The session id must be a UUID, the agent id is checked by the
        reader, and the file must lie inside ``projects/``.
        """
        if not isinstance(session_id, str) or not _SESSION_UUID.match(session_id) or not isinstance(agent_id, str):
            return None

        root = root_for_origin(origin) if isinstance(origin, str) else None
        if root is None:
            return None

        return agent_texts(root, session_id, agent_id)

    def get_session_media(self, session_id: object, cwd: object, origin: object = 'local', agent_id: object = '') -> dict[str, Any] | None:
        """Return the images of the selected session - or of one of its subagents - and the files it wrote, or None.

        Read on request for the session or agent the details show: where each
        image is and where it came from, never its data, which
        ``get_media_image`` hands over one image at a time.  The session id must
        be a UUID and the origin a currently available root; an agent id is
        checked by its reader, and its file must lie inside ``projects/``.
        """
        root = _media_root(session_id, cwd, origin)
        if root is None:
            return None
        if isinstance(agent_id, str) and agent_id:
            return agent_media(root, session_id, agent_id)

        return session_media(root, session_id, cwd)

    def get_hook_failures(self, session_id: object, cwd: object, origin: object = 'local') -> list[dict[str, Any]] | None:
        """Return the selected session's failed hooks, newest first - each with its command, exit code, output and the call that set it off.

        Read on request, when the details show a session with failing hooks.
        The session id must be a UUID and the origin a currently available root.
        """
        root = _media_root(session_id, cwd, origin)
        if root is None:
            return None

        return session_hook_failures(root, session_id, cwd)

    def get_media_image(self, session_id: object, cwd: object, origin: object = 'local', agent_id: object = '',
                        media_id: object = '') -> dict[str, str] | None:
        """Return one image ``get_session_media`` listed - its format and base64 data - or None.

        Only an id the listing holds is read; the image must be PNG, JPEG, GIF
        or WebP, real base64 and of bounded size.  Called as a thumbnail scrolls
        into view, for the session or agent the details show.
        """
        root = _media_root(session_id, cwd, origin)
        if root is None or not isinstance(media_id, str) or not media_id:
            return None
        if isinstance(agent_id, str) and agent_id:
            return agent_media_image(root, session_id, agent_id, media_id)

        return session_media_image(root, session_id, cwd, media_id)

    def get_git_status(self, session_id: object, cwd: object, worktree_cwd: object = '', origin: object = 'local') -> dict[str, Any] | None:
        """Return what the session's working directory holds that is not committed yet, or None.

        Called for the selected session only, never on the poll.  Git runs in the
        worktree the session switched into when it has one, else in its own
        directory; a WSL path is translated to the host's form first.  The files
        the session itself edited (from its full scan) are matched against the
        result, so the detail can say how many of them are still uncommitted.
        The session id must be a UUID and the origin a currently available root.
        """
        if not isinstance(session_id, str) or not _SESSION_UUID.match(session_id) or not isinstance(cwd, str) or not cwd:
            return None

        root = root_for_origin(origin) if isinstance(origin, str) else None
        if root is None:
            return None

        directory = worktree_cwd if isinstance(worktree_cwd, str) and worktree_cwd else cwd
        edited = [host_path(root, path) for path in edited_files(root, session_id, cwd)]
        return git_status(host_path(root, directory), edited)

    def get_desktop_groups(self) -> dict[str, Any]:
        """Return Claude Desktop's session groups (id, name, order, collapsed), each session's group, and the archived and pinned session ids."""
        return desktop_groups()

    def get_git_overview(self, refs: object) -> list[dict[str, Any] | str | None]:
        """Return where the work stands in each listed session's directory, at once and from a cache.

        *refs* is a list of ``{session_id, cwd, worktree_cwd, origin}``; the
        answer holds one entry per ref, in order - the state, None for no
        repository or a refused ref, or ``'pending'`` while git is still being
        asked in the background.  Nothing here waits for git.
        """
        if not isinstance(refs, list):
            return []

        answers: list[dict[str, Any] | str | None] = [None] * len(refs)
        directories: list[str] = []
        slots: list[int] = []
        for index, ref in enumerate(refs[:MAX_DIRECTORIES]):
            directory = _git_overview_directory(ref)
            if directory:
                directories.append(directory)
                slots.append(index)
        for index, answer in zip(slots, git_overview(directories)):
            answers[index] = answer

        return answers

    def get_git_diff(self, session_id: object, cwd: object, worktree_cwd: object = '', origin: object = 'local',
                     path: object = '') -> dict[str, Any] | None:
        """Return the uncommitted changes of one file the git block lists, or None.

        Called only when a file of the selected session's git block is clicked.
        The directory is chosen exactly as for ``get_git_status``; the path is
        relative to the repository's top level and is refused when it leaves it.
        """
        if not isinstance(session_id, str) or not _SESSION_UUID.match(session_id) or not isinstance(cwd, str) or not cwd:
            return None
        if not isinstance(path, str) or not path:
            return None

        root = root_for_origin(origin) if isinstance(origin, str) else None
        if root is None:
            return None

        directory = worktree_cwd if isinstance(worktree_cwd, str) and worktree_cwd else cwd
        return git_diff(host_path(root, directory), path)

    def transcript_path(self, session_id: object, cwd: object, origin: object = 'local') -> str:
        """Return the session's transcript file if it exists, else ''.

        Checked on demand when the row menu opens (so no per-poll cost), so the UI
        can offer a "show transcript in Explorer" entry only for a session that has
        a transcript - a freshly opened one has none yet.  Only the path is
        returned; the file is never read here.  The path is confined to the root's
        ``projects/`` tree (resolved and checked with ``relative_to``, the same
        guard the search and deletion surfaces use) and the session id must be a
        UUID, so no crafted id or cwd can point the entry outside that tree.  What
        is handed back is the resolved path itself, so the string the UI later
        passes to ``reveal_path`` is exactly the one that passed the check.  An
        origin naming no currently available root refuses with ''.
        """
        if not isinstance(session_id, str) or not _SESSION_UUID.match(session_id) or not isinstance(cwd, str) or not cwd:
            return ''

        if not isinstance(origin, str):
            return ''

        root = root_for_origin(origin)
        if root is None:
            return ''

        try:
            transcript = _transcript_path(root, session_id, cwd).resolve()
            transcript.relative_to(projects_dir(root).resolve())

            return str(transcript) if transcript.is_file() else ''
        except (OSError, ValueError):
            return ''

    def focus_session(self, pid: object, project_name: object = '', session_id: object = '', vscode_deeplink: object = False,
                      session_title: object = '', origin: object = 'local', entrypoint: object = '') -> bool:
        """Jump to a session: raise its hosting window, then focus its tab if possible.

        For sessions of the VS Code extension the official deep link
        (``vscode://anthropic.claude-code/open?session=...``) focuses the exact
        session tab.  The right window is raised first, because VS Code routes
        the deep link to the currently focused window.  For a session running in
        an external terminal, *session_title* lets its terminal window be found
        when no window sits on the process chain.  A session running inside a
        WSL distribution (*origin* starting with ``'wsl:'``) has no host-side
        process at all, so *pid* is never even inspected for one: the window is
        found purely by *session_title* (``focus_terminal_window``), never
        through the pid-based search - a pid from inside a distro must never
        reach the host's process API, which could have reused that same number
        for an unrelated process.  A WSL session of an application with a window
        of its own on this side (*entrypoint* ``claude-desktop``) is found by
        that window's owner instead (``focus_entrypoint_window``), falling back
        to the title route.
        """
        title = session_title if isinstance(session_title, str) else ''
        name = project_name if isinstance(project_name, str) else ''

        if isinstance(origin, str) and origin.startswith('wsl:'):
            host = entrypoint if isinstance(entrypoint, str) else ''
            focused = focus_entrypoint_window(host, name) or focus_terminal_window(title)
        else:
            if isinstance(pid, bool) or not isinstance(pid, (int, float, str)):
                return False

            try:
                pid_value = int(pid)
            except (TypeError, ValueError, OverflowError):
                # OverflowError covers a non-finite float (int(float('inf'))); NaN is
                # a ValueError. Either way, degrade to a graceful refusal.
                return False

            focused = focus_session_window(pid_value, name, title)

        if vscode_deeplink is True and isinstance(session_id, str) and session_id:
            if focused:
                time.sleep(0.3)
            return open_vscode_session(session_id) or focused

        return focused

    def get_bootstrap(self) -> dict[str, Any]:
        """Return static UI configuration loaded once when the page starts."""
        # A fresh page counts its search ids on from here (``search_seq_base``):
        # restarting them at 0 would let a scan from before the reload, still
        # waiting on a slow read, find its own id active again once the new
        # page reached it, and push the old query's matches.  The bump cancels
        # whatever still runs.
        with self._search_lock:
            self._search_seq += 1
            search_seq_base = self._search_seq

        return {
            'labels': dict(T),
            'poll_interval': current_settings().poll_interval,
            'list_context': current_settings().list_context,
            'version': __version__,
            'default_effort': _default_effort(),
            'pricing': load_pricing(),
            'search_seq_base': search_seq_base,
        }


def run(verbose: bool = False) -> None:
    """Create the window and start the pywebview event loop (blocking).

    The browser profile is persistent (``private_mode=False``) so that UI
    preferences kept in localStorage - theme, filter, collapsed panels -
    survive restarts.  pywebview's default private mode would reset them on
    every launch.  ``prepare_gui_environment`` runs first, before pywebview
    touches the toolkit, for the environment defaults one system needs set by
    then.

    Parameters
    ----------
    verbose
        When true, print post-init runtime diagnostics (webview renderer, GUI
        backend) once the event loop is running.  These are only available
        after the CLR/WebView2 has loaded, so they run as the post-start hook.
    """
    prepare_gui_environment()
    report_load_errors()

    # The window and its web view take a moment to come up; spending it on the
    # first snapshot means the page's own first request finds the small
    # transcripts scanned and the large ones already under way.
    threading.Thread(target=_warm_up, name='snapshot-warm-up', daemon=True).start()

    api = _MonitorApi()
    settings = current_settings()

    ui_dir = _ui_dir()
    window = webview.create_window(
        # .get with an English default so an empty T (all locales failed to load)
        # degrades to a titled window instead of crashing startup with a KeyError.
        T.get('app_title', 'Agent Monitor for Claude'),
        url=f'{ui_dir / "index.html"}?v={_asset_version(ui_dir)}',
        js_api=api,
        width=settings.window_width,
        height=settings.window_height,
        min_size=NORMAL_MIN_SIZE,
        background_color=window_background_color(),
    )
    # Let the bridge push streaming search results back into this window.
    api.attach_window(window)
    on_started = print_runtime_diagnostics if verbose else None
    webview.start(on_started, private_mode=False, storage_path=str(storage_dir()), icon=_icon_path(), http_port=_http_port())


def _warm_up() -> None:
    """Build one snapshot ahead of the page asking for it, discarding the result."""
    try:
        build_snapshot()
    except Exception:
        # Only a head start: the page's own request reports whatever failed here.
        pass


def _http_port() -> int | None:
    """Return the localhost port pywebview should serve the UI assets from.

    The port decides the page's origin and therefore which localStorage the UI
    preferences live in, so the first candidate that binds wins and the order
    stays fixed - a given machine keeps the same origin across restarts.  When
    every candidate is taken or reserved, the system picks a free port instead:
    the preferences start empty that launch, which still beats a window that
    never opens.  Handing ``None`` back to pywebview would *not* do that - with
    ``private_mode=False`` it substitutes its own default, which is the first
    candidate and therefore the port that just failed - so ``None`` means only
    that no port could be bound at all.

    Returns
    -------
    int or None
        A port that binds right now, or ``None`` when none does.
    """
    for port in _HTTP_PORT_CANDIDATES:
        if _bindable_port(port) is None:
            continue

        if port != _HTTP_PORT_CANDIDATES[0]:
            print(f'[AMC] Port {_HTTP_PORT_CANDIDATES[0]} unavailable, serving the UI on {port}', file=sys.stderr, flush=True)

        return port

    fallback = _bindable_port(0)
    where = f'serving the UI on {fallback}' if fallback is not None else 'no port could be bound at all'
    print(f'[AMC] None of the preferred ports is available, {where}', file=sys.stderr, flush=True)

    return fallback


def _bindable_port(port: int) -> int | None:
    """Bind a localhost TCP port to see whether it is free, and release it again.

    The option differs per system, and each is what makes a port another
    server already listens on read as taken.  On Linux ``SO_REUSEADDR`` lets
    the probe past this app's own earlier connections still in ``TIME_WAIT``,
    which would otherwise move it to a different port for no reason, while a
    listener still refuses it.  On Windows the same option would let the probe
    bind beside a listener of the same user that set it too - another pywebview
    app's asset server on the default port, which then shares the port with
    this one - so the probe asks for exclusive use instead, which ``TIME_WAIT``
    does not block there.  A port inside a reserved block fails either way.

    Parameters
    ----------
    port
        TCP port to test on the loopback interface; ``0`` asks the system for
        any free port.

    Returns
    -------
    int or None
        The port that bound - the system's choice when ``port`` is 0 - or
        ``None`` when it could not be bound.
    """
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            option = socket.SO_EXCLUSIVEADDRUSE if IS_WINDOWS else socket.SO_REUSEADDR  # type: ignore[attr-defined]  # Windows-only name
            sock.setsockopt(socket.SOL_SOCKET, option, 1)
            sock.bind(('127.0.0.1', port))

            return int(sock.getsockname()[1])
    except OSError:
        return None


def _default_effort() -> str:
    """Read the global default effort level from Claude Code's settings file.

    The header names this default; each session's own level is the one its
    latest reply recorded in the transcript, shown on a row only where it differs.
    """
    try:
        data = json.loads((config_dir() / 'settings.json').read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError, ValueError):
        return ''

    value = data.get('effortLevel') if isinstance(data, dict) else None
    return value if isinstance(value, str) else ''


def _icon_path() -> str | None:
    """Return the window icon file, or ``None`` to use the default.

    A frozen build carries the icon inside the executable, so pywebview's
    fallback (extracting it from ``sys.executable``) already shows the right
    one.  When running from source, ``sys.executable`` is the interpreter and
    that fallback yields the Python icon, so the bundled ``.ico`` at the
    project root is handed to pywebview explicitly - which is every Linux run,
    where the app is not frozen at all.
    """
    if getattr(sys, 'frozen', False):
        return None

    candidate = Path(__file__).parent.parent / 'agent_monitor_for_claude.ico'
    return str(candidate) if candidate.is_file() else None


def _asset_version(ui_dir: Path) -> str:
    """Return a short content fingerprint of the bundled UI assets.

    WebView2 serves the UI over a fixed-port localhost origin with a persistent
    profile, so its HTTP cache can outlive an app update and keep serving an
    old asset.  Appending this token as a ``?v=`` query gives a changed asset a
    fresh URL - and thus a fresh cache key - while leaving the origin untouched,
    so the localStorage UI preferences (keyed by origin, not query) survive.

    Parameters
    ----------
    ui_dir
        Directory holding the served UI asset files.

    Returns
    -------
    str
        A 12-character hex token that changes when any asset's content changes.
    """
    digest = hashlib.sha256()
    try:
        names = sorted(os.listdir(ui_dir))
    except OSError:
        return '0'

    for name in names:
        path = ui_dir / name
        if not path.is_file():
            continue
        try:
            digest.update(name.encode('utf-8'))
            digest.update(path.read_bytes())
        except OSError:
            continue

    return digest.hexdigest()[:12]


def _ui_dir() -> Path:
    """Return the directory holding the bundled UI assets (source or frozen)."""
    if getattr(sys, 'frozen', False):
        return Path(getattr(sys, '_MEIPASS')) / 'agent_monitor_for_claude' / 'ui'

    return Path(__file__).parent / 'ui'
