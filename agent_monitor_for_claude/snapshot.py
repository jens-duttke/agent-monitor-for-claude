"""
Snapshot
========

Assembles the raw session data the UI consumes.  This module reads the local
sources (session registry, transcripts, processes, subagents, and the context
window size from Claude Code's cached model catalog) and returns a
flat list of raw per-session records.  It performs no status classification,
label formatting, grouping or sorting - all of that derivation lives in the UI
(``agent_monitor_for_claude/ui/logic.js``).  Python's role is purely to provide
data and to keep conversation content out of it.

Every session root (the install on this machine, plus - on a Windows host - one
per running WSL distro; see ``roots.session_roots``) is assembled here: each
record carries its root's ``origin``/``origin_label`` through untouched, and
liveness is probed per root kind - ``process_probe.probe_all`` for the local
root, whichever system it runs on, ``wsl.probe_wsl_sessions`` for a WSL root -
so a pid from one root is never looked up against another root's process
table.

Everything returned is JSON-serializable and free of conversation content.
"""
from __future__ import annotations

import os
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from .background_scans import completed_background_scans, pause_background_scans, wait_for_readers
from .cli_install import installed_version
from .last_seen import note_alive, prune_last_seen, seconds_since_alive
from .model_catalog import context_window
from .paths import (
    SessionRoot, TranscriptIndex, cwd_to_slug, find_transcript, folder_has_transcript, is_session_id, project_folders, sessions_dir, transcript_path,
)
from .plugin_servers import server_commands
from .process_probe import ProcessInfo, probe_all
from .procinfo import ChildProcess
from .roots import session_roots
from .sessions import list_sessions
from .settings import current_settings
from .subagents import SubagentInfo, count_subagents
from .transcript import (
    AgentLaunch, BackgroundTask, MessageEvent, ToolCall, TranscriptState, edited_files, full_texts, head_cwd, hook_failures, media_image, media_index,
    prune_scan_cache, session_steps, state_for,
)
from .usage_parts import UsageScan, session_usage
from .worktrees import located_transcripts, prune_worktree_cache, resolve_worktree
from .wsl import probe_wsl_sessions

__all__ = [
    'build_snapshot', 'live_or_recent_ids', 'pin_status', 'registry_fingerprint', 'session_activity', 'session_hook_failures', 'session_media', 'session_media_image',
    'session_texts',
]

# How far back the worked intervals reach on the snapshot.  The messages go out
# whole (the scan keeps the newest ones); the graph narrows them to its window.
_RECENT_WINDOW_SECONDS = 24 * 3600

# The prefix a message names another session's messaging address with.
_SOCKET_PEER_PREFIX = 'uds:'

# How long a root missing from the polls keeps the records it listed last in the
# prune (see _prune_caches); origin -> (monotonic time listed, its pairs).
_ROOT_GRACE_SECONDS = 300.0
_listed_roots: dict[str, tuple[float, list[tuple[SessionRoot, dict[str, Any]]]]] = {}
_listed_roots_lock = threading.Lock()

# How long a root's last good liveness reading stands in for a probe that failed
# (see _probe_map); origin -> (monotonic time read, pid -> ProcessInfo).
_PROBE_REUSE_SECONDS = 10.0
_last_probes: dict[str, tuple[float, dict[int, ProcessInfo]]] = {}
_last_probes_lock = threading.Lock()

# The most kept session ids one call honours, and how long a kept id whose
# transcript was not found waits before the roots are searched for it again;
# session id -> (the root and transcript found, or None; monotonic time looked).
_MAX_KEEP = 200
_KEEP_RETRY_SECONDS = 60.0
_keep_lookup: dict[str, tuple[tuple[SessionRoot, Path] | None, float]] = {}
_keep_lookup_lock = threading.Lock()

# A kept session's record is rebuilt only when its transcript changed; session id ->
# (transcript mtime_ns, size, monotonic time built, record or None when it could
# not be built).  The age counts on from the build.  The builds run on one
# background thread: session id -> the (root, transcript, mtime_ns, size) to
# build from, the thread while one runs, and how many builds have stored a
# result (it leads the fingerprint, as a finished build changes the snapshot).
_keep_records: dict[str, tuple[int, int, float, dict[str, Any] | None]] = {}
_keep_pending: dict[str, tuple[SessionRoot, Path, int, int]] = {}
_keep_worker: threading.Thread | None = None
_keep_builds_done = 0
_keep_records_lock = threading.Lock()


def build_snapshot(graph: bool = False, keep: object = None) -> dict[str, Any]:
    """Return the raw session overview as a flat list of per-session records, across every session root.

    Each session's subagents, the tools it called and its messages fill only
    the connection graph and an agent's details, and with every agent a session
    ever ran they are most of the snapshot's size - so they are filled in only
    when *graph* asks for them, and empty otherwise.

    *keep* lists session ids the overview holds on to however long ago they
    ended, and even without a registry record (pinned sessions and members of a
    Claude Desktop group): each one the regular pass did not emit is built from
    its transcript, like a History record, and marked ``kept``.
    """
    with pause_background_scans():
        return _build_snapshot(graph, _keep_ids(keep))


def _build_snapshot(graph: bool, keep: list[str]) -> dict[str, Any]:
    """Assemble :func:`build_snapshot`'s result."""
    sessions: list[dict[str, Any]] = []

    index = TranscriptIndex()
    listed: set[str] = set()
    pairs = _collect_pairs(index, listed)
    probe_map = _probe_map(pairs)
    peers = _peer_index(pairs, probe_map)
    desktop_ids = _desktop_index(pairs, probe_map)

    for root, record in _one_record_per_session(pairs, probe_map):
        try:
            session = _build_session_record(root, record, probe_map, peers, index, graph, desktop_ids)
        except Exception:
            # Last-resort per-record isolation: the individual readers already
            # degrade gracefully, but an unforeseen failure on one record must
            # skip that record, never blank the entire overview.
            continue

        if session is not None:
            sessions.append(session)

    _prune_caches(pairs, listed)
    sessions.extend(_kept_records(keep, {session['session_id']: session['alive'] for session in sessions}))

    return {
        'generated_at': datetime.now().astimezone().isoformat(timespec='seconds'),
        'sessions': sessions,
    }


