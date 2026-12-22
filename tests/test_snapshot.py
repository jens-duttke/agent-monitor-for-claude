"""Tests for the raw snapshot assembly (the data the UI derives from)."""
from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from agent_monitor_for_claude import cli_install
from agent_monitor_for_claude import history as history_mod
from agent_monitor_for_claude import snapshot as snapshot_mod
from agent_monitor_for_claude import transcript as transcript_mod
from agent_monitor_for_claude.paths import SessionRoot, transcript_path, local_root
from agent_monitor_for_claude.procinfo import ProcessInfo
from agent_monitor_for_claude.settings import Settings
from agent_monitor_for_claude.snapshot import build_snapshot, live_or_recent_ids, registry_fingerprint
from agent_monitor_for_claude.transcript import BackgroundTask, MessageEvent

_END_TURN = json.dumps({
    'type': 'assistant',
    'timestamp': '2026-07-11T10:54:06Z',
    'message': {'stop_reason': 'end_turn', 'content': [{'type': 'text', 'text': 'x'}]},
})

_API_ERROR = json.dumps({
    'type': 'assistant',
    'timestamp': '2026-07-11T10:54:06Z',
    'isApiErrorMessage': True,
    'error': 'server_error',
    'apiErrorStatus': 529,
    'message': {'stop_reason': 'stop_sequence', 'model': '<synthetic>',
                'content': [{'type': 'text', 'text': 'API Error: 529 Overloaded.'}]},
})

_SUBAGENT_RUNNING = json.dumps({
    'type': 'assistant',
    'timestamp': '2026-07-11T10:54:06Z',
    'message': {'stop_reason': 'tool_use', 'content': [{'type': 'text', 'text': 'x'}]},
})

# A subagent mid tool call: a trailing tool_use block with nothing after it
# reads as running for the whole recent window, however long ago it was written.
_SUBAGENT_MID_TOOL = json.dumps({
    'type': 'assistant',
    'timestamp': '2026-07-11T10:54:06Z',
    'message': {'stop_reason': 'tool_use', 'content': [{'type': 'tool_use', 'id': 't1', 'name': 'Bash', 'input': {}}]},
})

# The tail Claude Code writes for a local (`!` or slash) command: an injected
# isMeta "DO NOT respond" caveat, the command entry, and the system execution
# record. The model owes no reply, so the newest kind must read local_command.
_LOCAL_COMMAND_TAIL = '\n'.join([
    _END_TURN,
    json.dumps({'type': 'user', 'isMeta': True, 'timestamp': '2026-07-11T10:55:00Z',
                'message': {'role': 'user', 'content': '<local-command-caveat>x</local-command-caveat>'}}),
    json.dumps({'type': 'user', 'timestamp': '2026-07-11T10:55:00Z',
                'message': {'role': 'user', 'content': 'x'}}),
    json.dumps({'type': 'system', 'subtype': 'local_command', 'timestamp': '2026-07-11T10:55:00Z', 'content': 'x'}),
])

# An assistant turn followed only by an injected isMeta notice: the notice is
# not a turn, so the newest kind must stay the assistant turn (not user_text).
_META_AFTER_END_TURN = '\n'.join([
    _END_TURN,
    json.dumps({'type': 'user', 'isMeta': True, 'timestamp': '2026-07-11T10:55:00Z',
                'message': {'role': 'user', 'content': 'x'}}),
])


class _RegistryFixture(unittest.TestCase):
    """Isolated CLAUDE_CONFIG_DIR with a helper to register fake sessions.

    Session roots are pinned to just the Windows fixture root for every test
    in this class: without it, a real running WSL distro on the machine
    running the suite would be discovered and probed for real, making these
    Windows-only tests slow and dependent on that machine's WSL state. The
    multi-root tests below override this pin explicitly for their own scope.
    """

    def setUp(self) -> None:
        self._previous = os.environ.get('CLAUDE_CONFIG_DIR')
        self._temp = tempfile.TemporaryDirectory()
        os.environ['CLAUDE_CONFIG_DIR'] = self._temp.name
        (Path(self._temp.name) / 'sessions').mkdir()

        roots_patcher = mock.patch.object(snapshot_mod, 'session_roots', return_value=[local_root()])
        roots_patcher.start()
        self.addCleanup(roots_patcher.stop)

    def tearDown(self) -> None:
        if self._previous is None:
            os.environ.pop('CLAUDE_CONFIG_DIR', None)
        else:
            os.environ['CLAUDE_CONFIG_DIR'] = self._previous
        self._temp.cleanup()

    def _add_session(self, session_id: str, cwd: str) -> None:
        self._add_session_with_transcript(session_id, cwd, _END_TURN)

    def _add_session_with_transcript(self, session_id: str, cwd: str, transcript: str, started_at_ms: float | None = None) -> None:
        pid = os.getpid()
        sessions = Path(self._temp.name) / 'sessions'
        record: dict[str, object] = {'pid': pid, 'sessionId': session_id, 'cwd': cwd, 'name': session_id, 'kind': 'interactive'}
        if started_at_ms is not None:
            record['startedAt'] = started_at_ms
        (sessions / f'{session_id}.json').write_text(json.dumps(record), encoding='utf-8')
        path = transcript_path(local_root(), session_id, cwd)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(transcript, encoding='utf-8')


