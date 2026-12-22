"""
Session History
===============

Lists past, non-live sessions - the conversations that still have a transcript
under ``projects/<slug>/<session>.jsonl`` but no longer have a process running.
These are the sessions Claude Code offers under ``--resume``; the live overview
(:func:`snapshot.build_snapshot`) never shows them because it is driven purely
by the session registry, which is pruned once a process exits.

This is a deliberately separate, on-demand path: the UI fetches it only when the
history filter is enabled, so the potentially large ``projects/`` scan (reading
each transcript and its subagents' once, for the correct title and the cost)
never runs on the per-second poll and never costs anything while the filter is
off.

The listing is additionally bounded by the UI's selected time window
(*max_age_seconds*).  A transcript whose file has not been written within that
window cannot hold activity inside it, so it is skipped on its ``stat()`` alone
and never opened - which is what keeps the scan proportional to the window
rather than to the number of sessions ever run.

Every session root (the native Windows install, plus one per running WSL distro
- see ``roots.session_roots``) is scanned here, in parallel and in isolation:
a root whose scan raises an unexpected error is skipped entirely, never
blanking the other roots' history (mirroring ``snapshot._collect_pairs``). Each
returned record carries its root's ``origin``/``origin_label``, and a project's
cwd is resolved only from that same root's own registry and sibling
transcripts - a Windows cwd must never canonicalize a WSL project slug, or vice
versa, even when the two happen to share the same slug string.

Parsing degrades gracefully, exactly like the live path: an unreadable file or
project directory is skipped, never raised.  Everything returned is
JSON-serializable and free of conversation content.
"""
from __future__ import annotations

import math
import os
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path
from typing import Any

from .paths import SessionRoot, cwd_to_slug, projects_dir
from .roots import session_roots
from .sessions import list_sessions
from .snapshot import live_or_recent_ids
from .subagents import past_subagent_usage
from .transcript import head_cwd, history_state_for
from .usage_parts import session_usage

__all__ = ['history_record', 'kept_cwd', 'list_history']

# Transcripts read at once per session root.
_MAX_WORKERS = 16

# How many sibling transcripts' heads a cwd-less kept session reads for its project's cwd.
_KEPT_SIBLINGS = 5


def list_history(max_age_seconds: float | None = None) -> list[dict[str, Any]]:
    """Return raw records for past (non-live) session transcripts, across every session root.

    Sessions the live snapshot still retains are omitted: those are the live (or
    just-ended, within the retention window) sessions the regular snapshot
    already shows, so listing them here as well would double them up.  The dedup
    is against exactly that retained set (:func:`snapshot.live_or_recent_ids`),
    fetched once before scanning any root - a session id is a UUID, globally
    unique regardless of which root it came from, so one dedup set applies
    across every root's scan.  Each returned record mirrors the shape the UI's
    ``buildSession`` consumes, marked ``is_history`` and always ``alive: False``
    (the process is gone, so the derived status is ``completed``).  A session
    whose transcript turns up under more than one root is listed once (see
    :func:`_one_record_per_session`).

    Every session root is scanned independently: an unexpected error scanning
    one root is caught here and skips just that root, so one broken root - a
    WSL distro that stopped mid-scan, say - never blanks another root's
    history (see :func:`_list_root_history`).

    Parameters
    ----------
    max_age_seconds : float or None, optional
        Only list sessions whose last activity is within this many seconds.
        None (the default) lists every past session.  A value that is not a
        finite positive number is treated as None, so a malformed value from
        the bridge widens the listing rather than emptying it.
    """
    window = _valid_window(max_age_seconds)
    live_ids = live_or_recent_ids()

    # The roots are scanned side by side: a WSL root spends its time waiting on
    # the share, which the local root's parsing can fill.  Results keep the
    # roots' order, which _one_record_per_session relies on.
    roots = session_roots()
    found: list[tuple[dict[str, Any], bool]] = []
    with ThreadPoolExecutor(max_workers=max(1, len(roots))) as pool:
        for records in pool.map(partial(_root_history_or_none, live_ids=live_ids, window=window), roots):
            found.extend(records or ())

    return _one_record_per_session(found)


def _root_history_or_none(root: SessionRoot, live_ids: set[str], window: float | None) -> list[tuple[dict[str, Any], bool]] | None:
    """Return :func:`_list_root_history` for *root*, or None when its scan raises - one broken root never blanks the others."""
    try:
        return _list_root_history(root, live_ids, window)
    except Exception:
        return None