def _build_session_record(
    root: SessionRoot, record: dict[str, Any], probe_map: dict[tuple[str, int], ProcessInfo], peers: dict[tuple[str, str], tuple[str, str]],
    index: TranscriptIndex, graph: bool = False, desktop_ids: dict[tuple[str, str], str] | None = None,
) -> dict[str, Any] | None:
    """Assemble one raw session record, or None when an ended session is dropped.

    A record whose root failed to probe (see ``_probe_map``) has no entry in
    *probe_map*; the resulting ``KeyError`` is caught by ``build_snapshot``'s
    own per-record guard, which drops just this record - the same outcome as
    a session whose process turned out not alive.
    """
    info = probe_map[(record['origin'], record['pid'])]
    if info.alive:
        note_alive(record['origin'], record['session_id'])
    elif _ended_long_ago(root, record, index):
        return None

    transcript_state = state_for(root, record['session_id'], record['cwd'])

    # A process that ended long ago has nothing worth showing; drop it here so
    # the UI never has to know about the retention policy.
    if not info.alive and not _include_ended(transcript_state.age_seconds, seconds_since_alive(record['origin'], record['session_id'])):
        return None

    # A session that switched into worktrees filed the agents it started there under their project folders.
    worktree_cwds = (record.get('worktree_cwd') or '', *transcript_state.worktree_paths)
    subagents = count_subagents(root, record['session_id'], record['cwd'], worktree_cwds)
    process_age = _seconds_since_ms(record['started_at'])
    api_retry = transcript_state.api_retry

    # Subagents run in-process, so one cannot outlive its session: a "running"
    # agent under a dead process is a phantom the recent window has yet to
    # clear, and its file age must not make an ended session look freshly
    # active.  An agent file last written before the live process started is
    # the same phantom under a new process - the session was reopened after
    # the process that ran the agent ended.  The same reading the UI applies
    # to the running *count* after a force-stopped turn or a reopen.
    subagent_age = subagents.running_age if info.alive and not _older_than_process(subagents.running_age, process_age) else None

    # The session's spend is its own transcript plus every subagent's.
    usage = session_usage(_main_usage(transcript_state), subagents.usage_by_type)

    return {
        'pid': record['pid'],
        'session_id': record['session_id'],
        'cwd': record['cwd'],
        'worktree_cwd': record.get('worktree_cwd'),
        'worktree_branch': record.get('worktree_branch'),
        'short_name': record['name'],
        'kind': record['kind'],
        'entrypoint': record.get('entrypoint'),
        'job_id': record.get('job_id'),
        'remote_control': record['remote_control'],
        'native_status': record['native_status'],
        'native_status_age_seconds': _seconds_since_ms(record.get('native_status_since')),
        'waiting_for': record['waiting_for'],
        'process_version': record.get('process_version'),
        # Beside every record of the root, not once per snapshot: the UI decides
        # per session whether it applies (only the CLI runs the native install).
        'installed_version': installed_version(root),
        'origin': record['origin'],
        'origin_label': record['origin_label'],
        'alive': info.alive,
        'child_count': info.child_count,
        'child_processes': [_child_record(child) for child in info.children],
        'host': info.host,
        'via_cli': info.via_cli,
        'has_transcript': transcript_state.has_transcript,
        'has_activity': transcript_state.last_timestamp is not None,
        'last_entry_kind': transcript_state.last_entry_kind,
        'last_stop_reason': transcript_state.last_stop_reason,
        'api_error_kind': transcript_state.api_error_kind,
        'api_error_status': transcript_state.api_error_status,
        'api_error_detail': transcript_state.api_error_detail,
        'api_refusal_category': transcript_state.api_refusal_category,
        'api_refusal_explanation': transcript_state.api_refusal_explanation,
        'rate_limit_type': transcript_state.rate_limit_type,
        'rate_limit_resets_in_seconds': _seconds_until(transcript_state.rate_limit_resets_at),
        'api_retry_attempt': api_retry.attempt if api_retry else None,
        'api_retry_max': api_retry.max_attempts if api_retry else None,
        'api_retry_offline': bool(api_retry and api_retry.offline),
        'api_retry_detail': api_retry.detail if api_retry else None,
        'wakeup_in_seconds': _seconds_until(transcript_state.wakeup_at),
        'turn_end_signal': transcript_state.turn_end_signal,
        'turn_origin': transcript_state.turn_origin,
        'pending_tool': transcript_state.pending_tool,
        'last_tool_name': transcript_state.last_tool_name,
        'permission_mode': transcript_state.permission_mode,
        'auto_denials_consecutive': transcript_state.auto_denials_consecutive,
        'auto_denials_total': transcript_state.auto_denials_total,
        'model_id': transcript_state.model,
        'cli_version': transcript_state.cli_version,
        'git_branch': transcript_state.git_branch,
        'effort': transcript_state.effort,
        'speed': transcript_state.speed,
        'context_tokens': transcript_state.context_tokens,
        'context_window': context_window(root, transcript_state.context_model),
        'cache_ttl_seconds': transcript_state.cache_ttl_seconds,
        'cache_expires_in_seconds': _seconds_until(transcript_state.cache_expires_at),
        'budget_used': transcript_state.budget_used,
        'budget_total': transcript_state.budget_total,
        'queued': transcript_state.queued,
        'plan_step': transcript_state.plan_step,
        'plan_total': transcript_state.plan_total,
        'hook_errors': [
            {'hook': error.hook, 'exit_code': error.exit_code, 'count': error.count, 'message': error.message}
            for error in transcript_state.hook_errors
        ],
        'current_tool': _tool_call_record(transcript_state.current_tool),
        'current_tool_age_seconds': _seconds_since(transcript_state.current_tool_at),
        'last_reply': transcript_state.last_reply,
        'mentions': _mentioned_sessions(transcript_state.mentions, record, desktop_ids or {}),
        'background_tasks': [_background_task_record(task) for task in transcript_state.background_tasks],
        'plan_items': [{'text': item.text, 'status': item.status} for item in transcript_state.plan_items],
        'lines_added': transcript_state.lines_added,
        'lines_removed': transcript_state.lines_removed,
        'work_intervals': _recent_intervals(transcript_state.work_intervals),
        'turn_open_seconds': _seconds_since(transcript_state.turn_open_since),
        **(_graph_fields(transcript_state, subagents, record['origin'], peers) if graph else {'messages': [], 'tools': [], 'agents': []}),
        'artifact_count': transcript_state.artifact_count,
        'pr_links': [
            {'repository': link.repository, 'number': link.number, 'url': link.url}
            for link in transcript_state.pr_links
        ],
        'artifacts': [{'title': artifact.title, 'url': artifact.url} for artifact in transcript_state.artifacts],
        'files_edited': transcript_state.files_edited,
        'compactions': transcript_state.compactions,
        'usage': usage['usage'],
        'usage_by_model': usage['usage_by_model'],
        'usage_parts': usage['usage_parts'],
        'model_timeline': transcript_state.model_timeline or [],
        'cli_timeline': transcript_state.cli_timeline or [],
        'title': transcript_state.title,
        # A subagent whose first scan is still running is missing from the sum,
        # so the cost is unknown until it lands, just like the session's own.
        'scan_pending': transcript_state.scan_pending or subagents.usage_pending,
        'subagents_running': subagents.running,
        'subagents_done': subagents.recent_done,
        'subagents_labels': list(subagents.labels),
        'workflows': [
            {'run_id': workflow.run_id, 'total': workflow.total, 'done': workflow.done, 'active': workflow.active}
            for workflow in subagents.workflows
        ],
        'process_age_seconds': process_age,
        'age_seconds': _display_age(transcript_state.age_seconds, subagent_age, process_age),
    }