class RawSnapshotTest(_RegistryFixture):
    def test_returns_flat_session_list(self) -> None:
        self._add_session('a', 'd:\\WebDev\\one')
        self._add_session('b', 'd:\\WebDev\\two')

        snapshot = build_snapshot()

        self.assertIn('generated_at', snapshot)
        self.assertEqual({session['session_id'] for session in snapshot['sessions']}, {'a', 'b'})

    def test_record_carries_raw_signals_without_derivation(self) -> None:
        self._add_session('a', 'd:\\WebDev\\one')

        session = next(s for s in build_snapshot()['sessions'] if s['session_id'] == 'a')

        self.assertTrue(session['alive'])
        self.assertTrue(session['has_transcript'])
        self.assertEqual(session['last_entry_kind'], 'assistant')
        self.assertEqual(session['last_stop_reason'], 'end_turn')
        # cwd is raw (lower-case drive) - display casing and grouping are the UI's job.
        self.assertEqual(session['cwd'], 'd:\\WebDev\\one')
        self.assertIn('usage', session)
        self.assertIn('age_seconds', session)
        # No derived fields leak in from the old formatting layer.
        self.assertNotIn('status', session)
        self.assertNotIn('status_label', session)

    def test_record_carries_the_process_age(self) -> None:
        # The registry's startedAt reaches the UI as an age beside the transcript
        # age, so the UI can tell a turn this process wrote from one an earlier
        # process left behind. Without a startedAt there is no age to ship.
        self._add_session('a', 'd:\\WebDev\\one')
        self._add_session_with_transcript('b', 'd:\\WebDev\\two', _END_TURN, started_at_ms=(time.time() - 90) * 1000)

        records = {session['session_id']: session for session in build_snapshot()['sessions']}

        self.assertIsNone(records['a']['process_age_seconds'])
        self.assertTrue(80 <= records['b']['process_age_seconds'] <= 100)

    def test_record_carries_the_status_duration_and_a_deadline_relative_to_now(self) -> None:
        # Both reach the UI as seconds, like every other age: how long the
        # registry has held its status, and how far ahead a loop's wakeup lies.
        now = time.time()
        (Path(self._temp.name) / 'sessions' / 'w.json').write_text(json.dumps({
            'pid': os.getpid(), 'sessionId': 'w', 'cwd': 'd:\\x', 'status': 'idle', 'statusUpdatedAt': (now - 90) * 1000,
        }), encoding='utf-8')
        scheduled = datetime.fromtimestamp(now - 30, timezone.utc).isoformat().replace('+00:00', 'Z')
        path = transcript_path(local_root(), 'w', 'd:\\x')
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('\n'.join([
            json.dumps({'type': 'assistant', 'timestamp': scheduled, 'message': {'stop_reason': 'tool_use', 'content': [
                {'type': 'tool_use', 'id': 't1', 'name': 'ScheduleWakeup', 'input': {'delaySeconds': 300}}]}}),
            json.dumps({'type': 'user', 'timestamp': scheduled, 'message': {'content': [{'type': 'tool_result', 'tool_use_id': 't1'}]}}),
        ]), encoding='utf-8')

        session = next(s for s in build_snapshot()['sessions'] if s['session_id'] == 'w')

        self.assertTrue(80 <= session['native_status_age_seconds'] <= 100)
        self.assertTrue(260 <= session['wakeup_in_seconds'] <= 271)
        self.assertIsNone(session['rate_limit_resets_in_seconds'])
        self.assertIsNone(session['api_retry_attempt'])

    def test_record_carries_the_running_and_the_installed_version(self) -> None:
        # The UI compares the two to tell a session it would get a newer Claude
        # Code by restarting.
        (Path(self._temp.name) / 'sessions' / 'v.json').write_text(json.dumps({
            'pid': os.getpid(), 'sessionId': 'v', 'cwd': 'd:\\x', 'entrypoint': 'cli', 'version': '2.1.317',
        }), encoding='utf-8')
        (Path(self._temp.name) / '.last-update-result.json').write_text(json.dumps({
            'outcome': 'success', 'status': 'success', 'version_from': '2.1.317', 'version_to': '2.1.318',
        }), encoding='utf-8')
        path = transcript_path(local_root(), 'v', 'd:\\x')
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(_END_TURN, encoding='utf-8')

        with mock.patch.object(cli_install, '_versions', {}):
            session = next(s for s in build_snapshot()['sessions'] if s['session_id'] == 'v')

        self.assertEqual(session['process_version'], '2.1.317')
        self.assertEqual(session['installed_version'], '2.1.318')

    def test_record_carries_the_api_error_fields(self) -> None:
        # All three fields an errored session's status is built from have to reach
        # the record. The parser and the UI are each tested on their own, so a
        # field dropped in between them would surface only in the window.
        self._add_session_with_transcript('e', 'd:\\WebDev\\one', _API_ERROR)

        session = next(s for s in build_snapshot()['sessions'] if s['session_id'] == 'e')

        self.assertEqual(session['last_entry_kind'], 'api_error')
        self.assertEqual(session['api_error_kind'], 'server_error')
        self.assertEqual(session['api_error_status'], 529)
        self.assertEqual(session['api_error_detail'], 'API Error: 529 Overloaded.')

    def test_record_carries_the_session_details(self) -> None:
        # Every detail the UI shows has to reach the record; the context window
        # is looked up in the root's own cached model catalog.
        catalog =Path(self._temp.name) / 'cache' / 'model-catalog'
        catalog.mkdir(parents=True)
        (catalog / 'a-cc.json').write_text(json.dumps({'catalog': {'config': {'models': [
            {'id': 'claude-opus-5-5', 'runtime': {'max_input_tokens': 1000000}}]}}}), encoding='utf-8')
        transcript = '\n'.join(json.dumps(entry) for entry in (
            {'type': 'assistant', 'timestamp': '2026-07-11T10:54:06Z', 'gitBranch': 'feature/x', 'effort': 'xhigh',
             'message': {'id': 'm1', 'stop_reason': 'end_turn', 'model': 'claude-opus-5-5',
                         'usage': {'input_tokens': 5, 'cache_read_input_tokens': 200000, 'output_tokens': 10},
                         'content': [{'type': 'tool_use', 'id': 't1', 'name': 'Write', 'input': {'file_path': 'a.py'}}]}},
            {'type': 'attachment', 'attachment': {'type': 'budget_usd', 'used': 3, 'total': 20}},
            {'type': 'attachment', 'attachment': {'type': 'hook_non_blocking_error', 'hookName': 'Stop', 'exitCode': 2}},
            {'type': 'pr-link', 'prRepository': 'group/repo', 'prNumber': 4, 'prUrl': 'https://git.example/pr/4'},
            {'type': 'frame-link', 'artifactCount': 2},
            {'type': 'system', 'subtype': 'compact_boundary'},
        ))
        self._add_session_with_transcript('d', 'd:\\WebDev\\one', transcript)

        session = next(s for s in build_snapshot()['sessions'] if s['session_id'] == 'd')

        self.assertEqual(session['git_branch'], 'feature/x')
        self.assertEqual(session['effort'], 'xhigh')
        self.assertEqual((session['context_tokens'], session['context_window']), (200005, 1000000))
        self.assertEqual((session['budget_used'], session['budget_total']), (3.0, 20.0))
        self.assertEqual(session['hook_errors'], [{'hook': 'Stop', 'exit_code': 2, 'count': 1, 'message': ''}])
        self.assertEqual(session['pr_links'], [{'repository': 'group/repo', 'number': 4, 'url': 'https://git.example/pr/4'}])
        self.assertEqual(session['artifact_count'], 2)
        self.assertEqual((session['files_edited'], session['compactions']), (1, 1))
        json.dumps(session)

    def test_record_carries_native_status_and_waiting_for(self) -> None:
        sessions = Path(self._temp.name) / 'sessions'
        (sessions / 'w.json').write_text(
            json.dumps({'pid': os.getpid(), 'sessionId': 'w', 'cwd': 'd:\\x',
                        'kind': 'interactive', 'status': 'waiting', 'waitingFor': 'permission prompt'}),
            encoding='utf-8',
        )
        path = transcript_path(local_root(), 'w', 'd:\\x')
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(_END_TURN, encoding='utf-8')

        session = next(s for s in build_snapshot()['sessions'] if s['session_id'] == 'w')

        self.assertEqual(session['native_status'], 'waiting')
        self.assertEqual(session['waiting_for'], 'permission prompt')

    def test_record_carries_remote_control(self) -> None:
        sessions = Path(self._temp.name) / 'sessions'
        (sessions / 'rc.json').write_text(
            json.dumps({'pid': os.getpid(), 'sessionId': 'rc', 'cwd': 'd:\\x', 'bridgeSessionId': 'session_01abc'}),
            encoding='utf-8',
        )
        (sessions / 'off.json').write_text(json.dumps({'pid': os.getpid(), 'sessionId': 'off', 'cwd': 'd:\\x'}), encoding='utf-8')

        by_id = {s['session_id']: s for s in build_snapshot()['sessions']}

        self.assertIs(by_id['rc']['remote_control'], True)
        self.assertIs(by_id['off']['remote_control'], False)

    def test_local_command_tail_is_its_own_kind(self) -> None:
        self._add_session_with_transcript('lc', 'd:\\WebDev\\lc', _LOCAL_COMMAND_TAIL)

        session = next(s for s in build_snapshot()['sessions'] if s['session_id'] == 'lc')

        self.assertEqual(session['last_entry_kind'], 'local_command')

    def test_meta_notice_does_not_drive_state(self) -> None:
        self._add_session_with_transcript('m', 'd:\\WebDev\\m', _META_AFTER_END_TURN)

        session = next(s for s in build_snapshot()['sessions'] if s['session_id'] == 'm')

        # The isMeta notice is skipped, so the finished assistant turn stands.
        self.assertEqual(session['last_entry_kind'], 'assistant')


class FailedProbeTest(unittest.TestCase):
    """A process table that could not be read once keeps the last reading for a moment."""

    def setUp(self) -> None:
        snapshot_mod._last_probes.clear()
        self.addCleanup(snapshot_mod._last_probes.clear)
        self.pairs = [(local_root(), {'pid': 42, 'proc_start_ticks': None})]

    def test_a_failed_probe_reuses_the_last_good_one(self) -> None:
        alive = ProcessInfo(alive=True, tool_running=False)
        with mock.patch.object(snapshot_mod.time, 'monotonic', return_value=100.0),                 mock.patch.object(snapshot_mod, 'probe_all', return_value={42: alive}):
            snapshot_mod._probe_map(self.pairs)
        with mock.patch.object(snapshot_mod.time, 'monotonic', return_value=101.0),                 mock.patch.object(snapshot_mod, 'probe_all', side_effect=OSError(5, 'snapshot failed')):
            self.assertEqual(snapshot_mod._probe_map(self.pairs), {('local', 42): alive})

    def test_an_old_reading_is_not_reused(self) -> None:
        alive = ProcessInfo(alive=True, tool_running=False)
        with mock.patch.object(snapshot_mod.time, 'monotonic', return_value=100.0),                 mock.patch.object(snapshot_mod, 'probe_all', return_value={42: alive}):
            snapshot_mod._probe_map(self.pairs)
        with mock.patch.object(snapshot_mod.time, 'monotonic', return_value=100.0 + snapshot_mod._PROBE_REUSE_SECONDS + 1),                 mock.patch.object(snapshot_mod, 'probe_all', side_effect=OSError(5, 'snapshot failed')):
            self.assertEqual(snapshot_mod._probe_map(self.pairs), {})


class TransientRootAbsenceTest(unittest.TestCase):
    """A root missing from one poll - a WSL listing that failed once - keeps its caches for a while."""

    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = SessionRoot(origin='wsl:Ubuntu', label='Ubuntu', config_dir=Path(temp.name), proc_dir=None, claude_temp_dir=Path(temp.name))
        self.record = {'session_id': 'aaaa', 'cwd': '/home/u/proj', 'origin': 'wsl:Ubuntu'}
        self.key = os.path.normcase(str(transcript_path(self.root, 'aaaa', '/home/u/proj')))
        from agent_monitor_for_claude import transcript as tmod
        self.tmod = tmod
        tmod._scan_cache[self.key] = tmod._ScanState()
        self.addCleanup(tmod._scan_cache.pop, self.key, None)
        snapshot_mod._listed_roots.clear()
        self.addCleanup(snapshot_mod._listed_roots.clear)

    def test_one_poll_without_the_root_keeps_its_scans(self) -> None:
        with mock.patch.object(snapshot_mod.time, 'monotonic', return_value=1000.0):
            snapshot_mod._prune_caches([(self.root, self.record)], {'wsl:Ubuntu'})
        with mock.patch.object(snapshot_mod.time, 'monotonic', return_value=1001.0):
            snapshot_mod._prune_caches([], set())
        self.assertIn(self.key, self.tmod._scan_cache)

    def test_a_root_gone_for_longer_is_pruned(self) -> None:
        with mock.patch.object(snapshot_mod.time, 'monotonic', return_value=1000.0):
            snapshot_mod._prune_caches([(self.root, self.record)], {'wsl:Ubuntu'})
        with mock.patch.object(snapshot_mod.time, 'monotonic', return_value=1000.0 + snapshot_mod._ROOT_GRACE_SECONDS + 1):
            snapshot_mod._prune_caches([], set())
        self.assertNotIn(self.key, self.tmod._scan_cache)

    def test_a_root_that_listed_an_empty_registry_is_pruned_at_once(self) -> None:
        snapshot_mod._prune_caches([(self.root, self.record)], {'wsl:Ubuntu'})
        snapshot_mod._prune_caches([], {'wsl:Ubuntu'})
        self.assertNotIn(self.key, self.tmod._scan_cache)