def _one_record_per_session(found: list[tuple[dict[str, Any], bool]]) -> list[dict[str, Any]]:
    """Keep one record per session id when the same transcript turns up under more than one root.

    Claude Desktop keeps a copy of the chats it runs inside WSL on the host, in
    a folder per chat (``projects/ssh-<id>/``) rather than the one the project's
    slug names - so such a session is found once in its distro and once more on
    the host.  The copy in the folder Claude Code's own slug scheme names for
    the session's cwd is the original and wins; between two copies placed alike
    the one from the root scanned first is kept.  The original order is
    preserved.

    Parameters
    ----------
    found : list of (dict, bool)
        Each history record with whether it lies in its own project folder
        (see :func:`_list_root_history`).
    """
    chosen: dict[str, tuple[dict[str, Any], bool]] = {}
    for record, in_own_folder in found:
        current = chosen.get(record['session_id'])
        if current is None or (in_own_folder and not current[1]):
            chosen[record['session_id']] = (record, in_own_folder)

    return [record for record, _ in found if chosen[record['session_id']][0] is record]


def _list_root_history(root: SessionRoot, live_ids: set[str], window: float | None) -> list[tuple[dict[str, Any], bool]]:
    """Return history records for past session transcripts under one root, each with whether it lies in its own project folder.

    The working directory that groups a session under its project is resolved
    **per project folder**, not per transcript: a minimal or aborted transcript
    can carry no ``cwd`` of its own, but every transcript in one
    ``projects/<slug>/`` folder belongs to the same project, so a cwd-less
    session inherits the folder's real path from a sibling transcript or from
    *this root's own* live registry. Without this, those sessions would fall
    back to the raw slug and split off into a separate, slug-named panel
    instead of grouping with the rest of their project.

    The registry lookup (``slug_to_cwd``) is built only from *root*'s own
    :func:`sessions.list_sessions` - never another root's - so a Windows cwd
    can never canonicalize a WSL project slug, or vice versa, even when two
    projects on different roots happen to share the identical slug string.

    Parameters
    ----------
    root : SessionRoot
        The session root to scan.
    live_ids : set[str]
        Session ids the live snapshot currently retains, across every root
        (see :func:`list_history`); a transcript whose id is in this set is
        skipped here, since the live overview already shows it.
    window : float or None
        The selected time window in seconds, already validated, or None for
        the whole history.  It is applied twice: as a cheap ``stat()``-only
        prefilter that keeps out-of-window transcripts from being opened at
        all, and - once a record is built - against the record's real activity
        age, which is what the row displays.  The prefilter is deliberately the
        looser of the two: a file's mtime is never *older* than its newest
        entry (an in-place metadata rewrite can even bump it without appending
        a turn), so it can admit a session the exact filter then drops, but it
        can never hide one that belongs in the window.

    Returns
    -------
    list of (dict, bool)
        Each record with True when its folder is the one ``cwd_to_slug`` names
        for the record's cwd - the original, as opposed to a copy another tool
        keeps elsewhere (see :func:`_one_record_per_session`).
    """
    projects_root = projects_dir(root)
    if not projects_root.is_dir():
        return []

    cutoff = None if window is None else time.time() - window

    # The live registry is the authority on a project's exact cwd (it is what the
    # live snapshot groups by), so prefer it; first writer wins per slug. Keyed
    # case-insensitively: the drive-letter (and any) casing of a cwd can differ
    # from the on-disk folder name (Windows paths are case-insensitive), so a
    # case-sensitive match would miss - the same reason groupKey lowercases.
    slug_to_cwd: dict[str, str] = {}
    for record in list_sessions(root):
        slug_to_cwd.setdefault(cwd_to_slug(record['cwd']).lower(), record['cwd'])

    try:
        project_dirs = [entry for entry in projects_root.iterdir() if entry.is_dir()]
    except OSError:
        return []

    folders: list[tuple[Path, list[Path]]] = []
    for project_dir in project_dirs:
        try:
            transcripts = sorted(project_dir.glob('*.jsonl'))
        except OSError:
            continue
        folders.append((project_dir, [path for path in transcripts if path.stem not in live_ids]))

    built = _read_transcripts([path for _, paths in folders for path in paths], cutoff)

    records: list[tuple[dict[str, Any], bool]] = []
    for project_dir, paths in folders:
        folder_records: list[dict[str, Any]] = []
        for path in paths:
            record = built[path]
            if record is not None:
                record['origin'] = root.origin
                record['origin_label'] = root.label
                folder_records.append(record)

        if not folder_records:
            continue

        # The cwd is resolved over every record read from this folder, before
        # the window drops any of them: a sibling the prefilter admitted but the
        # exact age filter rejects can still be the only one carrying the
        # folder's real path.
        canonical_cwd, from_slug = _resolve_folder_cwd(project_dir.name, folder_records, slug_to_cwd)
        # The raw slug standing in for a missing cwd names its own folder by
        # construction, so it cannot vouch for the folder being the session's.
        for record in folder_records:
            borrowed = not record['cwd']
            if borrowed:
                record['cwd'] = canonical_cwd
            if _within_window(record['age_seconds'], window):
                own_folder = not (borrowed and from_slug) and cwd_to_slug(record['cwd']).lower() == project_dir.name.lower()
                records.append((record, own_folder))

    return records