def session_texts(root: SessionRoot, session_id: str, cwd: str) -> dict[str, Any] | None:
    """Return the call the session runs or waits on and its last reply, both whole, or None without a transcript.

    The snapshot cuts them to a display length for every session; the details
    ask for this for the one session they show.
    """
    state = full_texts(root, session_id, cwd)
    if state is None:
        return None

    return {'current_tool': _tool_call_record(state.current_tool), 'last_reply': state.last_reply}


def session_activity(root: SessionRoot, session_id: str, cwd: str) -> dict[str, Any] | None:
    """Return the session's newest steps - its tool calls with their inputs and results, its replies - or None without a transcript.

    ``partial`` says that older steps were left out of a long conversation.
    """
    path = transcript_path(root, session_id, cwd)
    if not path.is_file():
        return None

    steps, partial = session_steps(path)
    return {'steps': steps, 'partial': partial}


# The files a session wrote listed beside its images, at most.
_MAX_MEDIA_FILES = 100


def session_media(root: SessionRoot, session_id: str, cwd: str) -> dict[str, Any] | None:
    """Return the images in the session's own transcript, newest first, and the files it wrote, or None without a transcript.

    Read on request, for the session the details show (see :func:`transcript.media_index`);
    the files come from the full scan's record of its file-writing tool calls.
    """
    path = transcript_path(root, session_id, cwd)
    if not path.is_file():
        return None

    return {'images': media_index(path), 'files': list(edited_files(root, session_id, cwd))[:_MAX_MEDIA_FILES]}


def session_hook_failures(root: SessionRoot, session_id: str, cwd: str) -> list[dict[str, Any]] | None:
    """Return the session's failed hooks, newest first (see :func:`transcript.hook_failures`), or None without a transcript."""
    path = transcript_path(root, session_id, cwd)
    if not path.is_file():
        return None

    return hook_failures(path)


def session_media_image(root: SessionRoot, session_id: str, cwd: str, media_id: str) -> dict[str, str] | None:
    """Return one image :func:`session_media` listed, or None."""
    path = transcript_path(root, session_id, cwd)
    if not path.is_file():
        return None

    return media_image(path, media_id)


def _tool_call_record(call: ToolCall | None) -> dict[str, Any] | None:
    """The call a session runs or waits on, as plain values."""
    if call is None:
        return None

    return {
        'tool': call.tool, 'text': call.text, 'detail': call.detail,
        'questions': [{'text': question.text, 'options': list(question.options)} for question in call.questions],
    }


def _graph_fields(
    transcript_state: TranscriptState, subagents: SubagentInfo, origin: str, peers: dict[tuple[str, str], tuple[str, str]],
) -> dict[str, Any]:
    """What only the connection graph needs of a session: its messages, the tools it called, and every subagent."""
    return {
        'messages': _recent_messages(transcript_state.messages, origin, peers),
        'tools': _tool_records(transcript_state.tool_uses),
        'agents': [
            {
                'id': agent.agent_id, 'type': agent.agent_type, 'description': agent.description, 'running': agent.running,
                'age_seconds': agent.age, 'parent_id': agent.parent_id, 'workflow': agent.workflow,
                'skill': agent.skill, 'usage_by_model': agent.usage_by_model,
                'started_seconds': _seconds_since(agent.started_at), 'tool_calls': agent.tool_calls,
                'lines_added': agent.lines_added, 'lines_removed': agent.lines_removed, 'tools': _tool_records(agent.tools),
                **_launch_record(transcript_state.agent_launches.get(agent.agent_id)),
            }
            for agent in subagents.agents
        ],
    }


def _tool_records(uses: dict[str, tuple[int, float | None, int]]) -> list[dict[str, Any]]:
    """Each tool a conversation called, with how often, how long ago it last did, and how often it failed."""
    return [
        {'name': name, 'calls': calls, 'age_seconds': _seconds_since(last), 'failed': failed}
        for name, (calls, last, failed) in sorted(uses.items())
    ]


def _launch_record(launch: AgentLaunch | None) -> dict[str, str]:
    """How a subagent was started (``foreground``, ``background``, ``skill``; ``''`` when unknown) and the effort it asked for."""
    if launch is None:
        return {'launch': '', 'effort': ''}

    return {'launch': launch.mode, 'effort': launch.effort}