class EndedRetentionTest(_RegistryFixture):
    """The window an ended session stays visible for is measured from when it ended.

    ``last_seen`` supplies that moment (the last poll that saw the process
    alive).  Keying the window on the transcript's activity age instead - the
    previous rule, still the fallback - drops a session that sat idle for hours
    and was then closed in the very same poll that noticed it ended, which is
    exactly the session someone who closed a window by accident is after.
    """

    # Last activity far past any retention window, so only a sighting can keep
    # this session in the overview.
    _STALE_TURN = json.dumps({
        'type': 'assistant',
        'timestamp': '2020-01-01T10:00:00Z',
        'message': {'stop_reason': 'end_turn', 'content': [{'type': 'text', 'text': 'x'}]},
    })

    def setUp(self) -> None:
        super().setUp()
        # The sighting memory is process-global, so clear it around each test -
        # a leftover sighting from another test would decide this one's outcome.
        snapshot_mod.prune_last_seen([])
        self.addCleanup(snapshot_mod.prune_last_seen, [])

    def _add_ended_session(self, session_id: str) -> None:
        # A live pid with a mismatched procStart reads as a recycled pid, so the
        # record is present but not alive - a session that has ended.
        sessions = Path(self._temp.name) / 'sessions'
        (sessions / f'{session_id}.json').write_text(
            json.dumps({'pid': os.getpid(), 'sessionId': session_id, 'cwd': 'd:\\x',
                        'kind': 'interactive', 'procStart': '1'}),
            encoding='utf-8',
        )
        path = transcript_path(local_root(), session_id, 'd:\\x')
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(self._STALE_TURN, encoding='utf-8')

    def _ids(self) -> set[str]:
        return {session['session_id'] for session in build_snapshot()['sessions']}

    def test_recently_ended_session_is_retained_despite_stale_activity(self) -> None:
        self._add_ended_session('closed')

        with mock.patch.object(snapshot_mod, 'seconds_since_alive', return_value=60.0):
            self.assertIn('closed', self._ids())

    def test_session_ended_past_the_window_is_dropped(self) -> None:
        self._add_ended_session('closed')

        with mock.patch.object(snapshot_mod, 'seconds_since_alive', return_value=snapshot_mod.current_settings().ended_max_age + 1):
            self.assertNotIn('closed', self._ids())

    def test_without_a_sighting_the_activity_age_still_decides(self) -> None:
        # Already dead when the monitor started: no sighting exists, so the
        # previous rule (activity age) applies unchanged.
        self._add_ended_session('closed')

        with mock.patch.object(snapshot_mod, 'seconds_since_alive', return_value=None):
            self.assertNotIn('closed', self._ids())

    def _age_transcript(self, session_id: str, seconds: float) -> None:
        stamp = time.time() - seconds
        os.utime(transcript_path(local_root(), session_id, 'd:\\x'), (stamp, stamp))

    def _read_ids(self, build) -> tuple[set[str], set[str]]:
        """Run *build* and return the ids it retained and the ids whose transcript it read."""
        read: set[str] = set()
        real_state_for = snapshot_mod.state_for

        def recording(root, session_id: str, cwd: str):
            read.add(session_id)
            return real_state_for(root, session_id, cwd)

        with mock.patch.object(snapshot_mod, 'seconds_since_alive', return_value=None), \
                mock.patch.object(snapshot_mod, 'state_for', side_effect=recording):
            retained = build()

        return retained, read

    def test_a_transcript_untouched_past_the_window_is_dropped_unread(self) -> None:
        # Hundreds of stale registry records can pile up; each must cost one
        # stat, not a transcript read, before it is dropped.
        self._add_ended_session('closed')
        self._age_transcript('closed', snapshot_mod.current_settings().ended_max_age + 60)

        retained, read = self._read_ids(self._ids)

        self.assertNotIn('closed', retained)
        self.assertNotIn('closed', read)

    def test_an_ended_session_without_a_transcript_is_dropped_unread(self) -> None:
        self._add_ended_session('closed')
        transcript_path(local_root(), 'closed', 'd:\\x').unlink()

        retained, read = self._read_ids(self._ids)

        self.assertNotIn('closed', retained)
        self.assertNotIn('closed', read)

    def test_a_recent_transcript_is_still_judged_by_its_newest_entry(self) -> None:
        # The file time only rules sessions out; one inside the window is kept
        # only if its newest entry is.
        self._add_ended_session('recent')
        recent_turn = json.dumps({
            'type': 'assistant',
            'timestamp': datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z'),
            'message': {'stop_reason': 'end_turn', 'content': [{'type': 'text', 'text': 'x'}]},
        })
        transcript_path(local_root(), 'recent', 'd:\\x').write_text(recent_turn, encoding='utf-8')
        self._add_ended_session('rewritten')

        retained, read = self._read_ids(self._ids)

        self.assertIn('recent', retained)
        # A fresh file time over an old entry (an in-place rewrite) is read, then dropped.
        self.assertNotIn('rewritten', retained)
        self.assertEqual(read, {'recent', 'rewritten'})

    def test_the_include_completed_setting_still_keeps_a_long_ended_session(self) -> None:
        self._add_ended_session('closed')
        self._age_transcript('closed', snapshot_mod.current_settings().ended_max_age + 60)

        with mock.patch.object(snapshot_mod, 'current_settings', return_value=Settings(include_completed=True)):
            retained, _ = self._read_ids(self._ids)

        self.assertIn('closed', retained)

    def test_live_or_recent_ids_drops_a_long_ended_session_unread(self) -> None:
        self._add_ended_session('closed')
        self._age_transcript('closed', snapshot_mod.current_settings().ended_max_age + 60)

        retained, read = self._read_ids(live_or_recent_ids)

        self.assertNotIn('closed', retained)
        self.assertNotIn('closed', read)

    def test_a_live_session_records_a_sighting(self) -> None:
        self._add_session('a', 'd:\\WebDev\\one')

        build_snapshot()

        self.assertIsNotNone(snapshot_mod.seconds_since_alive('local', 'a'))

    def test_sightings_are_pruned_with_the_registry(self) -> None:
        self._add_session('a', 'd:\\WebDev\\one')
        build_snapshot()

        (Path(self._temp.name) / 'sessions' / 'a.json').unlink()
        build_snapshot()

        self.assertIsNone(snapshot_mod.seconds_since_alive('local', 'a'))


class DuplicateRegistryRecordTest(_RegistryFixture):
    """Records an earlier process of the same session left behind collapse into one row.

    Every process writes its own registry file, and one not shut down cleanly
    leaves it behind - a chat reopened a dozen times then carried a dozen
    identical rows, all kept on screen by the one live sibling.
    """

    def setUp(self) -> None:
        super().setUp()
        snapshot_mod.prune_last_seen([])
        self.addCleanup(snapshot_mod.prune_last_seen, [])
        # Liveness is probed per pid, so every record needs its own: the live
        # ones borrow this process and its parent, the dead ones name pids no
        # system hands out.
        self._live_pids = [os.getpid(), os.getppid()]
        self._dead_pid = 0x7FFFFF00
        path = transcript_path(local_root(), 's', 'd:\\x')
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(_END_TURN, encoding='utf-8')

    def _add_record(self, file_name: str, *, alive: bool, started_at_ms: float) -> None:
        if alive:
            pid = self._live_pids.pop(0)
        else:
            self._dead_pid -= 4
            pid = self._dead_pid
        record = {'pid': pid, 'sessionId': 's', 'cwd': 'd:\\x', 'kind': 'interactive', 'startedAt': started_at_ms}
        (Path(self._temp.name) / 'sessions' / f'{file_name}.json').write_text(json.dumps(record), encoding='utf-8')

    def _rows(self) -> list[dict]:
        with mock.patch.object(snapshot_mod, 'seconds_since_alive', return_value=0.0):
            return [session for session in build_snapshot()['sessions'] if session['session_id'] == 's']

    def test_a_live_record_hides_its_dead_siblings(self) -> None:
        now_ms = time.time() * 1000
        self._add_record('old1', alive=False, started_at_ms=now_ms - 3_000_000)
        self._add_record('live', alive=True, started_at_ms=now_ms - 60_000)
        self._add_record('old2', alive=False, started_at_ms=now_ms - 2_000_000)

        rows = self._rows()

        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]['alive'])

    def test_without_a_live_record_only_the_newest_dead_one_stays(self) -> None:
        now_ms = time.time() * 1000
        self._add_record('older', alive=False, started_at_ms=now_ms - 3_000_000)
        self._add_record('newest', alive=False, started_at_ms=now_ms - 60_000)
        self._add_record('middle', alive=False, started_at_ms=now_ms - 2_000_000)

        rows = self._rows()

        self.assertEqual(len(rows), 1)
        self.assertTrue(55 <= rows[0]['process_age_seconds'] <= 70)

    def test_two_live_processes_on_one_session_both_stay(self) -> None:
        now_ms = time.time() * 1000
        self._add_record('editor', alive=True, started_at_ms=now_ms - 120_000)
        self._add_record('terminal', alive=True, started_at_ms=now_ms - 60_000)
        self._add_record('stale', alive=False, started_at_ms=now_ms - 3_000_000)

        rows = self._rows()

        self.assertEqual(len(rows), 2)
        self.assertTrue(all(row['alive'] for row in rows))

    def test_live_or_recent_ids_does_not_read_a_superseded_record(self) -> None:
        now_ms = time.time() * 1000
        self._add_record('live', alive=True, started_at_ms=now_ms - 60_000)
        self._add_record('stale', alive=False, started_at_ms=now_ms - 3_000_000)

        with mock.patch.object(snapshot_mod, 'state_for') as state_for:
            ids = live_or_recent_ids()

        self.assertEqual(ids, {'s'})
        state_for.assert_not_called()