def _read_transcripts(paths: list[Path], cutoff: float | None) -> dict[Path, dict[str, Any] | None]:
    """Build the history record of every transcript in *paths* touched since *cutoff*, several files at once.

    Most of a file's time is spent waiting on the disk - and on a WSL root on
    the ``\\\\wsl.localhost`` share, where every open and read is a round trip -
    so files are read concurrently.  A file outside the window, or one that
    cannot be read, maps to None.
    """
    if not paths:
        return {}

    workers = min(_MAX_WORKERS, (os.cpu_count() or 1) * 4, len(paths))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return dict(zip(paths, pool.map(partial(_read_transcript, cutoff=cutoff), paths)))


def _read_transcript(path: Path, cutoff: float | None) -> dict[str, Any] | None:
    """Return the history record of *path*, or None when it predates *cutoff* or cannot be read."""
    if not _touched_since(path, cutoff):
        return None

    return _build_history_record(path)


def _touched_since(path: Path, cutoff: float | None) -> bool:
    """Return True if the transcript may hold activity at or after *cutoff*.

    A file whose mtime predates the cutoff cannot: entries are only ever
    appended, so its newest entry is older still.  An unreadable ``stat()``
    answers True, leaving the decision to the regular read (which has its own
    guard) rather than silently hiding a session.
    """
    if cutoff is None:
        return True

    try:
        return path.stat().st_mtime >= cutoff
    except OSError:
        return True


def _within_window(age_seconds: float | None, window: float | None) -> bool:
    """Return True if a record's activity age falls inside the selected window.

    An unknown age (no parseable timestamp and no readable mtime) is kept: the
    listing errs towards showing a session it cannot date rather than hiding it.
    """
    if window is None or age_seconds is None:
        return True

    return age_seconds <= window


def _valid_window(max_age_seconds: float | None) -> float | None:
    """Return the requested window, or None when it is absent or unusable.

    The value crosses the js_api bridge, so it is treated like any other
    external input: anything that is not a finite positive number degrades to
    "no window" - the listing is then merely larger, never wrongly empty.
    ``bool`` is rejected explicitly because it would otherwise pass as an int.
    """
    if isinstance(max_age_seconds, bool) or not isinstance(max_age_seconds, (int, float)):
        return None

    window = float(max_age_seconds)
    if not math.isfinite(window) or window <= 0:
        return None

    return window


def _resolve_folder_cwd(slug: str, folder_records: list[dict[str, Any]], slug_to_cwd: dict[str, str]) -> tuple[str, bool]:
    """Return the project cwd shared by every session in one project folder, and whether it is only the raw slug.

    Prefers the live registry's exact cwd for the slug (so history merges into
    the live panel), then any sibling transcript's own cwd, and only if neither
    exists falls back to the raw slug.
    """
    if slug.lower() in slug_to_cwd:
        return slug_to_cwd[slug.lower()], False

    for record in folder_records:
        if record['cwd']:
            return record['cwd'], False

    return _cwd_from_slug(slug), True


def kept_cwd(root: SessionRoot, path: Path) -> str:
    """Return the project cwd of a transcript that carries none, resolved as the History listing does.

    The root's registry names the folder's cwd first, then a sibling transcript
    of the same project folder (the head of at most ``_KEPT_SIBLINGS``, see
    :func:`transcript.head_cwd`), and only then the raw slug.
    """
    folder = path.parent
    slug_to_cwd: dict[str, str] = {}
    for record in list_sessions(root):
        slug_to_cwd.setdefault(cwd_to_slug(record['cwd']).lower(), record['cwd'])

    siblings: list[dict[str, Any]] = []
    if folder.name.lower() not in slug_to_cwd:
        try:
            candidates = [sibling for sibling in sorted(folder.glob('*.jsonl')) if sibling != path]
        except OSError:
            candidates = []
        for sibling in candidates[:_KEPT_SIBLINGS]:
            cwd = head_cwd(sibling)
            if cwd:
                siblings.append({'cwd': cwd})
                break

    return _resolve_folder_cwd(folder.name, siblings, slug_to_cwd)[0]