def _background_task_record(task: BackgroundTask) -> dict[str, Any]:
    """One command the session left running; ``expires_in_seconds`` is None for one without a lifetime, and negative once it ran out."""
    return {
        'label': task.label, 'age_seconds': _seconds_since(task.started_at), 'expires_in_seconds': _seconds_until(task.expires_at),
    }


def _desktop_index(pairs: list[tuple[SessionRoot, dict[str, Any]]], probe_map: dict[tuple[str, int], ProcessInfo]) -> dict[tuple[str, str], str]:
    """Map each session's Claude Desktop id, per origin, to its session id.

    When several records carry one Desktop id, a live one wins over an ended
    one, then the one started last.
    """
    def rank(pair: tuple[SessionRoot, dict[str, Any]]) -> tuple[bool, float]:
        info = probe_map.get((pair[1]['origin'], pair[1]['pid']))
        return bool(info and info.alive), pair[1]['started_at'] or 0

    index: dict[tuple[str, str], str] = {}
    for _, record in sorted(pairs, key=rank, reverse=True):
        if record.get('host_session_id'):
            index.setdefault((record['origin'], record['host_session_id']), record['session_id'])

    return index


def _mentioned_sessions(mentions: tuple[str, ...], record: dict[str, Any], desktop_ids: dict[tuple[str, str], str]) -> list[str]:
    """The session ids of the Desktop sessions the last reply links to; one the registry does not know, or the session itself, is left out."""
    known = (desktop_ids.get((record['origin'], mention)) for mention in mentions)
    return [session_id for session_id in dict.fromkeys(known) if session_id and session_id != record['session_id']]


def _child_record(child: ChildProcess) -> dict[str, Any]:
    """One background process as the UI reads it; ``age_seconds`` is None when its start is unknown."""
    return {'pid': child.pid, 'parent': child.parent, 'name': child.name, 'age_seconds': _seconds_since(child.started_at)}


def _seconds_since(moment: float | None) -> float | None:
    """Seconds since *moment* (POSIX), never negative; None when unknown."""
    if moment is None:
        return None

    return max(0.0, time.time() - moment)


def _recent_intervals(intervals: tuple[tuple[float, float], ...]) -> list[list[float]]:
    """The worked intervals of the last day, each as ``[seconds ago it started, seconds ago it ended]``."""
    now = time.time()
    return [[max(0.0, now - start), max(0.0, now - end)] for start, end in intervals if now - end <= _RECENT_WINDOW_SECONDS]


def _recent_messages(messages: tuple[MessageEvent, ...], origin: str, peers: dict[tuple[str, str], tuple[str, str]]) -> list[dict[str, Any]]:
    """The session's messages, each with how long ago it was.

    A message to or from another session names it by its messaging address or
    by a name it went by; one that *peers* knows is reported under that
    session's id instead, so the UI can draw it to the session.  The address
    itself never reaches the snapshot.
    """
    now = time.time()
    records: list[dict[str, Any]] = []
    for event in messages:
        peer, label = event.peer, event.label
        known = None if event.handback else _peer_key(origin, peer)
        if known is not None and known in peers:
            peer, name = peers[known]
            label = label or name
        elif peer.startswith(_SOCKET_PEER_PREFIX):
            # An address that names no current session says nothing to the reader.
            peer = label or ''
        if not peer:
            continue
        records.append({
            'direction': event.direction, 'peer': peer, 'label': label, 'handback': event.handback, 'outcome': event.outcome,
            'age_seconds': max(0.0, now - event.at),
        })

    return records


def _peer_index(pairs: list[tuple[SessionRoot, dict[str, Any]]], probe_map: dict[tuple[str, int], ProcessInfo]) -> dict[tuple[str, str], tuple[str, str]]:
    """Map each session's messaging address and names, per origin, to its ``(session_id, name)``.

    A live session is indexed first, so a name an ended session also carried
    resolves to the one still running.
    """
    def alive(pair: tuple[SessionRoot, dict[str, Any]]) -> bool:
        info = probe_map.get((pair[1]['origin'], pair[1]['pid']))
        return bool(info and info.alive)

    index: dict[tuple[str, str], tuple[str, str]] = {}
    for _, record in sorted(pairs, key=lambda pair: not alive(pair)):
        target = (record['session_id'], record['name'])
        keys = [record['name'], *record.get('former_names', ())]
        if record.get('messaging_socket'):
            keys.append(_SOCKET_PEER_PREFIX + record['messaging_socket'])
        for key in keys:
            peer_key = _peer_key(record['origin'], key)
            if peer_key is not None:
                index.setdefault(peer_key, target)

    return index


def _peer_key(origin: str, peer: str) -> tuple[str, str] | None:
    """The index key of a peer as a message names it: an address as written, a name case-insensitively."""
    if not peer:
        return None

    return (origin, peer if peer.startswith(_SOCKET_PEER_PREFIX) else peer.casefold())



def live_or_recent_ids() -> set[str]:
    """Return the session ids the live snapshot currently retains, across every session root.

    A session is retained when its process is alive, or when it ended recently
    enough to still be shown - the same liveness-and-retention rule
    ``build_snapshot`` applies (see ``_include_ended``).  History dedupes against
    exactly this set, so a session shows in exactly one view: one the live
    overview drops (dead and older than the retention window) is left for the
    history listing instead of vanishing from both because a stale, un-pruned
    registry record still names it.
    """
    index = TranscriptIndex()
    pairs = _collect_pairs(index)
    probe_map = _probe_map(pairs)

    ids: set[str] = set()
    for root, record in _one_record_per_session(pairs, probe_map):
        info = probe_map.get((record['origin'], record['pid']))
        if info is not None and info.alive:
            note_alive(record['origin'], record['session_id'])
            ids.add(record['session_id'])
            continue

        if _ended_long_ago(root, record, index):
            continue

        age = state_for(root, record['session_id'], record['cwd']).age_seconds
        if _include_ended(age, seconds_since_alive(record['origin'], record['session_id'])):
            ids.add(record['session_id'])

    return ids