class PerRecordIsolationTest(_RegistryFixture):
    def test_one_failing_record_does_not_blank_the_snapshot(self) -> None:
        # An unforeseen failure while assembling one session must skip that
        # record only - the rest of the overview must still be returned.
        self._add_session('a', 'd:\\WebDev\\one')
        self._add_session('b', 'd:\\WebDev\\two')

        real_state_for = snapshot_mod.state_for

        def flaky(root, session_id: str, cwd: str):
            if session_id == 'a':
                raise RuntimeError('boom')
            return real_state_for(root, session_id, cwd)

        with mock.patch.object(snapshot_mod, 'state_for', side_effect=flaky):
            ids = {session['session_id'] for session in build_snapshot()['sessions']}

        self.assertNotIn('a', ids)
        self.assertIn('b', ids)


class NewSessionAgeTest(_RegistryFixture):
    def test_new_session_age_falls_back_to_started_at(self) -> None:
        sessions = Path(self._temp.name) / 'sessions'
        started_ms = (time.time() - 90) * 1000
        (sessions / 'n.json').write_text(
            json.dumps({'pid': os.getpid(), 'sessionId': 'nn', 'cwd': 'd:\\x', 'startedAt': started_ms}),
            encoding='utf-8',
        )

        session = build_snapshot()['sessions'][0]

        self.assertFalse(session['has_transcript'])
        self.assertTrue(80 <= session['age_seconds'] <= 100)


class SubagentRawTest(_RegistryFixture):
    def test_running_subagent_counted(self) -> None:
        self._add_session('s', 'd:\\WebDev\\proj')

        subagents = transcript_path(local_root(), 's', 'd:\\WebDev\\proj').parent / 's' / 'subagents'
        subagents.mkdir(parents=True, exist_ok=True)
        (subagents / 'agent-1.jsonl').write_text(_SUBAGENT_RUNNING, encoding='utf-8')

        session = build_snapshot()['sessions'][0]

        self.assertEqual(session['subagents_running'], 1)

    def test_the_subagents_themselves_come_only_for_the_graph(self) -> None:
        # The counts are on every snapshot; each agent, its tools and the
        # messages fill only the graph, so only it asks for them.
        self._add_session('s', 'd:\\WebDev\\proj')
        subagents = transcript_path(local_root(), 's', 'd:\\WebDev\\proj').parent / 's' / 'subagents'
        subagents.mkdir(parents=True, exist_ok=True)
        (subagents / 'agent-a1.jsonl').write_text(_SUBAGENT_RUNNING, encoding='utf-8')

        plain = build_snapshot()['sessions'][0]
        graph = build_snapshot(graph=True)['sessions'][0]

        self.assertEqual((plain['subagents_running'], plain['agents'], plain['tools'], plain['messages']), (1, [], [], []))
        self.assertEqual([agent['id'] for agent in graph['agents']], ['a1'])


class DelegatedTurnAgeTest(_RegistryFixture):
    """A session working inside a subagent must not read as having gone quiet.

    While a turn is delegated, the session appends nothing to its own
    transcript - the observed case ran twelve minutes that way - so the
    transcript age alone reports it as untouched while it plainly works.  The
    running agent's own file is the missing evidence.
    """

    def _add_subagent(self, session_id: str, cwd: str, body: str, age_seconds: float) -> None:
        directory = transcript_path(local_root(), session_id, cwd).parent / session_id / 'subagents'
        directory.mkdir(parents=True, exist_ok=True)

        agent = directory / 'agent-1.jsonl'
        agent.write_text(body, encoding='utf-8')
        mtime = time.time() - age_seconds
        os.utime(agent, (mtime, mtime))

    def test_age_comes_from_the_running_subagent(self) -> None:
        # Transcript entry weeks old, agent written seconds ago.
        self._add_session_with_transcript('d', 'd:\\WebDev\\proj', _END_TURN)
        self._add_subagent('d', 'd:\\WebDev\\proj', _SUBAGENT_RUNNING, age_seconds=5)

        session = build_snapshot()['sessions'][0]

        self.assertEqual(session['subagents_running'], 1)
        self.assertLess(session['age_seconds'], 60)

    def test_a_finished_subagent_leaves_the_transcript_age_alone(self) -> None:
        # Once the agent returns, the main transcript carries the turn again, so
        # a fresh agent file must not keep a long-idle session looking active.
        self._add_session_with_transcript('e', 'd:\\WebDev\\proj2', _END_TURN)
        self._add_subagent('e', 'd:\\WebDev\\proj2', _END_TURN, age_seconds=5)

        session = build_snapshot()['sessions'][0]

        self.assertEqual(session['subagents_running'], 0)
        self.assertGreater(session['age_seconds'], 3600)

    def test_bookkeeping_entries_do_not_refresh_the_age(self) -> None:
        # A file-history delta lands whenever a tool writes a file - a subagent
        # writing to the scratchpad included - and is not the conversation moving.
        fresh_delta = json.dumps({
            'type': 'file-history-delta',
            'messageId': 'm1',
            'timestamp': datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
            'trackingPath': 'C:/x/scratchpad/note.md',
        })
        self._add_session_with_transcript('f', 'd:\\WebDev\\proj3', _END_TURN + '\n' + fresh_delta)

        session = build_snapshot()['sessions'][0]

        self.assertGreater(session['age_seconds'], 3600)

    def test_a_phantom_subagent_under_a_dead_process_does_not_refresh_the_age(self) -> None:
        # Subagents run in-process, so one cannot outlive its session: an agent
        # left mid-tool-call when the process ended still reads as running until
        # the recent window clears it, and must not make the ended session look
        # freshly active.
        cwd = 'd:\\WebDev\\proj4'
        sessions = Path(self._temp.name) / 'sessions'
        # A live pid with a mismatched procStart reads as a recycled pid: present
        # in the registry, but not alive.
        (sessions / 'g.json').write_text(
            json.dumps({'pid': os.getpid(), 'sessionId': 'g', 'cwd': cwd, 'kind': 'interactive', 'procStart': '1'}),
            encoding='utf-8',
        )
        path = transcript_path(local_root(), 'g', cwd)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(_END_TURN, encoding='utf-8')
        self._add_subagent('g', cwd, _SUBAGENT_RUNNING, age_seconds=5)

        with mock.patch.object(snapshot_mod, 'seconds_since_alive', return_value=60.0):
            session = build_snapshot()['sessions'][0]

        self.assertFalse(session['alive'])
        self.assertGreater(session['age_seconds'], 3600)

    def test_a_phantom_subagent_under_a_newer_process_does_not_refresh_the_age(self) -> None:
        # The session was reopened after the process that ran the agent ended:
        # an agent file last written before the live process started is the
        # same phantom as one under a dead process, and must not make the
        # reopened session look freshly active. The raw count still ships
        # (the UI discounts it); only the age fold is gated here.
        cwd = 'd:\\WebDev\\proj5'
        self._add_session_with_transcript('h', cwd, _END_TURN, started_at_ms=(time.time() - 60) * 1000)
        self._add_subagent('h', cwd, _SUBAGENT_MID_TOOL, age_seconds=300)

        session = build_snapshot()['sessions'][0]

        self.assertTrue(session['alive'])
        self.assertEqual(session['subagents_running'], 1)
        self.assertGreater(session['age_seconds'], 3600)

    def test_a_subagent_younger_than_the_process_still_refreshes_the_age(self) -> None:
        # The counterpart: an agent this process started is genuine evidence.
        cwd = 'd:\\WebDev\\proj6'
        self._add_session_with_transcript('i', cwd, _END_TURN, started_at_ms=(time.time() - 60) * 1000)
        self._add_subagent('i', cwd, _SUBAGENT_RUNNING, age_seconds=5)

        session = build_snapshot()['sessions'][0]

        self.assertLess(session['age_seconds'], 60)