def history_record(path: Path, before_chunk: Callable[[], None] | None = None) -> dict[str, Any] | None:
    """Return the raw history record of the transcript at *path*, or None when it cannot be read.

    The caller stamps ``origin`` and ``origin_label`` and, for a session the
    live overview keeps, resets ``is_history``.  *before_chunk* is called
    before each chunk of every file read (the transcript and its subagents').
    """
    return _build_history_record(path, before_chunk)


def _build_history_record(path: Path, before_chunk: Callable[[], None] | None = None) -> dict[str, Any] | None:
    """Assemble one raw history record from a transcript, or None on failure.

    The ``cwd`` may be ``None`` here (a minimal transcript carries none); the
    caller fills it in per folder.  The caller also stamps ``origin`` and
    ``origin_label`` afterward - this function is path-based only and has no
    root to stamp with - mirroring how ``sessions.list_sessions`` stamps its
    own records after normalizing them.
    """
    try:
        state = history_state_for(path, before_chunk)
        # The cost covers the session's subagents too, exactly as for a live one -
        # also those it started in a worktree, filed under that worktree's folder.
        usage = session_usage(state.usage, past_subagent_usage(path, state.worktree_paths, before_chunk))
    except Exception:
        # Last-resort per-file isolation, mirroring build_snapshot: one bad
        # transcript must skip that entry, never blank the whole history list.
        return None

    return {
        'is_history': True,
        'alive': False,
        'has_transcript': True,
        'session_id': state.session_id,
        'cwd': state.cwd,
        'short_name': state.session_id[:8],
        'kind': 'interactive',
        # The app the transcript was last written by: a kept Claude Desktop
        # chat is recognized by it after its registry record is gone.
        'entrypoint': state.cli_entrypoint,
        'job_id': None,
        'remote_control': False,
        'native_status': None,
        'waiting_for': None,
        'child_count': 0,
        'host': None,
        'via_cli': False,
        'has_activity': state.age_seconds is not None,
        'last_entry_kind': None,
        'last_stop_reason': None,
        'api_error_kind': None,
        'api_error_status': None,
        'api_error_detail': None,
        'api_refusal_category': None,
        'api_refusal_explanation': None,
        # Everything that refines the label of a running session - a retry, a
        # usage limit's reset, a scheduled wakeup, how the turn ended or began -
        # describes a process a past session no longer has.
        'native_status_age_seconds': None,
        'rate_limit_type': None,
        'rate_limit_resets_in_seconds': None,
        'api_retry_attempt': None,
        'api_retry_max': None,
        'api_retry_offline': False,
        'api_retry_detail': None,
        'wakeup_in_seconds': None,
        'turn_end_signal': None,
        'turn_origin': None,
        # So do the commands it left running and the sessions its last reply points to.
        'background_tasks': [],
        'mentions': [],
        'pending_tool': False,
        'last_tool_name': None,
        'permission_mode': None,
        # The denial streak comes from the same full scan the CLI timeline does,
        # so a history entry - which reads only its tail - carries neither.
        'auto_denials_consecutive': 0,
        'auto_denials_total': 0,
        'model_id': state.model,
        'cli_version': state.cli_version,
        'git_branch': state.git_branch,
        'artifacts': [{'title': artifact.title, 'url': artifact.url} for artifact in state.artifacts],
        'usage': usage['usage'],
        'usage_by_model': usage['usage_by_model'],
        'usage_parts': usage['usage_parts'],
        'model_timeline': [],
        # The version each turn was written by needs the full incremental scan a
        # live session gets; a history entry reads only its tail, so the current
        # version above is known but its upgrade history is not.
        'cli_timeline': [],
        'title': state.title,
        'subagents_running': 0,
        'subagents_done': 0,
        'subagents_labels': [],
        # A past session has no process, so nothing here can predate one.
        'process_age_seconds': None,
        'age_seconds': state.age_seconds,
    }


def _cwd_from_slug(slug: str) -> str:
    """Fallback project label when a transcript carries no ``cwd`` of its own.

    The slug is a lossy transform of the original path (every non-alphanumeric
    character became a hyphen), so it cannot be reversed to the real directory.
    It is returned verbatim as a stable, if unlovely, grouping key so sessions
    in the same project folder still group together.
    """
    return slug