def registry_fingerprint(keep: object = None) -> str:
    """Return a cheap change fingerprint of the session registry and transcripts, across every session root.

    Built from registry records (origin, pid, session, native status) and each
    transcript's mtime and size - one directory listing per project folder (see
    :class:`~agent_monitor_for_claude.paths.TranscriptIndex`), no transcript
    parsing and no process probing.  The UI polls this every second and only
    requests a full snapshot when the fingerprint changes, which keeps idle
    cost minimal while reacting to real changes within about a second.  Each
    part is prefixed with its root's ``origin`` so the same pid or session id
    reused across two roots (a local process and an unrelated WSL one) never
    collapses two different parts into one, and roots are visited in
    ``session_roots()`` order (the local root first, WSL distros sorted) for a
    fingerprint that is stable across polls when nothing changed.

    The count of finished background scans leads it: a large transcript's
    first scan completes without the file changing, and the snapshot that
    reported it as pending is outdated from that moment on.  The count of
    finished kept-record builds follows for the same reason, and each kept id
    (see :func:`build_snapshot`) whose transcript is found adds its time and size.
    """
    with _keep_records_lock:
        kept_builds = _keep_builds_done
    parts: list[str] = [f'scans:{completed_background_scans()}', f'kept:{kept_builds}']
    index = TranscriptIndex()
    with pause_background_scans():
        for root, record in _collect_pairs(index):
            transcript = index.stat(root, record['session_id'], record['cwd'])
            transcript_mark = f'{transcript[0]}:{transcript[1]}' if transcript is not None else '-'
            parts.append(
                f"{root.origin}:{record['pid']}:{record['session_id']}:{record['native_status']}:"
                f"{record['waiting_for']}:{record['remote_control']}:{transcript_mark}"
            )

        for session_id, _, _, mtime_ns, size in _kept_transcripts(_keep_ids(keep)):
            parts.append(f'keep:{session_id}:{mtime_ns}:{size}')

    return '|'.join(parts)


def _keep_ids(keep: object) -> list[str]:
    """Return the session ids of *keep* that may be kept: UUID strings only, each once, at most ``_MAX_KEEP``."""
    if not isinstance(keep, (list, tuple)):
        return []

    ids: list[str] = []
    for value in keep:
        if is_session_id(value) and value not in ids:
            ids.append(value)
            if len(ids) >= _MAX_KEEP:
                break

    return ids


def pin_status(refs: object) -> dict[str, str]:
    """Return, per pinned session id, whether its transcript is ``present``, ``missing`` or ``unknown``.

    ``missing`` is reported only when the pin's own root is among the reachable
    roots and holds no transcript for it; a pin whose root is not listed (a
    stopped WSL distribution) is ``unknown``, and no filesystem access ever
    reaches a root that is not listed.  A session any listed root's registry
    names is ``present`` whether or not it wrote a transcript yet.

    Parameters
    ----------
    refs : object
        A list of ``{id, origin}`` pins; anything else, a non-UUID id and an
        entry without a string origin are skipped, at most ``_MAX_KEEP`` kept.
    """
    if not isinstance(refs, (list, tuple)):
        return {}

    pins: dict[str, str] = {}
    for ref in refs:
        if len(pins) >= _MAX_KEEP:
            break
        if not isinstance(ref, dict):
            continue
        session_id = ref.get('id')
        origin = ref.get('origin')
        if is_session_id(session_id) and isinstance(origin, str) and session_id not in pins:
            pins[session_id] = origin

    roots = session_roots()
    listed_origins = {root.origin for root in roots}
    folders_by_origin: dict[str, list[Path]] = {}
    unreadable_origins: set[str] = set()
    registered: set[str] = set()
    for root in roots:
        registered.update(record['session_id'] for record in list_sessions(root))
        folders = project_folders(root)
        if folders is None:
            unreadable_origins.add(root.origin)
        else:
            folders_by_origin[root.origin] = folders

    status: dict[str, str] = {}
    for session_id, origin in pins.items():
        if session_id in registered:
            status[session_id] = 'present'
            continue

        found, readable = _transcript_in_roots(session_id, folders_by_origin)
        if found:
            status[session_id] = 'present'
        elif origin in listed_origins and readable and not unreadable_origins:
            status[session_id] = 'missing'
        else:
            status[session_id] = 'unknown'

    return status


def _transcript_in_roots(session_id: str, folders_by_origin: dict[str, list[Path]]) -> tuple[bool, bool]:
    """Return ``(found, fully_read)`` for *session_id* across the already listed project folders."""
    fully_read = True
    for folders in folders_by_origin.values():
        for folder in folders:
            has_it = folder_has_transcript(folder, session_id)
            if has_it:
                return True, True
            if has_it is None:
                fully_read = False

    return False, fully_read


def _kept_transcripts(keep: list[str]) -> list[tuple[str, SessionRoot, Path, int, int]]:
    """Return each kept id with the root, transcript, mtime (ns) and size it was found with, searching the roots in order.

    A lookup that found nothing is repeated only after ``_KEEP_RETRY_SECONDS``;
    one that found a file is trusted until the file is gone.  A location on a
    root that is not listed now (a stopped WSL distribution) is neither stat'ed
    nor searched for again - touching its share would start the distribution -
    but stays cached, so it is back as soon as its root is.  Ids no longer
    kept are dropped from the caches.  The lock covers the cache only, never a
    search of the roots.
    """
    now = time.monotonic()
    roots = session_roots()
    listed_origins = {root.origin for root in roots}
    found: list[tuple[str, SessionRoot, Path, int, int]] = []

    with _keep_lookup_lock:
        for session_id in [known for known in _keep_lookup if known not in keep]:
            del _keep_lookup[session_id]
        cache = dict(_keep_lookup)

    with _keep_records_lock:
        for session_id in [known for known in _keep_records if known not in keep]:
            del _keep_records[session_id]
        for session_id in [known for known in _keep_pending if known not in keep]:
            del _keep_pending[session_id]

    for session_id in keep:
        cached = cache.get(session_id)
        location: tuple[SessionRoot, Path] | None = None
        if cached is not None:
            location, looked_at = cached
            if location is None and now - looked_at < _KEEP_RETRY_SECONDS:
                continue
            if location is not None and location[0].origin not in listed_origins:
                continue

        stat = _stat_transcript(location[1]) if location is not None else None
        if stat is None:
            location = _locate_kept(roots, session_id)
            stat = _stat_transcript(location[1]) if location is not None else None
            with _keep_lookup_lock:
                _keep_lookup[session_id] = (location if stat is not None else None, now)

        if location is not None and stat is not None:
            found.append((session_id, location[0], location[1], stat[0], stat[1]))

    return found