class FingerprintTest(_RegistryFixture):
    def test_stable_without_changes(self) -> None:
        self._add_session('a', 'd:\\WebDev\\one')
        self.assertEqual(registry_fingerprint(), registry_fingerprint())

    def test_changes_when_transcript_grows(self) -> None:
        self._add_session('a', 'd:\\WebDev\\one')
        before = registry_fingerprint()

        path = transcript_path(local_root(), 'a', 'd:\\WebDev\\one')
        with path.open('a', encoding='utf-8') as handle:
            handle.write('\n' + _END_TURN)

        self.assertNotEqual(before, registry_fingerprint())

    def test_changes_when_session_appears(self) -> None:
        self._add_session('a', 'd:\\WebDev\\one')
        before = registry_fingerprint()

        self._add_session('b', 'd:\\WebDev\\two')

        self.assertNotEqual(before, registry_fingerprint())

    def test_changes_when_waiting_for_changes(self) -> None:
        self._add_session('a', 'd:\\WebDev\\one')
        registry = Path(self._temp.name) / 'sessions' / 'a.json'
        base = {'pid': os.getpid(), 'sessionId': 'a', 'cwd': 'd:\\WebDev\\one', 'kind': 'interactive', 'status': 'waiting'}

        registry.write_text(json.dumps({**base, 'waitingFor': 'permission prompt'}), encoding='utf-8')
        before = registry_fingerprint()

        registry.write_text(json.dumps({**base, 'waitingFor': 'plan review'}), encoding='utf-8')

        self.assertNotEqual(before, registry_fingerprint())

    def test_changes_when_remote_control_is_switched(self) -> None:
        self._add_session('a', 'd:\\WebDev\\one')
        registry = Path(self._temp.name) / 'sessions' / 'a.json'
        base = {'pid': os.getpid(), 'sessionId': 'a', 'cwd': 'd:\\WebDev\\one', 'kind': 'interactive'}

        registry.write_text(json.dumps({**base, 'bridgeSessionId': 'session_01abc'}), encoding='utf-8')
        before = registry_fingerprint()

        registry.write_text(json.dumps({**base, 'bridgeSessionId': None}), encoding='utf-8')

        self.assertNotEqual(before, registry_fingerprint())


_KEPT_ID = '11111111-2222-3333-4444-555555555555'
_KEEP_MISS_ID = '99999999-2222-3333-4444-555555555555'


def _wait_for_kept_builds() -> None:
    """Block until the kept-record builder has nothing left to build."""
    deadline = time.perf_counter() + 10
    while time.perf_counter() < deadline:
        with snapshot_mod._keep_records_lock:
            if snapshot_mod._keep_worker is None and not snapshot_mod._keep_pending:
                return
        time.sleep(0.01)
    raise AssertionError('the kept builds did not finish')


def _kept_snapshot(keep: list[str]) -> dict:
    """Return a snapshot asked for once, waited out, and asked for again, as the page does on the fingerprint's change."""
    build_snapshot(keep=keep)
    _wait_for_kept_builds()
    return build_snapshot(keep=keep)


def _wsl_root(base: Path) -> SessionRoot:
    """Return a fake WSL root under *base*, with its registry folder made."""
    root = SessionRoot(origin='wsl:Ubuntu', label='Ubuntu', config_dir=base / 'cfg', proc_dir=base / 'proc', claude_temp_dir=base / 'tmp')
    (root.config_dir / 'sessions').mkdir(parents=True, exist_ok=True)
    return root


