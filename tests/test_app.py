"""Tests for the _MonitorApi bridge behavior."""
from __future__ import annotations

import io
import json
import tempfile
import unittest
from collections.abc import Callable
from pathlib import Path
from unittest import mock

from agent_monitor_for_claude import app, window_focus
from agent_monitor_for_claude.app import _LOG_MAX_LEN, _MonitorApi, _sanitize_log
from agent_monitor_for_claude.paths import SessionRoot, cwd_to_slug, local_root
from agent_monitor_for_claude.process_probe import ChildProcessStat, ProcessDetails
from agent_monitor_for_claude.tasks import TaskInfo


class SanitizeLogTest(unittest.TestCase):
    def test_escapes_control_and_surrogate_chars(self) -> None:
        self.assertEqual(_sanitize_log('hello'), 'hello')
        self.assertEqual(_sanitize_log('a\tb\nc'), 'a\tb\nc')   # tab/newline are kept
        self.assertNotIn('\x1b', _sanitize_log('\x1b[2Jx'))     # ESC (ANSI/OSC) escaped
        self.assertNotIn('\x07', _sanitize_log('\x07'))         # BEL escaped
        self.assertNotIn('\x7f', _sanitize_log('\x7f'))         # DEL escaped
        self.assertNotIn('\ud800', _sanitize_log('x\ud800y'))   # lone surrogate escaped
        self.assertIn('emoji \U0001f600', _sanitize_log('emoji \U0001f600'))  # real high chars kept

    def test_caps_length(self) -> None:
        out = _sanitize_log('a' * (_LOG_MAX_LEN + 500))
        self.assertTrue(out.endswith('...'))
        self.assertLessEqual(len(out), _LOG_MAX_LEN + 3)


class LogSanitizeTest(unittest.TestCase):
    def test_log_strips_control_chars_from_output(self) -> None:
        api = _MonitorApi()
        buf = io.StringIO()
        with mock.patch.object(app.sys, 'stderr', buf):
            api.log('\x1b[2Jhi')
        out = buf.getvalue()
        self.assertNotIn('\x1b', out)
        self.assertIn('hi', out)


class ScratchpadPathTest(unittest.TestCase):
    _SESSION = '6e22e66f-6298-442a-9762-2a5b65052389'
    _CWD = r'D:\WebDev\vs-edge264'

    def setUp(self) -> None:
        self._tmp = tempfile.mkdtemp()
        patcher = mock.patch('tempfile.gettempdir', return_value=self._tmp)
        patcher.start()
        self.addCleanup(patcher.stop)
        # Pin origin resolution to this fixture's own local_root() (built after the
        # tempdir patch above, so its claude_temp_dir matches self._scratch) - without
        # this, scratchpad_path's now-real root_for_origin('local') call would reach
        # the real roots.session_roots() and thus real WSL discovery on every test here.
        self._local_root = local_root()
        self._scratch = self._local_root.claude_temp_dir / cwd_to_slug(self._CWD) / self._SESSION / 'scratchpad'
        root_patcher = mock.patch.object(app, 'root_for_origin', side_effect=lambda origin: self._local_root if origin == 'local' else None)
        root_patcher.start()
        self.addCleanup(root_patcher.stop)

    def test_returns_path_only_when_directory_exists(self) -> None:
        api = _MonitorApi()
        self.assertEqual(api.scratchpad_path(self._SESSION, self._CWD), '')

        self._scratch.mkdir(parents=True)
        self.assertEqual(api.scratchpad_path(self._SESSION, self._CWD), str(self._scratch))

    def test_rejects_bad_input(self) -> None:
        api = _MonitorApi()
        self.assertEqual(api.scratchpad_path('', self._CWD), '')
        self.assertEqual(api.scratchpad_path(self._SESSION, ''), '')
        self.assertEqual(api.scratchpad_path(None, None), '')
        # A non-UUID session id (e.g. a traversal attempt) is refused before it
        # is ever built into a path.
        self.assertEqual(api.scratchpad_path('..\\..\\Windows', self._CWD), '')
        self.assertEqual(api.scratchpad_path('not-a-uuid', self._CWD), '')