def _locate_kept(roots: list[SessionRoot], session_id: str) -> tuple[SessionRoot, Path] | None:
    """Return the root and transcript a kept session is built from, or None when no listed root holds one.

    Claude Desktop keeps a host copy of the chats it runs inside WSL in a folder
    of its own (``projects/ssh-<id>/``), so one session can be found under two
    roots.  As in the History listing, the copy in the folder Claude Code's slug
    names for the session's cwd is the original and wins; otherwise the first
    root's copy is kept.
    """
    candidates: list[tuple[SessionRoot, Path]] = []
    for root in roots:
        path = find_transcript(root, session_id)
        if path is not None:
            candidates.append((root, path))

    if len(candidates) > 1:
        for root, path in candidates:
            cwd = head_cwd(path)
            if cwd and cwd_to_slug(cwd).lower() == path.parent.name.lower():
                return root, path

    return candidates[0] if candidates else None


def _stat_transcript(path: Path) -> tuple[int, int] | None:
    """Return a transcript's mtime (ns) and size, or None when it is gone."""
    try:
        stat = path.stat()
    except OSError:
        return None

    return stat.st_mtime_ns, stat.st_size


def _kept_records(keep: list[str], emitted: dict[str, bool]) -> list[dict[str, Any]]:
    """Return the records of the kept ids the regular pass did not emit, built from their transcripts.

    *emitted* maps each id the regular pass emitted to whether its process is
    alive.  A record is built on a background thread (see :func:`_kept_record`),
    so a kept id appears once its build has finished; the fingerprint changes
    then.  For a kept id the regular pass still emits as ended, the build is
    queued already, so its record is ready when the session ages out of the
    regular pass and the session never drops out of the list in between.
    """
    records: list[dict[str, Any]] = []
    for session_id, root, path, mtime_ns, size in _kept_transcripts(keep):
        if session_id in emitted:
            if not emitted[session_id]:
                _kept_record(session_id, root, path, mtime_ns, size)
            continue

        record = _kept_record(session_id, root, path, mtime_ns, size)
        if record is not None:
            records.append(record)

    return records


def _kept_record(session_id: str, root: SessionRoot, path: Path, mtime_ns: int, size: int) -> dict[str, Any] | None:
    """Return one kept session's record from the memo, queueing a build when its transcript changed.

    A build reads the whole transcript and its subagents, which for a large
    session would hold the snapshot for seconds - so it runs on the builder
    thread, and until it has finished the record built last is handed out
    (none before the first build).
    """
    now = time.monotonic()
    job = (root, path, mtime_ns, size)
    with _keep_records_lock:
        memo = _keep_records.get(session_id)
        if memo is None or memo[0] != mtime_ns or memo[1] != size:
            if _keep_pending.get(session_id) != job:
                _keep_pending[session_id] = job
            if _keep_worker is None:
                _start_keep_worker()

    if memo is None or memo[3] is None:
        return None

    record = dict(memo[3])
    if record['age_seconds'] is not None:
        record['age_seconds'] += now - memo[2]

    return record


def _start_keep_worker() -> None:
    """Start the builder thread; the caller holds ``_keep_records_lock`` and has seen no builder running."""
    global _keep_worker

    _keep_worker = threading.Thread(target=_build_kept_records, name='kept-records', daemon=True)
    _keep_worker.start()


def _build_kept_records() -> None:
    """Build the queued kept records one by one until none is left (the builder thread)."""
    global _keep_worker

    try:
        _build_queued_kept_records()
    finally:
        # Whatever ended the loop, a later queued job must be able to start a new builder - and one queued
        # between the loop's last look and this lock must not be stranded, so it starts that builder here.
        with _keep_records_lock:
            if _keep_worker is threading.current_thread():
                _keep_worker = None
                if _keep_pending:
                    _start_keep_worker()


def _build_queued_kept_records() -> None:
    """Build the queued kept records one by one until none is left, isolating each build."""
    global _keep_builds_done

    while True:
        with _keep_records_lock:
            if not _keep_pending:
                return
            session_id, job = next(iter(_keep_pending.items()))

        # A distro that stopped since the job was queued is not woken to read it; the next snapshot queues it again if it returns.
        if job[0].origin not in {root.origin for root in session_roots()}:
            with _keep_records_lock:
                if _keep_pending.get(session_id) == job:
                    del _keep_pending[session_id]
            continue

        try:
            # A snapshot being built waits for nothing; the build waits for it, before the read and at every chunk of it.
            wait_for_readers()
            record = _build_kept_record(job[0], job[1])
        except Exception:
            # Last-resort isolation, like build_snapshot's per record.
            record = None

        with _keep_records_lock:
            # Dropped from the keep set, or queued again for a newer file, meanwhile.
            if _keep_pending.get(session_id) != job:
                continue
            del _keep_pending[session_id]
            _keep_records[session_id] = (job[2], job[3], time.monotonic(), record)
            _keep_builds_done += 1


def _build_kept_record(root: SessionRoot, path: Path) -> dict[str, Any] | None:
    """Return the record of a kept session built from its transcript, like a History record, or None when it cannot be read."""
    from .history import history_record, kept_cwd  # imported here: history imports snapshot, so a module-level import is a cycle

    # The builder yields to a snapshot at every chunk it reads, as the first full scan does (see wait_for_readers).
    record = history_record(path, wait_for_readers)
    if record is None:
        return None

    if not record['cwd']:
        record['cwd'] = kept_cwd(root, path)
    record['origin'] = root.origin
    record['origin_label'] = root.label
    record['is_history'] = False
    record['kept'] = True

    return record