class KeptSessionTest(_RegistryFixture):
    def setUp(self) -> None:
        super().setUp()
        _wait_for_kept_builds()
        snapshot_mod._keep_lookup.clear()
        snapshot_mod._keep_records.clear()
        self.addCleanup(_wait_for_kept_builds)

    def _add_kept_transcript(self, session_id: str = _KEPT_ID, cwd: str = 'd:\\WebDev\\kept') -> Path:
        path = transcript_path(local_root(), session_id, cwd)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(_END_TURN, encoding='utf-8')
        return path

    def test_kept_id_without_registry_record_is_built_from_transcript(self) -> None:
        self._add_kept_transcript()

        sessions = _kept_snapshot([_KEPT_ID])['sessions']

        self.assertEqual([s['session_id'] for s in sessions], [_KEPT_ID])
        self.assertFalse(sessions[0]['alive'])
        self.assertIs(sessions[0]['kept'], True)
        self.assertIs(sessions[0]['is_history'], False)
        self.assertEqual(sessions[0]['origin'], local_root().origin)

    def test_kept_record_names_the_entrypoint_its_transcript_was_written_by(self) -> None:
        path = self._add_kept_transcript()
        entries = [
            {'type': 'user', 'timestamp': '2026-07-11T10:53:00Z', 'entrypoint': 'cli', 'message': {'content': 'hi'}},
            {'type': 'assistant', 'timestamp': '2026-07-11T10:54:00Z', 'entrypoint': 'claude-desktop',
             'message': {'stop_reason': 'end_turn', 'content': [{'type': 'text', 'text': 'x'}]}},
            # A subagent's entry is not the main conversation's writer.
            {'type': 'assistant', 'timestamp': '2026-07-11T10:54:05Z', 'isSidechain': True, 'entrypoint': 'sdk-ts',
             'message': {'stop_reason': 'end_turn', 'content': []}},
        ]
        path.write_text('\n'.join(json.dumps(entry) for entry in entries) + '\n', encoding='utf-8')

        sessions = _kept_snapshot([_KEPT_ID])['sessions']

        self.assertEqual(sessions[0]['entrypoint'], 'claude-desktop')

    def test_kept_record_without_a_well_formed_entrypoint_names_none(self) -> None:
        for value in (7, '', 'Claude Desktop', '<b>', ['claude-desktop'], None):
            with self.subTest(value=value):
                _wait_for_kept_builds()
                snapshot_mod._keep_records.clear()
                path = self._add_kept_transcript()
                path.write_text(json.dumps({'type': 'assistant', 'timestamp': '2026-07-11T10:54:00Z', 'entrypoint': value,
                                            'message': {'stop_reason': 'end_turn', 'content': []}}) + '\n', encoding='utf-8')

                sessions = _kept_snapshot([_KEPT_ID])['sessions']

                self.assertIsNone(sessions[0]['entrypoint'])

    def test_kept_id_already_live_is_not_duplicated(self) -> None:
        self._add_session(_KEPT_ID, 'd:\\WebDev\\kept')

        sessions = build_snapshot(keep=[_KEPT_ID])['sessions']

        self.assertEqual(len(sessions), 1)
        self.assertNotIn('kept', sessions[0])

    def test_an_ended_kept_session_still_listed_has_its_build_ready_when_it_ages_out(self) -> None:
        self._add_kept_transcript()

        # The regular pass still lists it as ended: no kept record yet, but the build is queued already.
        self.assertEqual(snapshot_mod._kept_records([_KEPT_ID], {_KEPT_ID: False}), [])
        _wait_for_kept_builds()

        # Aged out of the regular pass: the record is there on the very first poll.
        records = snapshot_mod._kept_records([_KEPT_ID], {})
        self.assertEqual([record['session_id'] for record in records], [_KEPT_ID])

    def test_a_live_kept_session_queues_no_build(self) -> None:
        self._add_kept_transcript()

        self.assertEqual(snapshot_mod._kept_records([_KEPT_ID], {_KEPT_ID: True}), [])
        _wait_for_kept_builds()

        self.assertNotIn(_KEPT_ID, snapshot_mod._keep_records)
        self.assertNotIn(_KEPT_ID, snapshot_mod._keep_pending)

    def test_a_job_queued_as_the_builder_stops_starts_a_new_builder(self) -> None:
        path = self._add_kept_transcript()
        stat = path.stat()
        real_loop = snapshot_mod._build_queued_kept_records
        calls: list[int] = []

        def loop_that_misses_a_late_job() -> None:
            calls.append(1)
            if len(calls) > 1:
                real_loop()
                return
            # Queued after the loop's last look at the queue, before the worker slot is released.
            with snapshot_mod._keep_records_lock:
                snapshot_mod._keep_pending[_KEPT_ID] = (local_root(), path, stat.st_mtime_ns, stat.st_size)

        with snapshot_mod._keep_records_lock:
            snapshot_mod._keep_worker = threading.current_thread()
        with mock.patch.object(snapshot_mod, '_build_queued_kept_records', side_effect=loop_that_misses_a_late_job):
            snapshot_mod._build_kept_records()
            _wait_for_kept_builds()

        # A successor ran the loop and built the late job.
        self.assertEqual(len(calls), 2)
        self.assertIn(_KEPT_ID, snapshot_mod._keep_records)

    def test_non_uuid_keep_entries_are_ignored(self) -> None:
        self._add_kept_transcript()

        self.assertEqual(build_snapshot(keep=['a', 7, None, {}, ['x']])['sessions'], [])
        self.assertEqual(build_snapshot(keep='not a list')['sessions'], [])

    def test_missing_transcript_yields_no_record(self) -> None:
        self.assertEqual(build_snapshot(keep=[_KEPT_ID])['sessions'], [])

    def test_fingerprint_changes_when_kept_transcript_grows(self) -> None:
        path = self._add_kept_transcript()
        before = registry_fingerprint([_KEPT_ID])

        with path.open('a', encoding='utf-8') as handle:
            handle.write(chr(10) + _END_TURN)

        self.assertNotEqual(before, registry_fingerprint([_KEPT_ID]))
        self.assertEqual(registry_fingerprint(), registry_fingerprint())

    def test_unchanged_transcript_is_not_rebuilt_and_its_age_advances(self) -> None:
        self._add_kept_transcript()
        real = history_mod.history_record

        with mock.patch.object(history_mod, 'history_record', side_effect=real) as build:
            first = _kept_snapshot([_KEPT_ID])['sessions'][0]
            with mock.patch.object(snapshot_mod.time, 'monotonic', return_value=time.monotonic() + 30):
                second = build_snapshot(keep=[_KEPT_ID])['sessions'][0]

        self.assertEqual(build.call_count, 1)
        self.assertAlmostEqual(second['age_seconds'] - first['age_seconds'], 30, delta=2)

    def test_changed_transcript_is_rebuilt(self) -> None:
        path = self._add_kept_transcript()
        real = history_mod.history_record

        with mock.patch.object(history_mod, 'history_record', side_effect=real) as build:
            _kept_snapshot([_KEPT_ID])
            with path.open('a', encoding='utf-8') as handle:
                handle.write(chr(10) + _END_TURN)
            stale = build_snapshot(keep=[_KEPT_ID])['sessions']
            _wait_for_kept_builds()

        self.assertEqual(build.call_count, 2)
        # While the rebuild runs, the record it replaces is still listed.
        self.assertEqual([s['session_id'] for s in stale], [_KEPT_ID])

    def test_cwd_less_transcript_gets_a_cwd(self) -> None:
        path = transcript_path(local_root(), _KEPT_ID, 'd:\\WebDev\\kept')
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(_END_TURN, encoding='utf-8')

        session = _kept_snapshot([_KEPT_ID])['sessions'][0]

        self.assertTrue(session['cwd'])

    def test_miss_is_retried_only_after_the_retry_interval(self) -> None:
        start = time.monotonic()
        with mock.patch.object(snapshot_mod, 'find_transcript', return_value=None) as find:
            with mock.patch.object(snapshot_mod.time, 'monotonic', return_value=start):
                build_snapshot(keep=[_KEEP_MISS_ID])
                build_snapshot(keep=[_KEEP_MISS_ID])
            self.assertEqual(find.call_count, 1)

            with mock.patch.object(snapshot_mod.time, 'monotonic', return_value=start + snapshot_mod._KEEP_RETRY_SECONDS + 1):
                build_snapshot(keep=[_KEEP_MISS_ID])
            self.assertEqual(find.call_count, 2)

    def test_lookup_cache_is_pruned_to_the_keep_set(self) -> None:
        self._add_kept_transcript()
        _kept_snapshot([_KEPT_ID])
        self.assertIn(_KEPT_ID, snapshot_mod._keep_lookup)

        build_snapshot(keep=[])

        self.assertNotIn(_KEPT_ID, snapshot_mod._keep_lookup)
        self.assertNotIn(_KEPT_ID, snapshot_mod._keep_records)

    def _slow_build(self, release: threading.Event):
        real = history_mod.history_record

        def build(path: Path, *args) -> dict | None:
            release.wait(10)
            return real(path, *args)

        return build

    def test_first_snapshot_does_not_wait_for_a_kept_build(self) -> None:
        self._add_kept_transcript()
        release = threading.Event()

        with mock.patch.object(history_mod, 'history_record', side_effect=self._slow_build(release)):
            started = time.perf_counter()
            first = build_snapshot(keep=[_KEPT_ID])['sessions']
            elapsed = time.perf_counter() - started
            release.set()
            _wait_for_kept_builds()

        self.assertEqual(first, [])
        self.assertLess(elapsed, 5)
        self.assertEqual([s['session_id'] for s in build_snapshot(keep=[_KEPT_ID])['sessions']], [_KEPT_ID])

    def test_fingerprint_changes_when_a_kept_build_completes(self) -> None:
        self._add_kept_transcript()
        release = threading.Event()

        with mock.patch.object(history_mod, 'history_record', side_effect=self._slow_build(release)):
            build_snapshot(keep=[_KEPT_ID])
            before = registry_fingerprint([_KEPT_ID])
            release.set()
            _wait_for_kept_builds()

        self.assertNotEqual(before, registry_fingerprint([_KEPT_ID]))

    def test_a_kept_session_on_a_stopped_distro_is_not_touched(self) -> None:
        wsl_root = _wsl_root(Path(self._temp.name) / 'wsl')
        path = transcript_path(wsl_root, _KEPT_ID, '/home/dev/kept')
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(_END_TURN, encoding='utf-8')
        with mock.patch.object(snapshot_mod, 'session_roots', return_value=[local_root(), wsl_root]):
            self.assertEqual([s['origin'] for s in _kept_snapshot([_KEPT_ID])['sessions']], [wsl_root.origin])

        real_stat = snapshot_mod._stat_transcript
        stats: list[Path] = []

        def recording_stat(target: Path) -> tuple[int, int] | None:
            stats.append(target)
            return real_stat(target)

        with mock.patch.object(snapshot_mod, '_stat_transcript', side_effect=recording_stat), \
                mock.patch.object(snapshot_mod, 'find_transcript', side_effect=AssertionError('searched')) as find:
            registry_fingerprint([_KEPT_ID])
            sessions = build_snapshot(keep=[_KEPT_ID])['sessions']

        self.assertEqual(stats, [])
        self.assertEqual(find.call_count, 0)
        self.assertEqual(sessions, [])
        self.assertIn(_KEPT_ID, snapshot_mod._keep_lookup)

        with mock.patch.object(snapshot_mod, 'session_roots', return_value=[local_root(), wsl_root]):
            self.assertEqual([s['origin'] for s in build_snapshot(keep=[_KEPT_ID])['sessions']], [wsl_root.origin])

    def test_a_wsl_desktop_chat_is_built_from_its_original_not_the_host_copy(self) -> None:
        wsl_root = _wsl_root(Path(self._temp.name) / 'wsl')
        prompt = json.dumps({'type': 'user', 'cwd': '/home/dev/proj', 'timestamp': '2026-07-11T10:54:00Z',
                             'message': {'role': 'user', 'content': 'x'}})
        lines = prompt + chr(10) + _END_TURN
        copy = Path(self._temp.name) / 'projects' / 'ssh-abc123' / f'{_KEPT_ID}.jsonl'
        copy.parent.mkdir(parents=True, exist_ok=True)
        copy.write_text(lines, encoding='utf-8')
        original = transcript_path(wsl_root, _KEPT_ID, '/home/dev/proj')
        original.parent.mkdir(parents=True, exist_ok=True)
        original.write_text(lines, encoding='utf-8')

        with mock.patch.object(snapshot_mod, 'session_roots', return_value=[local_root(), wsl_root]):
            sessions = _kept_snapshot([_KEPT_ID])['sessions']

        self.assertEqual([(s['origin'], s['cwd']) for s in sessions], [(wsl_root.origin, '/home/dev/proj')])

    def test_a_copy_without_an_original_is_still_kept(self) -> None:
        copy = Path(self._temp.name) / 'projects' / 'ssh-abc123' / f'{_KEPT_ID}.jsonl'
        copy.parent.mkdir(parents=True, exist_ok=True)
        copy.write_text(_END_TURN, encoding='utf-8')
        wsl_root = _wsl_root(Path(self._temp.name) / 'wsl')

        with mock.patch.object(snapshot_mod, 'session_roots', return_value=[local_root(), wsl_root]):
            sessions = _kept_snapshot([_KEPT_ID])['sessions']

        self.assertEqual([s['origin'] for s in sessions], [local_root().origin])

    def test_the_build_yields_before_every_chunk_of_a_large_transcript(self) -> None:
        path = self._add_kept_transcript()
        with path.open('a', encoding='utf-8') as handle:
            for _ in range(40):
                handle.write(chr(10) + _END_TURN)
        waits: list[int] = []
        chunk_bytes = path.stat().st_size // 4

        with mock.patch.object(transcript_mod, '_SCAN_CHUNK_BYTES', chunk_bytes), \
                mock.patch.object(snapshot_mod, 'wait_for_readers', side_effect=lambda: waits.append(1)):
            _kept_snapshot([_KEPT_ID])

        # Once before the build, then before each of the four chunks and the read that finds the end.
        self.assertGreaterEqual(len(waits), 5)

    def test_a_job_for_a_distro_that_stopped_is_dropped_untouched(self) -> None:
        wsl_root = _wsl_root(Path(self._temp.name) / 'wsl')
        path = transcript_path(wsl_root, _KEPT_ID, '/home/dev/kept')
        with snapshot_mod._keep_records_lock:
            snapshot_mod._keep_pending[_KEPT_ID] = (wsl_root, path, 1, 2)

        with mock.patch.object(snapshot_mod, 'session_roots', return_value=[local_root()]), \
                mock.patch.object(history_mod, 'history_record', side_effect=AssertionError('read')) as build:
            snapshot_mod._build_kept_records()

        self.assertEqual(build.call_count, 0)
        self.assertEqual(snapshot_mod._keep_pending, {})
        self.assertNotIn(_KEPT_ID, snapshot_mod._keep_records)

    def test_a_failure_outside_the_build_does_not_end_the_builder(self) -> None:
        self._add_kept_transcript()
        other = '22222222-2222-3333-4444-555555555555'
        self._add_kept_transcript(other)
        calls: list[int] = []

        def flaky() -> None:
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError('boom')

        with mock.patch.object(snapshot_mod, 'wait_for_readers', side_effect=flaky):
            build_snapshot(keep=[_KEPT_ID])
            _wait_for_kept_builds()
            sessions = _kept_snapshot([other])['sessions']

        self.assertEqual([s['session_id'] for s in sessions], [other])
        self.assertIsNone(snapshot_mod._keep_worker)