class TranscriptPathTest(unittest.TestCase):
    """The row menu's transcript entry: a path only for a real file inside ``projects/``."""

    _SESSION = '6e22e66f-6298-442a-9762-2a5b65052389'
    _CWD = r'D:\WebDev\vs-edge264'

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self._root = SessionRoot('local', None, Path(tmp.name) / '.claude', None, Path(tmp.name) / 'temp')
        self._transcript = self._root.config_dir / 'projects' / cwd_to_slug(self._CWD) / f'{self._SESSION}.jsonl'

        # Pin origin resolution to this fixture's root, so the real roots.session_roots()
        # - and with it real WSL discovery - is never reached from a test.
        patcher = mock.patch.object(app, 'root_for_origin', side_effect=lambda origin: self._root if origin == 'local' else None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_returns_path_only_when_file_exists(self) -> None:
        api = _MonitorApi()
        self.assertEqual(api.transcript_path(self._SESSION, self._CWD), '')

        self._transcript.parent.mkdir(parents=True)
        self._transcript.write_text('{}\n', encoding='utf-8')
        self.assertEqual(api.transcript_path(self._SESSION, self._CWD), str(self._transcript.resolve()))

    def test_never_opens_the_transcript(self) -> None:
        # The menu entry needs the path, not the content: this stays a stat, never
        # a read - the transcript is conversation content, which no bridge method
        # outside the encapsulated search may touch.
        self._transcript.parent.mkdir(parents=True)
        self._transcript.write_text('{}\n', encoding='utf-8')

        api = _MonitorApi()
        with mock.patch('builtins.open', side_effect=AssertionError('the transcript must not be opened')):
            self.assertEqual(api.transcript_path(self._SESSION, self._CWD), str(self._transcript.resolve()))

    def test_a_directory_of_that_name_is_not_a_transcript(self) -> None:
        # The session's subagent folder is a sibling of the same stem; only the
        # file may ever be handed out.
        self._transcript.mkdir(parents=True)
        api = _MonitorApi()
        self.assertEqual(api.transcript_path(self._SESSION, self._CWD), '')

    def test_rejects_bad_input(self) -> None:
        api = _MonitorApi()
        self.assertEqual(api.transcript_path('', self._CWD), '')
        self.assertEqual(api.transcript_path(self._SESSION, ''), '')
        self.assertEqual(api.transcript_path(None, None), '')
        # A non-UUID session id (e.g. a traversal attempt) is refused before it is
        # ever built into a path.
        self.assertEqual(api.transcript_path('..\\..\\Windows', self._CWD), '')
        self.assertEqual(api.transcript_path('not-a-uuid', self._CWD), '')

    def test_traversal_in_cwd_stays_inside_projects(self) -> None:
        # cwd_to_slug leaves no separator to traverse with, so a cwd made of them
        # is just an oddly named project folder - and one that holds no transcript.
        api = _MonitorApi()
        self.assertEqual(api.transcript_path(self._SESSION, '..\\..'), '')

    def test_a_path_outside_projects_is_refused(self) -> None:
        # The confinement check is the backstop behind the path builder: a real
        # file that resolves outside projects/ is refused however it got there.
        outside = self._root.config_dir / f'{self._SESSION}.jsonl'
        outside.parent.mkdir(parents=True, exist_ok=True)
        outside.write_text('{}\n', encoding='utf-8')

        api = _MonitorApi()
        with mock.patch.object(app, '_transcript_path', return_value=outside):
            self.assertEqual(api.transcript_path(self._SESSION, self._CWD), '')

    def test_unknown_origin_is_refused(self) -> None:
        api = _MonitorApi()
        self.assertEqual(api.transcript_path(self._SESSION, self._CWD, origin='gone:X'), '')
        self.assertEqual(api.transcript_path(self._SESSION, self._CWD, origin=123), '')


class SessionTextsTest(unittest.TestCase):
    """The details' whole texts: the current call and the last reply uncut, and a subagent's task."""

    _SESSION = '6e22e66f-6298-442a-9762-2a5b65052389'
    _CWD = r'D:\WebDev\vs-edge264'

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self._root = SessionRoot('local', None, Path(tmp.name) / '.claude', None, Path(tmp.name) / 'temp')
        self._transcript = self._root.config_dir / 'projects' / cwd_to_slug(self._CWD) / f'{self._SESSION}.jsonl'
        self._transcript.parent.mkdir(parents=True)
        patcher = mock.patch.object(app, 'root_for_origin', side_effect=lambda origin: self._root if origin == 'local' else None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_the_current_call_and_the_last_reply_come_whole(self) -> None:
        command = 'echo ' + 'x' * 3000
        reply = 'Done. ' + 'y' * 3000
        lines = [
            {'type': 'assistant', 'timestamp': '2026-07-11T10:00:00Z', 'message': {'stop_reason': 'end_turn', 'content': [{'type': 'text', 'text': reply}]}},
            {'type': 'user', 'timestamp': '2026-07-11T10:01:00Z', 'message': {'content': 'again'}},
            {'type': 'assistant', 'timestamp': '2026-07-11T10:01:05Z', 'message': {'stop_reason': 'tool_use', 'content': [
                {'type': 'tool_use', 'id': 't1', 'name': 'Bash', 'input': {'command': command}}]}},
        ]
        self._transcript.write_text('\n'.join(json.dumps(line) for line in lines) + '\n', encoding='utf-8')

        texts = _MonitorApi().get_session_texts(self._SESSION, self._CWD)

        self.assertEqual(texts['current_tool']['text'], command)
        self.assertEqual(texts['last_reply'], reply)

    def test_the_session_activity_lists_its_own_steps(self) -> None:
        lines = [
            {'type': 'assistant', 'timestamp': '2026-07-11T10:00:00Z', 'message': {'stop_reason': 'tool_use', 'content': [
                {'type': 'tool_use', 'id': 't1', 'name': 'Grep', 'input': {'pattern': 'todo'}}]}},
            {'type': 'user', 'timestamp': '2026-07-11T10:00:01Z', 'message': {'content': [
                {'type': 'tool_result', 'tool_use_id': 't1', 'is_error': True, 'content': 'Exit code 2'}]}},
        ]
        self._transcript.write_text('\n'.join(json.dumps(line) for line in lines) + '\n', encoding='utf-8')
        api = _MonitorApi()

        activity = api.get_session_activity(self._SESSION, self._CWD)

        self.assertFalse(activity['partial'])
        self.assertEqual([(step['tool'], step['outcome'], step['exit_code']) for step in activity['steps']], [('Grep', 'failed', 2)])
        self.assertIsNone(api.get_session_activity('../' + self._SESSION, self._CWD))
        self.assertIsNone(api.get_session_activity(self._SESSION, ''))
        self.assertIsNone(api.get_session_activity(self._SESSION, self._CWD, origin='gone:X'))
        self.assertIsNone(api.get_session_activity('6e22e66f-6298-442a-9762-2a5b65052380', self._CWD))

    def test_session_texts_refuse_a_bad_request(self) -> None:
        api = _MonitorApi()
        self.assertIsNone(api.get_session_texts(self._SESSION, self._CWD))
        self.assertIsNone(api.get_session_texts('../' + self._SESSION, self._CWD))
        self.assertIsNone(api.get_session_texts(self._SESSION, ''))
        self.assertIsNone(api.get_session_texts(self._SESSION, self._CWD, origin='gone:X'))

    def test_an_agents_task_is_read_only_for_a_valid_request(self) -> None:
        agents = self._transcript.parent / self._SESSION / 'subagents'
        agents.mkdir(parents=True)
        (agents / 'agent-a1b2c3d4e5f6a7b8c.jsonl').write_text(json.dumps({'type': 'user', 'message': {'content': 'The task'}}) + '\n', encoding='utf-8')
        api = _MonitorApi()

        self.assertEqual(api.get_agent_texts(self._SESSION, 'a1b2c3d4e5f6a7b8c'), {'task': 'The task', 'result': '', 'steps': []})
        self.assertIsNone(api.get_agent_texts('not-a-uuid', 'a1b2c3d4e5f6a7b8c'))
        self.assertIsNone(api.get_agent_texts(self._SESSION, '../a1b2c3d4e5f6a7b8c'))
        self.assertIsNone(api.get_agent_texts(self._SESSION, 17))
        self.assertIsNone(api.get_agent_texts(self._SESSION, 'a1b2c3d4e5f6a7b8c', origin='gone:X'))


class RunSearchFailureTest(unittest.TestCase):
    """An unexpected backend failure must not read as a successful empty search."""

    def test_backend_failure_is_reported_as_error_not_empty(self) -> None:
        api = _MonitorApi()
        api._search_seq = 7
        pushes: list[tuple] = []
        api._push_search = lambda *args: pushes.append(args)  # type: ignore[method-assign]

        with mock.patch('agent_monitor_for_claude.app.run_search', side_effect=RuntimeError('boom')):
            api._run_search('query', [], {}, 7)

        self.assertEqual(len(pushes), 1)
        _seq, _processed, _total, _matches, done, error = pushes[0]
        self.assertTrue(done, 'the progress state must still be cleared')
        self.assertTrue(error, 'a backend failure must be reported as an error, not a clean "no matches" result')

    def test_superseded_failure_pushes_nothing(self) -> None:
        # If the search was superseded, a late failure must stay silent.
        api = _MonitorApi()
        api._search_seq = 9  # newer than the failing search's seq
        pushes: list[tuple] = []
        api._push_search = lambda *args: pushes.append(args)  # type: ignore[method-assign]

        with mock.patch('agent_monitor_for_claude.app.run_search', side_effect=RuntimeError('boom')):
            api._run_search('query', [], {}, 7)

        self.assertEqual(pushes, [])


class FocusSessionPidTest(unittest.TestCase):
    def test_non_finite_pid_returns_false_without_raising(self) -> None:
        # int(float('inf')) raises OverflowError (not caught by TypeError/ValueError);
        # a non-finite pid must degrade to a graceful False, never propagate.
        api = _MonitorApi()
        self.assertFalse(api.focus_session(float('inf')))
        self.assertFalse(api.focus_session(float('-inf')))
        self.assertFalse(api.focus_session(float('nan')))


class FocusSessionOriginTest(unittest.TestCase):
    """A WSL-origin session has no Windows process, so focusing it must never touch pid-based Win32 APIs.

    A Windows pid can be recycled for an unrelated process, so handing a WSL session's Linux pid to
    ``focus_session_window`` (which walks the ancestor chain and calls Win32 window APIs) could raise
    the wrong window entirely.  For a ``wsl:`` origin the pid must never even be inspected - the
    session's terminal is found purely by title, via ``focus_terminal_window``.
    """

    def test_wsl_origin_uses_terminal_title_route_only(self) -> None:
        api = _MonitorApi()
        with mock.patch.object(app, 'focus_session_window') as focus_window, \
             mock.patch.object(app, 'focus_terminal_window', return_value=True) as focus_terminal:
            result = api.focus_session(12345, session_title='My Session', origin='wsl:Ubuntu')

        self.assertTrue(result)
        focus_window.assert_not_called()
        focus_terminal.assert_called_once_with('My Session')

    def test_wsl_origin_ignores_an_invalid_pid(self) -> None:
        # pid validation must be skipped entirely for a WSL origin: a value that would raise on
        # int() must not stop the title-based route, since the pid is never used for it.
        api = _MonitorApi()
        with mock.patch.object(app, 'focus_session_window') as focus_window, \
             mock.patch.object(app, 'focus_terminal_window', return_value=False) as focus_terminal:
            result = api.focus_session(float('nan'), session_title='Some Title', origin='wsl:Ubuntu')

        self.assertFalse(result)
        focus_window.assert_not_called()
        focus_terminal.assert_called_once_with('Some Title')

    def test_windows_origin_never_calls_focus_terminal_window(self) -> None:
        api = _MonitorApi()
        with mock.patch.object(app, 'focus_session_window', return_value=True) as focus_window, \
             mock.patch.object(app, 'focus_terminal_window') as focus_terminal:
            result = api.focus_session(4242, project_name='proj', session_title='title')

        self.assertTrue(result)
        focus_window.assert_called_once_with(4242, 'proj', 'title')
        focus_terminal.assert_not_called()

    def test_wsl_origin_still_combines_with_vscode_deeplink(self) -> None:
        # for WSL, vscode_deeplink will be False from the registry data we have, but the code path
        # stays consistent with the native route: raise the terminal, then try the deep link too.
        api = _MonitorApi()
        with mock.patch.object(app, 'focus_session_window') as focus_window, \
             mock.patch.object(app, 'focus_terminal_window', return_value=True), \
             mock.patch.object(app, 'open_vscode_session', return_value=True) as open_vscode, \
             mock.patch.object(app.time, 'sleep') as sleep_mock:
            result = api.focus_session(
                1, session_id='a7a12d93-e700-4d96-b024-689a35c12bc2', vscode_deeplink=True,
                session_title='title', origin='wsl:Ubuntu',
            )

        self.assertTrue(result)
        focus_window.assert_not_called()
        sleep_mock.assert_called_once()
        open_vscode.assert_called_once_with('a7a12d93-e700-4d96-b024-689a35c12bc2')


class FocusSessionEntrypointTest(unittest.TestCase):
    """A WSL session of an application with a window of its own is found by that window's owner."""

    def test_wsl_desktop_session_uses_the_entrypoint_route(self) -> None:
        api = _MonitorApi()
        with mock.patch.object(app, 'focus_session_window') as focus_window, \
             mock.patch.object(app, 'focus_entrypoint_window', return_value=True) as focus_entrypoint, \
             mock.patch.object(app, 'focus_terminal_window') as focus_terminal:
            result = api.focus_session(12345, project_name='proj', session_title='Chat', origin='wsl:Ubuntu', entrypoint='claude-desktop')

        self.assertTrue(result)
        focus_entrypoint.assert_called_once_with('claude-desktop', 'proj')
        focus_window.assert_not_called()
        focus_terminal.assert_not_called()

    def test_wsl_terminal_session_keeps_the_title_route(self) -> None:
        api = _MonitorApi()
        with mock.patch.object(app, 'focus_session_window') as focus_window, \
             mock.patch.object(window_focus, 'enum_windows', return_value=[]) as enum, \
             mock.patch.object(app, 'focus_terminal_window', return_value=True) as focus_terminal:
            result = api.focus_session(12345, session_title='My Session', origin='wsl:Ubuntu', entrypoint='cli')

        self.assertTrue(result)
        enum.assert_not_called()
        focus_window.assert_not_called()
        focus_terminal.assert_called_once_with('My Session')

    def test_a_non_string_entrypoint_is_ignored(self) -> None:
        api = _MonitorApi()
        with mock.patch.object(app, 'focus_entrypoint_window', return_value=False) as focus_entrypoint, \
             mock.patch.object(app, 'focus_terminal_window', return_value=False):
            api.focus_session(1, session_title='t', origin='wsl:Ubuntu', entrypoint=['claude-desktop'])

        focus_entrypoint.assert_called_once_with('', '')

    def test_local_session_ignores_the_entrypoint(self) -> None:
        api = _MonitorApi()
        with mock.patch.object(app, 'focus_session_window', return_value=True) as focus_window, \
             mock.patch.object(app, 'focus_entrypoint_window') as focus_entrypoint:
            result = api.focus_session(4242, project_name='proj', session_title='title', entrypoint='claude-desktop')

        self.assertTrue(result)
        focus_window.assert_called_once_with(4242, 'proj', 'title')
        focus_entrypoint.assert_not_called()


class DeleteSessionOriginTest(unittest.TestCase):
    def test_passes_origin_through(self) -> None:
        api = _MonitorApi()
        with mock.patch.object(app, '_delete_session', return_value=True) as delete_mock:
            result = api.delete_session('6e22e66f-6298-442a-9762-2a5b65052389', r'D:\proj', 'wsl:U')

        self.assertTrue(result)
        delete_mock.assert_called_once_with('6e22e66f-6298-442a-9762-2a5b65052389', r'D:\proj', 'wsl:U')

    def test_default_origin_is_windows(self) -> None:
        api = _MonitorApi()
        with mock.patch.object(app, '_delete_session', return_value=True) as delete_mock:
            api.delete_session('6e22e66f-6298-442a-9762-2a5b65052389', r'D:\proj')

        delete_mock.assert_called_once_with('6e22e66f-6298-442a-9762-2a5b65052389', r'D:\proj', 'local')

    def test_non_str_origin_is_refused_without_calling_delete(self) -> None:
        api = _MonitorApi()
        with mock.patch.object(app, '_delete_session') as delete_mock:
            result = api.delete_session('6e22e66f-6298-442a-9762-2a5b65052389', r'D:\proj', origin=123)

        self.assertFalse(result)
        delete_mock.assert_not_called()


class GetHistoryWindowTest(unittest.TestCase):
    """The history window crosses the bridge as a number and is coerced there.

    Anything unusable has to widen the listing rather than empty it: the
    failure mode of the opposite choice is a history that silently shows
    nothing.
    """

    def test_positive_window_is_passed_through(self) -> None:
        api = _MonitorApi()
        with mock.patch.object(app, 'list_history', return_value=[]) as history_mock:
            api.get_history(86400)

        history_mock.assert_called_once_with(86400.0)

    def test_missing_window_lists_everything(self) -> None:
        api = _MonitorApi()
        with mock.patch.object(app, 'list_history', return_value=[]) as history_mock:
            api.get_history()

        history_mock.assert_called_once_with(None)

    def test_unusable_window_lists_everything(self) -> None:
        api = _MonitorApi()
        for value in ('86400', -1, 0, True, [], None):
            with self.subTest(value=value):
                with mock.patch.object(app, 'list_history', return_value=[]) as history_mock:
                    api.get_history(value)

                history_mock.assert_called_once_with(None)


class UnknownOriginRefusalTest(unittest.TestCase):
    """An origin naming no currently available root is a refusal, matching each method's own empty shape."""

    _SESSION = '6e22e66f-6298-442a-9762-2a5b65052389'
    _CWD = r'D:\proj'

    def test_get_tasks_refuses(self) -> None:
        api = _MonitorApi()
        with mock.patch.object(app, 'root_for_origin', return_value=None), mock.patch.object(app, 'list_tasks') as list_tasks_mock:
            result = api.get_tasks(self._SESSION, self._CWD, origin='gone:X')

        self.assertEqual(result, {'tasks': [], 'total': 0})
        list_tasks_mock.assert_not_called()

    def test_read_task_output_refuses(self) -> None:
        api = _MonitorApi()
        with mock.patch.object(app, 'root_for_origin', return_value=None), mock.patch.object(app, '_read_task_output') as read_mock:
            result = api.read_task_output(self._SESSION, self._CWD, 'task1', origin='gone:X')

        self.assertIsNone(result)
        read_mock.assert_not_called()

    def test_get_process_stats_refuses(self) -> None:
        api = _MonitorApi()
        with mock.patch.object(app, 'root_for_origin', return_value=None), mock.patch.object(app, 'process_stats') as stats_mock:
            result = api.get_process_stats(4242, origin='gone:X')

        self.assertEqual(result, [])
        stats_mock.assert_not_called()

    def test_scratchpad_path_refuses(self) -> None:
        api = _MonitorApi()
        with mock.patch.object(app, 'root_for_origin', return_value=None):
            result = api.scratchpad_path(self._SESSION, self._CWD, origin='gone:X')

        self.assertEqual(result, '')

    def test_non_str_origin_refuses_the_same_way(self) -> None:
        api = _MonitorApi()
        self.assertEqual(api.get_tasks(self._SESSION, self._CWD, origin=123), {'tasks': [], 'total': 0})
        self.assertIsNone(api.read_task_output(self._SESSION, self._CWD, 'task1', origin=123))
        self.assertEqual(api.get_process_stats(4242, origin=123), [])
        self.assertEqual(api.scratchpad_path(self._SESSION, self._CWD, origin=123), '')


class ProcessDetailsBridgeTest(unittest.TestCase):
    """A process's command line is read only for a process listed below a session the registry names."""

    def setUp(self) -> None:
        # The installed plugins of this machine are not the test's business.
        patcher = mock.patch.object(app, 'server_commands', return_value=frozenset())
        patcher.start()
        self.addCleanup(patcher.stop)

    def _windows_root(self) -> SessionRoot:
        return SessionRoot(origin='local', label=None, config_dir=Path('cfg'), proc_dir=None, claude_temp_dir=Path('tmp'))

    def test_a_listed_process_is_described(self) -> None:
        api = _MonitorApi()
        details = ProcessDetails(pid=99, command_line=('node', 'build.js'), executable='C:\\node.exe', cwd='C:\\proj', started_at=1.5, threads=4)
        with mock.patch.object(app, 'root_for_origin', return_value=self._windows_root()), \
             mock.patch.object(app, 'list_sessions', return_value=[{'pid': 4242, 'proc_start_ticks': 999}]), \
             mock.patch.object(app, 'process_details', return_value=details) as details_mock:
            result = api.get_process_details(4242, 99)

        self.assertEqual(result, {
            'pid': 99, 'command_line': ['node', 'build.js'], 'command_line_clipped': False, 'executable': 'C:\\node.exe',
            'cwd': 'C:\\proj', 'started_at': 1.5, 'threads': 4,
        })
        details_mock.assert_called_once_with(4242, 999, 99, frozenset())

    def test_a_pid_the_registry_does_not_name_is_never_probed(self) -> None:
        api = _MonitorApi()
        with mock.patch.object(app, 'root_for_origin', return_value=self._windows_root()), \
             mock.patch.object(app, 'list_sessions', return_value=[{'pid': 1, 'proc_start_ticks': 999}]), \
             mock.patch.object(app, 'process_details') as details_mock:
            self.assertIsNone(api.get_process_details(4242, 99))

        details_mock.assert_not_called()

    def test_malformed_arguments_are_refused(self) -> None:
        api = _MonitorApi()
        with mock.patch.object(app, 'process_details') as details_mock:
            self.assertIsNone(api.get_process_details(True, 99))
            self.assertIsNone(api.get_process_details(4242, 'x'))
            self.assertIsNone(api.get_process_details(4242, 0))
            self.assertIsNone(api.get_process_details(4242, 99, origin=123))

        details_mock.assert_not_called()

    def test_a_wsl_origin_reads_the_distro(self) -> None:
        api = _MonitorApi()
        wsl_root = SessionRoot(origin='wsl:U', label='U', config_dir=Path('cfg'), proc_dir=Path('proc'), claude_temp_dir=Path('tmp'))
        with mock.patch.object(app, 'root_for_origin', return_value=wsl_root), \
             mock.patch.object(app, 'list_sessions', return_value=[{'pid': 4242, 'proc_start_ticks': 5000}]), \
             mock.patch.object(app, 'wsl_process_details', return_value=None) as wsl_mock:
            self.assertIsNone(api.get_process_details(4242, 99, origin='wsl:U'))

        wsl_mock.assert_called_once_with(wsl_root, 4242, 5000, 99, frozenset())


class GitOverviewBridgeTest(unittest.TestCase):
    """Each ref is answered in its place; a ref that is not a session's is refused without reaching git."""

    _SESSION = '6e22e66f-6298-442a-9762-2a5b65052389'

    def test_valid_refs_reach_the_overview_and_refused_ones_read_none(self) -> None:
        api = _MonitorApi()
        root = SessionRoot(origin='local', label=None, config_dir=Path('cfg'), proc_dir=None, claude_temp_dir=Path('tmp'))
        refs = [
            {'session_id': self._SESSION, 'cwd': 'D:\\proj', 'worktree_cwd': 'D:\\proj\\wt', 'origin': 'local'},
            {'session_id': 'not-a-uuid', 'cwd': 'D:\\proj', 'origin': 'local'},
            'garbage',
            {'session_id': self._SESSION, 'cwd': 'D:\\other', 'origin': 'local'},
        ]
        with mock.patch.object(app, 'root_for_origin', return_value=root), \
             mock.patch.object(app, 'git_overview', return_value=[{'branch': 'wt'}, 'pending']) as overview_mock:
            result = api.get_git_overview(refs)

        self.assertEqual(result, [{'branch': 'wt'}, None, None, 'pending'])
        overview_mock.assert_called_once_with(['D:\\proj\\wt', 'D:\\other'])

    def test_an_unknown_origin_or_a_non_list_is_refused(self) -> None:
        api = _MonitorApi()
        with mock.patch.object(app, 'root_for_origin', return_value=None), \
             mock.patch.object(app, 'git_overview', return_value=[]) as overview_mock:
            self.assertEqual(api.get_git_overview([{'session_id': self._SESSION, 'cwd': 'D:\\proj', 'origin': 'gone:X'}]), [None])
            self.assertEqual(api.get_git_overview('nope'), [])

        overview_mock.assert_called_once_with([])


class DesktopGroupsBridgeTest(unittest.TestCase):
    def test_returns_the_reader_result(self) -> None:
        expected = {'groups': [], 'members': {}, 'archived': []}
        with mock.patch.object(app, 'desktop_groups', return_value=expected):
            result = _MonitorApi().get_desktop_groups()

        self.assertEqual(result, expected)


class SnapshotBridgeKeepTest(unittest.TestCase):
    def test_get_snapshot_passes_keep(self) -> None:
        with mock.patch.object(app, 'build_snapshot', return_value={'sessions': []}) as build:
            _MonitorApi().get_snapshot(True, ['a'])

        build.assert_called_once_with(True, ['a'])

    def test_get_fingerprint_passes_keep(self) -> None:
        with mock.patch.object(app, 'registry_fingerprint', return_value='f') as fingerprint:
            _MonitorApi().get_fingerprint(['a'])

        fingerprint.assert_called_once_with(['a'])


class PrioritizeSessionTest(unittest.TestCase):
    """Selecting a session whose figures are still being read moves its scans to the front - nothing else."""

    _SESSION = '6e22e66f-6298-442a-9762-2a5b65052389'
    _CWD = r'D:\proj'

    def test_a_valid_session_reaches_the_queue(self) -> None:
        api = _MonitorApi()
        with mock.patch.object(app, '_prioritize_session', return_value=2) as prioritize:
            self.assertTrue(api.prioritize_session(self._SESSION, self._CWD, 'local'))
        prioritize.assert_called_once_with(local_root(), self._SESSION, self._CWD)

    def test_nothing_queued_reports_false(self) -> None:
        with mock.patch.object(app, '_prioritize_session', return_value=0):
            self.assertFalse(_MonitorApi().prioritize_session(self._SESSION, self._CWD, 'local'))

    def test_a_malformed_request_is_refused(self) -> None:
        api = _MonitorApi()
        with mock.patch.object(app, '_prioritize_session') as prioritize, mock.patch.object(app, 'root_for_origin', return_value=None):
            for arguments in (('not-a-uuid', self._CWD, 'local'), (self._SESSION, '', 'local'), (self._SESSION, self._CWD, 7),
                              (self._SESSION, self._CWD, 'gone:X')):
                with self.subTest(arguments=arguments):
                    self.assertFalse(api.prioritize_session(*arguments))
        prioritize.assert_not_called()


class WslOriginTasksTest(unittest.TestCase):
    """As of Task 14, a WSL origin's task queries route through to ``tasks`` with the resolved root.

    ``tasks.py`` is now per-root, so a WSL origin's background tasks are read from that root's own
    UNC tree exactly like a Windows session's - see ``tests/test_tasks.py`` for the root-aware
    confinement coverage. This mirrors WslOriginProcessStatsTest below, which made the same change
    for process stats back in Task 13.
    """

    _SESSION = '6e22e66f-6298-442a-9762-2a5b65052389'
    _CWD = '/home/dev/proj'

    def _wsl_root(self) -> SessionRoot:
        return SessionRoot(origin='wsl:U', label='U', config_dir=Path('cfg'), proc_dir=Path('proc'), claude_temp_dir=Path('tmp'))

    def test_get_tasks_calls_list_tasks_with_the_resolved_root(self) -> None:
        api = _MonitorApi()
        wsl_root = self._wsl_root()
        info = TaskInfo(task_id='t1', size_bytes=10, age_seconds=1.5, label='build')
        with mock.patch.object(app, 'root_for_origin', return_value=wsl_root), \
             mock.patch.object(app, 'list_tasks', return_value=([info], 1)) as list_tasks_mock:
            result = api.get_tasks(self._SESSION, self._CWD, origin='wsl:U')

        self.assertEqual(result, {'tasks': [{'id': 't1', 'size': 10, 'age': 1.5, 'label': 'build', 'tests': None}], 'total': 1})
        list_tasks_mock.assert_called_once_with(wsl_root, self._SESSION, self._CWD, recent_seconds=None)

    def test_read_task_output_calls_read_task_output_with_the_resolved_root(self) -> None:
        api = _MonitorApi()
        wsl_root = self._wsl_root()
        with mock.patch.object(app, 'root_for_origin', return_value=wsl_root), \
             mock.patch.object(app, '_read_task_output', return_value='hello') as read_mock:
            result = api.read_task_output(self._SESSION, self._CWD, 'task1', origin='wsl:U')

        self.assertEqual(result, 'hello')
        read_mock.assert_called_once_with(wsl_root, self._SESSION, self._CWD, 'task1')


class WslOriginProcessStatsTest(unittest.TestCase):
    """As of Task 13, a WSL origin's get_process_stats routes to wsl_process_stats instead of degrading."""

    def setUp(self) -> None:
        # The installed plugins of this machine are not the test's business.
        patcher = mock.patch.object(app, 'server_commands', return_value=frozenset())
        patcher.start()
        self.addCleanup(patcher.stop)

    def _wsl_root(self) -> SessionRoot:
        return SessionRoot(origin='wsl:U', label='U', config_dir=Path('cfg'), proc_dir=Path('proc'), claude_temp_dir=Path('tmp'))

    def test_get_process_stats_calls_wsl_process_stats_with_registry_ticks(self) -> None:
        api = _MonitorApi()
        wsl_root = self._wsl_root()
        stat = ChildProcessStat(pid=99, name='node', cpu_percent=1.0, rss_bytes=2048, uptime_seconds=5.0)
        with mock.patch.object(app, 'root_for_origin', return_value=wsl_root), \
             mock.patch.object(app, 'list_sessions', return_value=[{'pid': 4242, 'proc_start_ticks': 5000}]) as list_sessions_mock, \
             mock.patch.object(app, 'wsl_process_stats', return_value=[stat]) as wsl_stats_mock:
            result = api.get_process_stats(4242, origin='wsl:U')

        self.assertEqual(result, [{'pid': 99, 'name': 'node', 'cpu': 1.0, 'rss': 2048, 'uptime': 5.0, 'kind': 'process', 'gpu': None, 'io': None}])
        list_sessions_mock.assert_called_once_with(wsl_root)
        wsl_stats_mock.assert_called_once_with(wsl_root, 4242, 5000, frozenset())

    def test_get_process_stats_ignores_a_registry_record_for_a_different_pid(self) -> None:
        api = _MonitorApi()
        wsl_root = self._wsl_root()
        with mock.patch.object(app, 'root_for_origin', return_value=wsl_root), \
             mock.patch.object(app, 'list_sessions', return_value=[{'pid': 1, 'proc_start_ticks': 999}]), \
             mock.patch.object(app, 'wsl_process_stats', return_value=[]) as wsl_stats_mock:
            api.get_process_stats(4242, origin='wsl:U')

        wsl_stats_mock.assert_called_once_with(wsl_root, 4242, None, frozenset())


class WindowsOriginPassthroughTest(unittest.TestCase):
    """The default 'local' origin must still resolve and call through, exactly as before Task 10."""

    def setUp(self) -> None:
        # The installed plugins of this machine are not the test's business.
        patcher = mock.patch.object(app, 'server_commands', return_value=frozenset())
        patcher.start()
        self.addCleanup(patcher.stop)

    _SESSION = '6e22e66f-6298-442a-9762-2a5b65052389'
    _CWD = r'D:\proj'

    def _windows_root(self) -> SessionRoot:
        return SessionRoot(origin='local', label=None, config_dir=Path('cfg'), proc_dir=None, claude_temp_dir=Path('tmp'))

    def test_get_tasks_calls_list_tasks(self) -> None:
        api = _MonitorApi()
        windows_root_value = self._windows_root()
        info = TaskInfo(task_id='t1', size_bytes=10, age_seconds=1.5, label='build')
        with mock.patch.object(app, 'root_for_origin', return_value=windows_root_value), \
             mock.patch.object(app, 'list_tasks', return_value=([info], 1)) as list_tasks_mock:
            result = api.get_tasks(self._SESSION, self._CWD)

        self.assertEqual(result, {'tasks': [{'id': 't1', 'size': 10, 'age': 1.5, 'label': 'build', 'tests': None}], 'total': 1})
        list_tasks_mock.assert_called_once_with(windows_root_value, self._SESSION, self._CWD, recent_seconds=None)

    def test_read_task_output_calls_read_task_output(self) -> None:
        api = _MonitorApi()
        windows_root_value = self._windows_root()
        with mock.patch.object(app, 'root_for_origin', return_value=windows_root_value), \
             mock.patch.object(app, '_read_task_output', return_value='hello') as read_mock:
            result = api.read_task_output(self._SESSION, self._CWD, 'task1')

        self.assertEqual(result, 'hello')
        read_mock.assert_called_once_with(windows_root_value, self._SESSION, self._CWD, 'task1')

    def test_get_process_stats_uses_windows_root_for_the_registry_lookup(self) -> None:
        api = _MonitorApi()
        stat = ChildProcessStat(pid=99, name='node.exe', cpu_percent=1.0, rss_bytes=2048, uptime_seconds=5.0)
        with mock.patch.object(app, 'root_for_origin', return_value=self._windows_root()), \
             mock.patch.object(app, 'list_sessions', return_value=[{'pid': 4242, 'proc_start_ticks': 999}]) as list_sessions_mock, \
             mock.patch.object(app, 'process_stats', return_value=[stat]) as process_stats_mock:
            result = api.get_process_stats(4242)

        self.assertEqual(result, [{'pid': 99, 'name': 'node.exe', 'cpu': 1.0, 'rss': 2048, 'uptime': 5.0, 'kind': 'process', 'gpu': None, 'io': None}])
        # The registry lookup always uses the standalone local_root(), independent of the
        # resolved origin root object - its .origin must be the real 'local' constant.
        self.assertEqual(list_sessions_mock.call_args[0][0].origin, 'local')
        process_stats_mock.assert_called_once_with(4242, 999, frozenset())


class ResourceUsageBridgeTest(unittest.TestCase):
    """get_resource_usage reads through the bridge's meter, and the process panel takes its GPU and I/O figures."""

    def test_the_report_comes_from_the_meter(self) -> None:
        api = _MonitorApi()
        with mock.patch.object(api._usage, 'sample', return_value={'cores': 8}) as sample:
            self.assertEqual(api.get_resource_usage(), {'cores': 8})
        sample.assert_called_once_with()

    def test_a_process_row_takes_the_latest_reading_of_its_origin(self) -> None:
        api = _MonitorApi()
        stat = ChildProcessStat(pid=99, name='node.exe', cpu_percent=1.0, rss_bytes=2048, uptime_seconds=5.0)
        rates = {('local', 99): {'cpu': 50.0, 'gpu': 12.5, 'io': 4096.0}}
        with mock.patch.object(app, 'root_for_origin', return_value=local_root()), \
             mock.patch.object(app, 'list_sessions', return_value=[{'pid': 4242, 'proc_start_ticks': 999}]), \
             mock.patch.object(app, 'process_stats', return_value=[stat]), \
             mock.patch.object(api._usage, 'process_rates', side_effect=lambda origin, pid: rates.get((origin, pid), {})) as process_rates:
            result = api.get_process_stats(4242)

        self.assertEqual((result[0]['gpu'], result[0]['io'], result[0]['cpu']), (12.5, 4096.0, 1.0))
        process_rates.assert_called_once_with('local', 99)


class StartSearchSeqTest(unittest.TestCase):
    """The active search seq must not regress, and must reset on a fresh page."""

    def _api(self) -> _MonitorApi:
        api = _MonitorApi()
        api._run_search = lambda *a, **k: None  # type: ignore[method-assign]  # keep the worker a no-op
        return api

    def test_reordered_start_does_not_regress_the_active_seq(self) -> None:
        # pywebview may deliver a later start_search on an earlier worker thread,
        # so a stale, lower seq must not overwrite the active, higher one - else
        # the newer search is aborted and its pushes dropped, stranding the UI.
        api = self._api()
        api.start_search('q', [], {}, 8)
        api.start_search('q', [], {}, 7)
        self.assertEqual(api._search_seq, 8)

    def test_a_reloaded_page_counts_on_above_every_earlier_search(self) -> None:
        # The reloaded page must not be stranded by the monotonic guard - and a
        # scan from before the reload, still waiting on a slow read, must not
        # come back to life when the new page's counter reaches its id again.
        api = self._api()
        api.start_search('q', [], {}, 42)

        base = api.get_bootstrap()['search_seq_base']
        self.assertGreaterEqual(base, 42)
        self.assertNotEqual(api._search_seq, 42)

        for offset in range(1, 50):
            api.start_search('q', [], {}, base + offset)
            self.assertEqual(api._search_seq, base + offset)
            self.assertNotEqual(api._search_seq, 42)


class HttpPortTest(unittest.TestCase):
    """The asset server's port decides the origin the UI preferences live in."""

    _SYSTEM_PORT = 51234  # what the system hands out for a bind on port 0

    def setUp(self) -> None:
        patcher = mock.patch.object(app.sys, 'stderr', io.StringIO())
        patcher.start()
        self.addCleanup(patcher.stop)

    def _probe(self, *reserved: int) -> Callable[[int], int | None]:
        """Stand in for the real bind probe: everything binds but the reserved ports."""
        def probe(port: int) -> int | None:
            if port in reserved:
                return None

            return port or self._SYSTEM_PORT

        return probe

    def test_the_first_candidate_is_preferred(self) -> None:
        # It is pywebview's own default, so the usual machine keeps the origin
        # it would have had without any of this.
        with mock.patch.object(app, '_bindable_port', side_effect=self._probe()):
            self.assertEqual(app._http_port(), app._HTTP_PORT_CANDIDATES[0])

    def test_a_reserved_port_falls_through_to_the_next_candidate(self) -> None:
        with mock.patch.object(app, '_bindable_port', side_effect=self._probe(app._HTTP_PORT_CANDIDATES[0])):
            self.assertEqual(app._http_port(), app._HTTP_PORT_CANDIDATES[1])

    def test_every_candidate_reserved_falls_back_to_a_system_chosen_port(self) -> None:
        # Returning None here would hand the choice back to pywebview, which with
        # private_mode=False substitutes its own default - the first candidate,
        # i.e. the very port that just failed.
        with mock.patch.object(app, '_bindable_port', side_effect=self._probe(*app._HTTP_PORT_CANDIDATES)):
            port = app._http_port()

        self.assertEqual(port, self._SYSTEM_PORT)
        self.assertNotIn(port, app._HTTP_PORT_CANDIDATES)

    def test_no_bindable_port_at_all_reports_none(self) -> None:
        with mock.patch.object(app, '_bindable_port', return_value=None):
            self.assertIsNone(app._http_port())


class BindablePortTest(unittest.TestCase):
    def test_zero_asks_the_system_for_a_free_port(self) -> None:
        port = app._bindable_port(0)
        self.assertIsInstance(port, int)
        self.assertGreater(port, 0)

    def test_a_port_another_server_listens_on_is_not_free(self) -> None:
        # The asset server of another pywebview app binds the same default port
        # with SO_REUSEADDR, which on Windows lets a second SO_REUSEADDR bind
        # succeed - and two listeners on one port answer at random.
        import socket

        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server:
            server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            server.bind(('127.0.0.1', 0))
            server.listen()
            self.assertIsNone(app._bindable_port(server.getsockname()[1]))

    def test_a_free_port_reports_itself_and_is_released_again(self) -> None:
        free = app._bindable_port(0)
        self.assertIsNotNone(free)
        self.assertEqual(app._bindable_port(free), free)

    def test_a_refused_bind_reports_none_instead_of_raising(self) -> None:
        # A port inside a Windows reservation fails with WSAEACCES; startup must
        # read that as "try the next one", not crash.
        sock = mock.MagicMock()
        sock.__enter__.return_value.bind.side_effect = OSError(13, 'access denied')
        with mock.patch.object(app.socket, 'socket', return_value=sock):
            self.assertIsNone(app._bindable_port(app._HTTP_PORT_CANDIDATES[0]))


class SettingsBridgeTest(unittest.TestCase):
    def test_get_settings_adds_the_languages_and_the_window_size(self) -> None:
        api = _MonitorApi()
        api.attach_window(mock.Mock(width=1000.4, height=700))

        description = api.get_settings()

        self.assertIn('en', {language['code'] for language in description['languages']})
        self.assertEqual(description['window_size'], [1000, 700])
        json.dumps(description)

    def test_the_size_to_start_with_is_the_one_from_before_the_compact_view(self) -> None:
        api = _MonitorApi()
        api.attach_window(mock.Mock(width=380, height=700))
        api._compact = True
        api._normal_size = (1200, 800)

        self.assertEqual(api.get_settings()['window_size'], [1200, 800])

    def test_no_window_means_no_size(self) -> None:
        self.assertIsNone(_MonitorApi().get_settings()['window_size'])

    def test_a_new_language_reloads_the_translations(self) -> None:
        result = {'ok': True, 'reload': True}
        with mock.patch.object(app, '_save_settings', return_value=result) as save, \
             mock.patch.object(app, 'reload_translations') as reload:
            self.assertEqual(_MonitorApi().save_settings({'language': 'de'}), result)

        reload.assert_called_once()
        self.assertIn('de', save.call_args[0][1])

    def test_a_save_without_a_new_language_or_a_refused_one_keeps_them(self) -> None:
        for result in ({'ok': True, 'reload': False}, {'ok': False, 'errors': []}):
            with self.subTest(result=result), \
                 mock.patch.object(app, '_save_settings', return_value=result), \
                 mock.patch.object(app, 'reload_translations') as reload:
                _MonitorApi().save_settings({})
                reload.assert_not_called()

    def test_reveal_settings_file_shows_the_file_once_written(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'agent-monitor-settings.json'
            path.write_text('{}', encoding='utf-8')
            with mock.patch.object(app, 'settings_path', return_value=path), \
                 mock.patch.object(app, 'reveal_in_file_manager', return_value=True) as reveal, \
                 mock.patch.object(app, 'open_directory') as folder:
                self.assertTrue(_MonitorApi().reveal_settings_file())

        reveal.assert_called_once_with(str(path))
        folder.assert_not_called()

    def test_reveal_settings_file_opens_the_folder_before_the_first_save(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'agent-monitor-settings.json'
            with mock.patch.object(app, 'settings_path', return_value=path), \
                 mock.patch.object(app, 'reveal_in_file_manager') as reveal, \
                 mock.patch.object(app, 'open_directory', return_value=True) as folder:
                _MonitorApi().reveal_settings_file()

        reveal.assert_not_called()
        folder.assert_called_once_with(str(path.parent))

    def test_reveal_settings_file_takes_no_path_from_the_page(self) -> None:
        with self.assertRaises(TypeError):
            _MonitorApi().reveal_settings_file('C:/Windows/System32')  # type: ignore[call-arg]  # the refusal is the point


if __name__ == '__main__':
    unittest.main()