def _collect_pairs(index: TranscriptIndex, listed: set[str] | None = None) -> list[tuple[SessionRoot, dict[str, Any]]]:
    """Return (root, record) for every session across every currently available root.

    A root whose registry listing raises an unexpected error is skipped
    entirely - its sessions are simply absent from this poll, never blanking
    the other roots' sessions (the same last-resort isolation ``build_snapshot``
    applies per record, one level up).

    A session working in a git worktree is filed back under the project it was
    launched in here (see :mod:`worktrees`), so every caller - the snapshot,
    the change fingerprint, the history dedupe - finds its files alike.
    *index* is the caller's listing of the project folders for this poll.
    *listed*, when given, receives the origin of every root whose registry was
    read - an empty one included, an unreadable one not.
    """
    pairs: list[tuple[SessionRoot, dict[str, Any]]] = []
    for root in session_roots():
        try:
            records = list_sessions(root)
        except Exception:
            continue

        # list_sessions answers an unreadable registry with no records too; only
        # a readable one says its sessions are really gone.
        if listed is not None and (records or os.path.isdir(sessions_dir(root))):
            listed.add(root.origin)
        pairs.extend((root, _resolve_worktree_safely(root, record, index)) for record in records)

    return pairs


def _prune_caches(pairs: list[tuple[SessionRoot, dict[str, Any]]], listed: set[str]) -> None:
    """Evict every per-session cache entry of sessions no longer in the registry, so none grows over a long-running monitor.

    A root this poll did not list (*listed* names the ones it did) - a WSL
    listing that failed once, a share that dropped for a second - keeps the
    records it listed last for
    ``_ROOT_GRACE_SECONDS``: otherwise one such poll threw away every scan of
    it, and its large transcripts were read in full again on its return.
    """
    pairs = _with_recently_listed(pairs, listed)
    prune_worktree_cache((root.origin, record['session_id'], record.get('worktree_cwd') or record['cwd']) for root, record in pairs)
    prune_scan_cache(((root, record['session_id'], record['cwd']) for root, record in pairs), located_transcripts())
    prune_last_seen((record['origin'], record['session_id']) for _, record in pairs)


def _with_recently_listed(pairs: list[tuple[SessionRoot, dict[str, Any]]], listed: set[str]) -> list[tuple[SessionRoot, dict[str, Any]]]:
    """Return *pairs* plus the last listed records of every root this poll missed within ``_ROOT_GRACE_SECONDS``."""
    now = time.monotonic()
    by_origin: dict[str, list[tuple[SessionRoot, dict[str, Any]]]] = {origin: [] for origin in listed}
    for root, record in pairs:
        by_origin.setdefault(root.origin, []).append((root, record))

    kept = list(pairs)
    with _listed_roots_lock:
        for origin, origin_pairs in by_origin.items():
            _listed_roots[origin] = (now, origin_pairs)
        for origin, (listed_at, origin_pairs) in list(_listed_roots.items()):
            if origin in by_origin:
                continue
            if now - listed_at > _ROOT_GRACE_SECONDS:
                del _listed_roots[origin]
                continue
            kept.extend(origin_pairs)

    return kept


def _resolve_worktree_safely(root: SessionRoot, record: dict[str, Any], index: TranscriptIndex) -> dict[str, Any]:
    """Return ``worktrees.resolve_worktree``'s record, or *record* unchanged if the lookup fails unexpectedly.

    The lookup degrades on every failure it anticipates; this is the same
    last-resort isolation the callers apply, so one odd record can at worst
    stay where the registry put it.
    """
    try:
        return resolve_worktree(root, record, index)
    except Exception:
        return record


def _probe_map(pairs: list[tuple[SessionRoot, dict[str, Any]]]) -> dict[tuple[str, int], ProcessInfo]:
    """Probe every session's liveness, one process-table scan per root.

    Local sessions share one ``probe_all`` scan of the running system's own
    process table; each WSL root gets its own ``probe_wsl_sessions`` scan of its
    own ``/proc``, so a pid inside a distro is never looked up against the
    host's table. Which of the two applies is decided by ``root.proc_dir``,
    which is set only for a root read through a *foreign* procfs. The result is
    keyed by ``(root.origin, pid)``, so two roots that happen to report the same
    raw pid number - a local process and an unrelated one inside a WSL distro -
    can never collide or read each other's liveness. A root whose
    probe raises - its process table could not be read - keeps its last good
    reading for ``_PROBE_REUSE_SECONDS``, so one failed read neither ends nor
    drops its sessions; past that it is skipped entirely: none of its sessions
    get an entry here, so the per-record lookup drops them rather than
    blanking every other root's sessions.
    """
    requests_by_root: dict[SessionRoot, list[tuple[int, int | None]]] = {}
    for root, record in pairs:
        requests_by_root.setdefault(root, []).append((record['pid'], record['proc_start_ticks']))

    probe_map: dict[tuple[str, int], ProcessInfo] = {}
    for root, requests in requests_by_root.items():
        now = time.monotonic()
        try:
            helpers = server_commands(root)
            info_by_pid = probe_all(requests, helpers) if root.proc_dir is None else probe_wsl_sessions(root, requests, helpers)
        except Exception:
            with _last_probes_lock:
                last = _last_probes.get(root.origin)
            if last is None or now - last[0] > _PROBE_REUSE_SECONDS:
                continue
            info_by_pid = last[1]
        else:
            with _last_probes_lock:
                _last_probes[root.origin] = (now, info_by_pid)

        for pid, info in info_by_pid.items():
            probe_map[(root.origin, pid)] = info

    return probe_map