class WorktreeSessionTest(_RegistryFixture):
    """A session that entered a git worktree: the registry names the worktree, the transcript stays with the project."""

    _ID = '2ee860e9-a20e-4a39-bc18-3c87e9c6ec19'
    _LAUNCH = 'd:\\WebDev\\app'
    _WORKTREE = 'D:\\WebDev\\app-worktrees\\feature'

    def setUp(self) -> None:
        super().setUp()
        worktree_state = json.dumps({'type': 'worktree-state', 'sessionId': self._ID, 'worktreeSession': {
            'originalCwd': self._LAUNCH, 'worktreeName': 'feature', 'worktreePath': self._WORKTREE, 'worktreeBranch': 'wt/feature',
        }})
        # Registered under the launch directory, then moved: the registry follows
        # the session into the worktree, the transcript does not.
        self._add_session_with_transcript(self._ID, self._LAUNCH, worktree_state + '\n' + _END_TURN + '\n')
        registry = Path(self._temp.name) / 'sessions' / f'{self._ID}.json'
        record = json.loads(registry.read_text(encoding='utf-8'))
        registry.write_text(json.dumps({**record, 'cwd': self._WORKTREE}), encoding='utf-8')

    def test_the_session_is_read_from_its_project_and_names_its_worktree(self) -> None:
        session = next(s for s in build_snapshot()['sessions'] if s['session_id'] == self._ID)

        self.assertTrue(session['has_transcript'])
        self.assertEqual(session['last_stop_reason'], 'end_turn')
        self.assertEqual(session['cwd'], self._LAUNCH)
        self.assertEqual(session['worktree_cwd'], self._WORKTREE)
        self.assertEqual(session['worktree_branch'], 'wt/feature')

    def test_an_ordinary_session_names_no_worktree(self) -> None:
        self._add_session('a', 'd:\\WebDev\\one')

        session = next(s for s in build_snapshot()['sessions'] if s['session_id'] == 'a')

        self.assertIsNone(session['worktree_cwd'])
        self.assertIsNone(session['worktree_branch'])

    def test_the_fingerprint_follows_the_transcript_it_is_read_from(self) -> None:
        before = registry_fingerprint()

        with transcript_path(local_root(), self._ID, self._LAUNCH).open('a', encoding='utf-8') as handle:
            handle.write(_END_TURN + '\n')

        self.assertNotEqual(before, registry_fingerprint())


class MentionTest(unittest.TestCase):
    """A Desktop session linked in a reply is reported under its session id."""

    def test_only_other_sessions_of_the_same_root_resolve(self) -> None:
        def record(origin: str, session_id: str, host_session_id: str | None) -> dict:
            return {'origin': origin, 'session_id': session_id, 'host_session_id': host_session_id, 'pid': 1, 'started_at': None}

        records = [record('local', 'a', 'local_a'), record('local', 'b', 'local_b'), record('local', 'c', None), record('wsl:Ubuntu', 'd', 'local_d')]
        index = snapshot_mod._desktop_index([(local_root(), item) for item in records], {})

        self.assertEqual(snapshot_mod._mentioned_sessions(('local_b', 'local_a', 'local_d', 'local_gone', 'local_b'), records[0], index), ['b'])

    def test_a_desktop_id_on_several_records_means_the_live_then_the_newest_one(self) -> None:
        def pair(session_id: str, pid: int, started_at: float | None) -> tuple:
            return local_root(), {'origin': 'local', 'session_id': session_id, 'host_session_id': 'local_x', 'pid': pid, 'started_at': started_at}

        pairs = [pair('undated', 1, None), pair('live', 2, 10.0), pair('newest', 3, 30.0), pair('older', 4, 20.0)]
        alive = {('local', 2): ProcessInfo(alive=True, tool_running=False)}

        self.assertEqual(snapshot_mod._desktop_index(pairs, alive), {('local', 'local_x'): 'live'})
        self.assertEqual(snapshot_mod._desktop_index(pairs, {}), {('local', 'local_x'): 'newest'})

    def test_a_background_task_reports_its_age_and_lifetime(self) -> None:
        with mock.patch.object(snapshot_mod.time, 'time', return_value=1000.0):
            self.assertEqual(snapshot_mod._background_task_record(BackgroundTask('monitor', 'Gates', 900.0, 1060.0)),
                             {'label': 'Gates', 'age_seconds': 100.0, 'expires_in_seconds': 60.0})
            self.assertIsNone(snapshot_mod._background_task_record(BackgroundTask('command', 'x', 900.0))['expires_in_seconds'])


class MessagePeerTest(unittest.TestCase):
    """A message to or from another session is reported under that session's id."""

    _SOCKET = r'\\.\pipe\LOCAL\cc-msg-1'

    def _pairs(self) -> tuple[list, dict]:
        def record(session_id: str, pid: int, name: str, **extra: object) -> dict:
            return {'origin': 'local', 'session_id': session_id, 'pid': pid, 'name': name, 'former_names': (), 'messaging_socket': None, **extra}

        pairs = [
            (local_root(), record('ended', 1, 'Photo editor')),
            (local_root(), record('editor', 2, 'Photo editor', messaging_socket=self._SOCKET, former_names=('Old editor',))),
        ]
        probe_map = {('local', 1): ProcessInfo(alive=False, tool_running=False), ('local', 2): ProcessInfo(alive=True, tool_running=False)}

        return pairs, probe_map

    def test_an_address_and_a_name_resolve_to_the_live_session(self) -> None:
        pairs, probe_map = self._pairs()
        peers = snapshot_mod._peer_index(pairs, probe_map)
        now = time.time()
        messages = (
            MessageEvent('sent', 'uds:' + self._SOCKET, now),
            MessageEvent('received', 'uds:' + self._SOCKET, now, 'Photo editor'),
            MessageEvent('sent', 'photo EDITOR', now),
            MessageEvent('sent', 'Old editor', now),
            MessageEvent('received', 'a1b2c3d4e5f6a7b8c', now, 'Explore', True),
            MessageEvent('received', 'a0f3e3d3b43428336', now, '', True, 'stopped'),
        )

        records = snapshot_mod._recent_messages(messages, 'local', peers)

        self.assertEqual([(item['peer'], item['label']) for item in records], [
            ('editor', 'Photo editor'), ('editor', 'Photo editor'), ('editor', 'Photo editor'), ('editor', 'Photo editor'),
            ('a1b2c3d4e5f6a7b8c', 'Explore'), ('a0f3e3d3b43428336', ''),
        ])
        # How a background agent ended travels with its hand-back.
        self.assertEqual([item['outcome'] for item in records[-2:]], ['', 'stopped'])
        # Another origin's sessions are not this one's peers.
        self.assertEqual(snapshot_mod._recent_messages(messages[2:3], 'wsl:Ubuntu', peers)[0]['peer'], 'photo EDITOR')

    def test_an_unknown_address_never_reaches_the_snapshot(self) -> None:
        now = time.time()
        messages = (MessageEvent('received', 'uds:' + self._SOCKET, now, 'Gone session'), MessageEvent('sent', 'uds:' + self._SOCKET, now))

        records = snapshot_mod._recent_messages(messages, 'local', {})

        self.assertEqual([(item['peer'], item['label']) for item in records], [('Gone session', 'Gone session')])
        self.assertNotIn('cc-msg', json.dumps(records))


def _write_stat(proc_dir: Path, pid: int, comm: str, ppid: int, starttime: int) -> None:
    """Write a synthetic ``/proc/<pid>/stat`` entry (mirrors ``tests/test_wsl.py``'s helper)."""
    entry = proc_dir / str(pid)
    entry.mkdir(parents=True, exist_ok=True)
    fields3plus = ['S', str(ppid), '1', '1', '0', '-1', '4194304', '0', '0', '0', '0',
                   '50', '10', '0', '0', '20', '0', '4', '0', str(starttime), '1000000', '500']
    (entry / 'stat').write_text(f'{pid} ({comm}) ' + ' '.join(fields3plus), encoding='utf-8')


class MultiRootSnapshotTest(_RegistryFixture):
    """Snapshot assembly across the Windows fixture root and a fake WSL root together.

    The WSL side gets its own temp dir standing in for a distro's ``.claude``
    (``config_dir``) and ``/proc`` (``proc_dir``), built the same way
    ``tests/test_wsl.py`` builds one for ``probe_wsl_sessions`` directly - here
    it runs through the full ``build_snapshot``/``registry_fingerprint``/
    ``live_or_recent_ids`` pipeline instead, with ``session_roots`` patched
    (overriding the single-root pin from ``_RegistryFixture.setUp``) to return
    both roots together.
    """

    _WSL_PID = 100
    _WSL_STARTTIME = 5000
    _WSL_SESSION_ID = 'wsl-sid'
    _WSL_CWD = '/home/dev/proj'

    def setUp(self) -> None:
        super().setUp()
        wsl_temp = tempfile.TemporaryDirectory()
        self.addCleanup(wsl_temp.cleanup)
        self._wsl_root = SessionRoot(
            origin='wsl:U', label='U',
            config_dir=Path(wsl_temp.name) / 'cfg',
            proc_dir=Path(wsl_temp.name) / 'proc',
            claude_temp_dir=Path(wsl_temp.name) / 'tmp',
        )
        (self._wsl_root.config_dir / 'sessions').mkdir(parents=True)

    def _roots(self) -> list[SessionRoot]:
        return [local_root(), self._wsl_root]

    def _add_wsl_session(self, session_id: str, cwd: str, pid: int, transcript: str = _END_TURN) -> None:
        # procStart here is Linux ticks-since-boot (matching /proc/<pid>/stat
        # field 22, see wsl.probe_wsl_sessions), not the .NET wall-clock ticks
        # a native Windows registry record carries under the same field name -
        # each root's own prober is what gives the raw integer its meaning.
        sessions = self._wsl_root.config_dir / 'sessions'
        (sessions / f'{session_id}.json').write_text(
            json.dumps({'pid': pid, 'sessionId': session_id, 'cwd': cwd, 'name': session_id, 'kind': 'interactive',
                        'procStart': self._WSL_STARTTIME}),
            encoding='utf-8',
        )
        path = transcript_path(self._wsl_root, session_id, cwd)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(transcript, encoding='utf-8')
        _write_stat(self._wsl_root.proc_dir, pid, 'claude', 1, self._WSL_STARTTIME)

    def test_wsl_session_appears_with_origin_and_populated_transcript_state(self) -> None:
        self._add_wsl_session(self._WSL_SESSION_ID, self._WSL_CWD, self._WSL_PID)

        with mock.patch.object(snapshot_mod, 'session_roots', return_value=self._roots()):
            snapshot = build_snapshot()

        session = next(s for s in snapshot['sessions'] if s['session_id'] == self._WSL_SESSION_ID)
        self.assertEqual(session['origin'], 'wsl:U')
        self.assertEqual(session['origin_label'], 'U')
        self.assertTrue(session['alive'])
        self.assertTrue(session['has_transcript'])
        self.assertEqual(session['last_entry_kind'], 'assistant')
        self.assertEqual(session['last_stop_reason'], 'end_turn')
        self.assertIsNotNone(session['age_seconds'])

    def test_pid_collision_between_windows_and_wsl_roots_is_independent(self) -> None:
        self._add_wsl_session(self._WSL_SESSION_ID, self._WSL_CWD, self._WSL_PID)

        # A Windows-root record with the SAME raw pid number, forced not-alive
        # via a deliberately mismatched procStart (the recycled-pid guard in
        # process_probe) so the assertion never depends on whether pid 100
        # happens to be a real live process on the machine running this test -
        # only on whether the two roots' probes stay independent of each other.
        sessions = Path(self._temp.name) / 'sessions'
        (sessions / 'win-sid.json').write_text(
            json.dumps({'pid': self._WSL_PID, 'sessionId': 'win-sid', 'cwd': 'd:\\WebDev\\collide',
                        'kind': 'interactive', 'procStart': '1'}),
            encoding='utf-8',
        )

        with mock.patch.object(snapshot_mod, 'session_roots', return_value=self._roots()):
            snapshot = build_snapshot()

        sessions_by_id = {s['session_id']: s for s in snapshot['sessions']}
        self.assertTrue(sessions_by_id[self._WSL_SESSION_ID]['alive'])
        # The Windows record either reads not-alive or is dropped entirely (it
        # has no transcript, so it does not qualify for ended-session
        # retention) - either way it must never inherit the WSL pid's liveness.
        if 'win-sid' in sessions_by_id:
            self.assertFalse(sessions_by_id['win-sid']['alive'])

    def test_fingerprint_includes_both_origins_and_reacts_to_wsl_transcript_growth(self) -> None:
        self._add_wsl_session(self._WSL_SESSION_ID, self._WSL_CWD, self._WSL_PID)
        self._add_session('win-sid', 'd:\\WebDev\\two')

        with mock.patch.object(snapshot_mod, 'session_roots', return_value=self._roots()):
            before = registry_fingerprint()

            parts = before.split('|')
            self.assertTrue(any(part.startswith('local:') for part in parts))
            self.assertTrue(any(part.startswith('wsl:U:') for part in parts))

            path = transcript_path(self._wsl_root, self._WSL_SESSION_ID, self._WSL_CWD)
            with path.open('a', encoding='utf-8') as handle:
                handle.write('\n' + _END_TURN)

            after = registry_fingerprint()

        self.assertNotEqual(before, after)

    def test_live_or_recent_ids_includes_the_live_wsl_session(self) -> None:
        self._add_wsl_session(self._WSL_SESSION_ID, self._WSL_CWD, self._WSL_PID)

        with mock.patch.object(snapshot_mod, 'session_roots', return_value=self._roots()):
            ids = live_or_recent_ids()

        self.assertIn(self._WSL_SESSION_ID, ids)

class PinStatusTest(_RegistryFixture):
    _PIN_ID = '33333333-3333-4333-8333-333333333333'

    def _add_transcript(self, root: SessionRoot, cwd: str = 'd:/WebDev/pinned') -> None:
        path = transcript_path(root, self._PIN_ID, cwd)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(_END_TURN, encoding='utf-8')

    def _wsl_root(self) -> SessionRoot:
        wsl_dir = Path(self._temp.name) / 'wsl'
        return SessionRoot(
            origin='wsl:Ubuntu', label='Ubuntu', config_dir=wsl_dir / 'cfg', proc_dir=wsl_dir / 'proc', claude_temp_dir=wsl_dir / 'tmp',
        )

    def _status(self, origin: str, roots: list[SessionRoot] | None = None) -> dict[str, str]:
        with mock.patch.object(snapshot_mod, 'session_roots', return_value=roots if roots is not None else [local_root()]):
            return snapshot_mod.pin_status([{'id': self._PIN_ID, 'origin': origin}])

    def test_present_when_transcript_exists_under_any_root(self) -> None:
        wsl_root = self._wsl_root()
        self._add_transcript(wsl_root)

        self.assertEqual(self._status(local_root().origin, [local_root(), wsl_root]), {self._PIN_ID: 'present'})

    def test_missing_when_own_root_listed_and_no_transcript(self) -> None:
        self.assertEqual(self._status(local_root().origin), {self._PIN_ID: 'missing'})

    def test_unreachable_root_is_unknown(self) -> None:
        self.assertEqual(self._status('wsl:Ubuntu'), {self._PIN_ID: 'unknown'})

    def test_listing_failure_on_a_reachable_root_is_unknown(self) -> None:
        with mock.patch('agent_monitor_for_claude.paths.os.scandir', side_effect=PermissionError('locked')):
            status = self._status(local_root().origin)

        self.assertEqual(status, {self._PIN_ID: 'unknown'})

    def test_unreadable_project_folder_is_unknown(self) -> None:
        self._add_transcript(local_root(), 'd:/WebDev/other')
        real_stat = os.stat

        def flaky_stat(path: object, *args: object, **kwargs: object) -> os.stat_result:
            if str(path).endswith(f'{self._PIN_ID}.jsonl'):
                raise PermissionError('locked')
            return real_stat(path, *args, **kwargs)

        with mock.patch('agent_monitor_for_claude.paths.os.stat', side_effect=flaky_stat):
            status = self._status(local_root().origin)

        self.assertEqual(status, {self._PIN_ID: 'unknown'})

    def test_match_elsewhere_is_present_despite_an_unreadable_root(self) -> None:
        self._add_transcript(local_root())
        wsl_root = self._wsl_root()

        status = self._status(local_root().origin, [wsl_root, local_root()])

        self.assertEqual(status, {self._PIN_ID: 'present'})

    def test_registered_session_without_a_transcript_is_present(self) -> None:
        # A session that has not written its transcript yet (status new) still exists.
        record = {'pid': os.getpid(), 'sessionId': self._PIN_ID, 'cwd': 'd:/WebDev/pinned', 'kind': 'interactive'}
        (Path(self._temp.name) / 'sessions' / 'pinned.json').write_text(json.dumps(record), encoding='utf-8')

        self.assertEqual(self._status(local_root().origin), {self._PIN_ID: 'present'})

    def test_invalid_refs_are_skipped(self) -> None:
        refs = ['text', None, {'id': 'not-a-uuid', 'origin': 'local'}, {'id': self._PIN_ID}, {'id': 5, 'origin': 'local'}]

        self.assertEqual(snapshot_mod.pin_status(refs), {})
        self.assertEqual(snapshot_mod.pin_status('nope'), {})


if __name__ == '__main__':
    unittest.main()