def _one_record_per_session(
    pairs: list[tuple[SessionRoot, dict[str, Any]]], probe_map: dict[tuple[str, int], ProcessInfo],
) -> list[tuple[SessionRoot, dict[str, Any]]]:
    """Drop the registry records an earlier process of the same session left behind.

    Every process writes its own registry record, and one that is not shut down
    cleanly (a Claude Desktop chat reopened many times, a WSL distro switched
    off) leaves it in place - one conversation then carries a dozen records.
    Retention and age are per session, so a single live sibling would keep all
    of them on screen as identical rows.  Per ``(origin, session_id)`` this
    keeps every live record (two processes can genuinely hold one session at
    once) and, only when none is alive, the dead record with the newest
    ``startedAt``.  The original order is preserved.
    """
    def is_alive(record: dict[str, Any]) -> bool:
        info = probe_map.get((record['origin'], record['pid']))
        return info is not None and info.alive

    alive_sessions: set[tuple[str, str]] = set()
    newest_dead: dict[tuple[str, str], dict[str, Any]] = {}
    for _, record in pairs:
        key = (record['origin'], record['session_id'])
        if is_alive(record):
            alive_sessions.add(key)
            continue

        current = newest_dead.get(key)
        if current is None or (record['started_at'] or 0) > (current['started_at'] or 0):
            newest_dead[key] = record

    kept: list[tuple[SessionRoot, dict[str, Any]]] = []
    for root, record in pairs:
        key = (record['origin'], record['session_id'])
        if is_alive(record) or (key not in alive_sessions and newest_dead.get(key) is record):
            kept.append((root, record))

    return kept


def _main_usage(transcript_state: TranscriptState) -> UsageScan | None:
    """Return the usage in the session's own transcript, or None while its first full scan is pending."""
    if transcript_state.scan_pending or transcript_state.usage_by_model is None:
        return None

    return UsageScan(
        by_model=transcript_state.usage_by_model,
        by_skill=transcript_state.usage_by_skill or {},
        web_searches=transcript_state.web_searches,
    )


def _display_age(transcript_age: float | None, subagent_age: float | None, process_age: float | None) -> float | None:
    """Age for display: the freshest activity anywhere in the session, else time since the window opened.

    A session that delegates its whole turn to a subagent appends nothing to its
    own transcript while that agent works, so the transcript age alone would
    report it as untouched for as long as the delegation lasts - minutes, while
    it plainly works.  The running subagent's own transcript is the missing
    evidence, so whichever of the two is fresher wins.  Only a *running* agent
    contributes (see ``SubagentInfo.running_age``).

    The ``process_age`` fallback gives never-used ("new") sessions a meaningful
    timestamp instead of an empty column.

    Parameters
    ----------
    transcript_age : float or None
        Seconds since the session transcript's newest conversational turn.
    subagent_age : float or None
        Seconds since the most recently written running subagent transcript.
    process_age : float or None
        Seconds since the registry recorded the process start (see
        ``_seconds_since_ms``), used only when neither age is known.
    """
    ages = [age for age in (transcript_age, subagent_age) if age is not None]
    if ages:
        return min(ages)

    return process_age


def _seconds_since_ms(epoch_ms: float | None) -> float | None:
    """Seconds since a registry timestamp in epoch milliseconds, or None without one.

    The process start (``startedAt``) is shipped as ``process_age_seconds``: the
    UI compares it with the transcript age to tell a turn this process wrote
    from one an earlier process left behind in the same session (a reopened
    session), and it is the fallback age of a never-used session.  The last
    native status change (``statusUpdatedAt``) says how long the session has
    been in that status.  Clamped at 0 against clock skew, like every other
    age here.
    """
    if epoch_ms is None:
        return None

    return max(0.0, time.time() - epoch_ms / 1000)


def _seconds_until(epoch_seconds: float | None) -> float | None:
    """Seconds from now until a transcript deadline in POSIX seconds, negative once it has passed, or None.

    Not clamped: whether a scheduled wakeup, a usage limit's reset or the prompt
    cache's expiry still lies ahead is exactly what the UI reads from the sign.
    """
    if epoch_seconds is None:
        return None

    return epoch_seconds - time.time()


def _older_than_process(age: float | None, process_age: float | None) -> bool:
    """Return True if something *age* seconds old was last written before the live process started.

    An unknown age on either side is no evidence, so it reads as not older.
    """
    if age is None or process_age is None:
        return False

    return age > process_age


def _ended_long_ago(root: SessionRoot, record: dict[str, Any], index: TranscriptIndex) -> bool:
    """Return True if an ended session is certainly past the retention window, judged without reading its transcript.

    The registry keeps the records of ended sessions until Claude Code removes
    them, which a hard shutdown never does - hundreds can pile up, and reading
    each one's transcript only to drop it would cost a snapshot many seconds.
    The transcript's modification time settles it: no entry can be newer than
    the file's last write, so a file older than the window cannot hold an
    entry inside it.  The check is the looser of the two - an in-place
    rewrite can bump the time without a new entry - so a session it lets
    through is still judged exactly by :func:`_include_ended`.
    """
    ended_seconds = seconds_since_alive(record['origin'], record['session_id'])
    settings = current_settings()
    if ended_seconds is not None or settings.include_completed:
        return not _include_ended(None, ended_seconds)

    transcript = index.stat(root, record['session_id'], record['cwd'])
    if transcript is None:
        # No transcript means no age, which the exact rule drops as well.
        return True

    return time.time() - transcript[0] / 1e9 >= settings.ended_max_age


def _include_ended(age_seconds: float | None, ended_seconds: float | None) -> bool:
    """Return True if an ended session should still be shown.

    The window is measured from the moment the session ended - approximated by
    the last poll that saw its process alive (*ended_seconds*, from
    :mod:`last_seen`) - not from its last transcript entry.  A session that sat
    idle for hours and was then closed has an activity age far past the window
    and would otherwise vanish in the same poll that noticed it ended, which is
    precisely the session someone who closed a window by accident wants back.

    Parameters
    ----------
    age_seconds : float or None
        Age of the transcript's newest entry.  The fallback, used when the
        session was never seen alive by this process (already dead when the
        monitor started), which preserves the previous behaviour there.
    ended_seconds : float or None
        How long ago the session was last seen alive, or None if never seen.
        A sighting can only ever be *newer* than the last entry, so consulting
        it never shortens the window.
    """
    settings = current_settings()
    if settings.include_completed:
        return True

    if ended_seconds is not None:
        return ended_seconds < settings.ended_max_age

    return age_seconds is not None and age_seconds < settings.ended_max_age
