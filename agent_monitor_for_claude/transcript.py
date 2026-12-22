"""
Transcript Metadata
===================

Reads a session transcript and extracts, for the per-poll snapshot, mostly
control-flow metadata: entry type, the last assistant turn's ``stop_reason``, tool-request/result
IDs (to detect an unanswered request), the last tool's name, whether the newest
user turn is Claude Code's interrupt marker, whether a trailing turn is an API
error (and whether that error is a usage/session limit), timestamps, the model
name, the Claude Code version that wrote each turn, aggregated token-usage
numbers, the session title (the ``aiTitle`` Claude Code generates for its own
session list, or the ``customTitle`` the user set by renaming the session -
display metadata, not conversation content), the worktree the session
switched into (directory paths and a branch name from Claude Code's own
``worktree-state`` entry), and the control values that refine a status label:
a usage limit's type and reset time, a retried request's attempt counters, a
``/loop`` wakeup's delay, the two flags of Claude Desktop's turn-ending call,
and the one-word label of what opened a turn.  Beside the status it reads the
session details the row shows: the git branch, a reply's effort level and
speed and the size of its context, a dollar budget, queue operations, the
step statuses of Claude Desktop's plan, failing hooks' names and exit codes,
the artifact count, linked pull requests, and how often the context was
compacted.  For the cost tooltip it reads the name of the skill a turn ran
under (``attributionSkill``) and a web search's count of searches made
(``toolUseResult.searchCount``); the same usage scan also sums the transcripts
of a session's subagents (:func:`usage_scan`).

This module is the privacy boundary of the application.  The snapshot path
(:func:`state_for`, :func:`history_state_for` and the full scan behind them)
carries no conversation content beyond named, length-capped display fields:
the title, the call a session runs or waits on (``current_tool``), the newest
reply's text (``last_reply``), the plan's steps, the description of a command
left running in the background, a failing hook's first error line, the peers of
a message, and the first line of the CLI's own wording of an API error, a retry
or a refusal.  Of the sessions a reply links to, only the ids are taken.  A
file-writing call's path is only counted.  The on-request reads for the one session or agent the details show -
:func:`full_texts`, :func:`agent_steps`, :func:`session_steps`,
:func:`final_reply`, :func:`hook_failures`, :func:`media_index` and
:func:`media_image` - deliberately return tool inputs, results, reply text, a
hook's command and output, and images, and never run on the poll.  Thinking
blocks stay unread throughout.  ``tests/test_transcript_privacy.py`` guards the
snapshot against accidental broad reads, with those display fields exempted by
name.
"""
from __future__ import annotations

import itertools
import json
import os
import re
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from typing import Any, BinaryIO

import msgspec

from .background_scans import drop_pending, prioritize, queue_scan, wait_for_readers
from .paths import SessionRoot, transcript_path
from .usage_parts import UsageScan

__all__ = [
    'AgentLaunch', 'ApiRetry', 'Artifact', 'HookError', 'MessageEvent', 'PlanItem', 'PullRequest', 'Question', 'ToolCall', 'TranscriptState',
    'HistoryState', 'WorktreeState', 'agent_steps', 'final_reply', 'full_texts', 'head_cwd', 'result_from_steps', 'session_steps', 'state_for', 'history_state_for',
    'worktree_for',
    'edited_files', 'hook_failures', 'media_image', 'media_index', 'prioritize_session', 'prune_scan_cache', 'usage_scan', 'usage_scan_once',
]

# Bytes read from the end of the transcript.  Large enough to contain the last
# several turns without loading a multi-megabyte file on every poll.  When a
# single huge entry (e.g. a giant tool result) fills the window and nothing
# parses, the window escalates so the state never goes blind.
_TAIL_BYTES = 262144
_TAIL_ESCALATION = (_TAIL_BYTES, _TAIL_BYTES * 8, _TAIL_BYTES * 64)

# A transcript's first full scan reads the whole file, at roughly 400 MB/s, and
# a start-up finds dozens of them - a session and each of its subagents.  Only a
# file this small is scanned on the request that needs it; everything larger is
# handed to the background thread (see _scan_or_defer), so the first snapshot
# shows every session at once and their figures fill in as the scans finish.
_SYNC_SCAN_BYTES = 256 * 1024
# Read size of a full scan, which bounds its memory to a chunk plus the longest
# line instead of the whole file, and how far a background scan runs before it
# checks whether to give way (a few milliseconds of work).
_SCAN_CHUNK_BYTES = 1024 * 1024
# How far back from the end the stand-in for a running background scan looks
# for the title and permission mode (see _recent_title_and_mode), and in what
# steps.  Claude Code rewrites the title every few turns; the mode can sit a few
# megabytes back, behind a long run of tool results.
_PENDING_LOOKBACK_BYTES = 16 * 1024 * 1024
_LOOKBACK_CHUNK_BYTES = 1024 * 1024

_USAGE_KEYS = ('input_tokens', 'output_tokens', 'cache_read_input_tokens', 'cache_creation_input_tokens')

# Cache-creation tokens split by TTL, nested under ``usage['cache_creation']``.
# The 5m and 1h writes are priced differently, so they are tracked separately
# in addition to the combined ``cache_creation_input_tokens`` total above.
_CACHE_TTL_KEYS = {
    'ephemeral_5m_input_tokens': 'cache_creation_5m_input_tokens',
    'ephemeral_1h_input_tokens': 'cache_creation_1h_input_tokens',
}
_USAGE_TOTAL_KEYS = _USAGE_KEYS + tuple(_CACHE_TTL_KEYS.values())

# Claude Code writes locally-generated assistant turns (interrupts, injected
# notices, etc.) with this sentinel as the model name and zero usage.  It is not
# a real model, so it must not appear in the per-model split or the model-switch
# history.
_SYNTHETIC_MODEL = '<synthetic>'

# The two switch logs the scan keeps, named by the fields each entry reports its
# values under.  All three names are wire format - the UI reads `entry.model`,
# `entry.version` and `entry.entrypoint` off the snapshot - and each log's key
# tuple doubles as the timeline cache's key.
#
# The model log answers "which model was answering, when": a model used, left,
# and returned to appears once per run, so the last entry is the current model
# with the time it was switched back to.  The version log answers the same for
# the Claude Code build that wrote each turn - a long session resumed after an
# upgrade spans several, which dates a mid-session change in behaviour.  Nothing
# assumes a version only moves forward; runs are reported as the timestamps order
# them.  The version log carries a second value, the entrypoint the writing
# process stamped on the entry (``cli``, ``claude-vscode``), and a run is a
# stretch where *both* stay the same: two Claude Code processes can hold one
# session at once - a VS Code window and a terminal that resumed it, observed on
# different versions - and their interleaved turns read as the version flipping
# back and forth every few seconds, which only the writer beside each run
# explains.  An entry without an entrypoint stores '' and reports none.
_MODEL_KEY = 'model'
_CLI_VERSION_KEY = 'version'
_CLI_ENTRYPOINT_KEY = 'entrypoint'
_MODEL_KEYS = (_MODEL_KEY,)
_CLI_KEYS = (_CLI_VERSION_KEY, _CLI_ENTRYPOINT_KEY)

# Fixed marker Claude Code writes as a user turn when the user interrupts a
# running turn.  On disk it is indistinguishable from a fresh prompt, yet it
# means the opposite - the model has stopped and owes nothing - so the tail
# parser flags it as its own entry kind.  Matched only to that boolean kind; the
# text is never returned or stored.  The prefix also covers the trailing
# "... for tool use" variant.
_INTERRUPT_MARKER = '[Request interrupted by user'

# Wrappers Claude Code puts around the captured output of a local command (a
# slash or ``!`` command).  Only a command that already ran outside the model
# produces them, so such a user entry is that command's execution record, never
# a prompt awaiting an answer - the same meaning as the ``system``/
# ``local_command`` entry below, in the shape newer Claude Code versions write.
# Matched only to that boolean entry kind; the output itself is never read.
_LOCAL_COMMAND_OUTPUT_MARKERS = ('<local-command-stdout>', '<local-command-stderr>')

# The tool a self-paced ``/loop`` schedules its next run with.  Its call carries
# the delay as a number (and ``stop`` to end the loop), which is all that is read:
# a turn that ended after scheduling one is not waiting for you - the session
# wakes itself.  The prompt and reason it carries stay unread.
_WAKEUP_TOOL = 'ScheduleWakeup'

# Claude Desktop's own turn-ending tool.  Its call says whether the agent ends
# the turn with a question for you (``ask``) or cannot continue without your
# decision (``blocked``).  Only those two are read, and only as flags - the
# recap, the question and the suggested actions are text and stay unread.
_WRAP_UP_TOOL = 'mcp__ccd_turn__wrap_up'

# Claude Desktop's progress list for the running turn: a call either sets the
# whole list (``items``), moves on by one step (``advance``), or marks steps done
# and names the one now in progress (``done``/``start``, 1-based).  Only each
# item's status is read, with each step's text clipped for display.
_PLAN_TOOL = 'mcp__ccd_turn__update_plan'
_PLAN_COMPLETED = 'completed'
_PLAN_IN_PROGRESS = 'in_progress'
_PLAN_PENDING = 'pending'

# The tools that write a file, each with the input field naming that file.  The
# path is read to count distinct files only - it is neither kept past the scan
# nor reported - and nothing else of the call (the text written) is touched.
_FILE_EDIT_TOOLS = {'Edit': 'file_path', 'MultiEdit': 'file_path', 'Write': 'file_path', 'NotebookEdit': 'notebook_path'}

# The skill a turn ran under, as Claude Code stamps it on every reply that
# turn produced (``review``, ``next:review-fix``) - a subagent's replies carry
# the skill that started it.  A name of any other shape is not attributed.
_SKILL_NAME_PATTERN = re.compile(r'[A-Za-z0-9][A-Za-z0-9:._-]{0,63}')

# A short lowercase token Claude Code writes as an effort level or a speed
# (``high``, ``xhigh``, ``fast``); anything else is not displayed.
_LABEL_TOKEN_PATTERN = re.compile(r'^[a-z][a-z0-9_-]{0,15}$')

# The app that wrote an entry (``cli``, ``claude-vscode``, ``claude-desktop``):
# a lowercase token, anything else names none.
_ENTRYPOINT_PATTERN = re.compile(r'^[a-z][a-z0-9_-]{0,39}$')

# Caps on what the tail reports for display: the newest pull requests, the most
# frequent failing hooks, and the length of a branch, hook or repository name.
_MAX_PR_LINKS = 5
_MAX_HOOK_ERRORS = 5
_NAME_MAX_CHARS = 120
_PR_URL_MAX_CHARS = 400

# The artifacts a session published, newest last; past this many the oldest
# drop out.  Claude Code writes an artifact's address and title only into the
# first ``frame-link`` entry for it - the later ones carry just the count - so
# they are collected by the full scan.
_MAX_ARTIFACTS = 20

# What a call the session runs or waits on shows: its command, path, question
# or plan, cut to these lengths.  A plan is the longest, since it is read
# before it is approved.
_TOOL_TEXT_MAX_CHARS = 400
_PLAN_TEXT_MAX_CHARS = 4000
_MAX_QUESTIONS = 4
_MAX_OPTIONS = 8
# The newest reply's text, and a failing hook's error line.
_REPLY_MAX_CHARS = 600
_HOOK_MESSAGE_MAX_CHARS = 200
# Claude Code's own wording around a hook's stderr: the prefix is dropped, and
# the placeholder it writes for a hook that printed nothing means no message.
_HOOK_MESSAGE_PREFIX = 'Failed with non-blocking status code:'
_HOOK_NO_OUTPUT = 'No stderr output'
# The plan's step texts.
_PLAN_ITEM_MAX_CHARS = 160

# The tool that sends a message to a peer (another session, or a subagent handing back).
_SEND_MESSAGE_TOOL = 'SendMessage'
# A message that arrives while a turn runs is recorded as this attachment, its
# sender in the attachment's own ``origin`` - not as a prompt entry.
_QUEUED_COMMAND_ATTACHMENT = 'queued_command'
# A background subagent that ends reports back with a task notification, a
# prompt (or a queued attachment) whose ``origin.kind`` says so and whose text
# opens with tags naming the task and how it ended.  Only the part before the
# summary is read, and only these two tags of it: the summary and the result
# that follow are the agent's words.
_TASK_NOTIFICATION_ORIGIN = 'task-notification'
_TASK_NOTIFICATION_END = '<summary>'
_TASK_NOTIFICATION_HEAD_CHARS = 2000
_TASK_AGENT_ID = re.compile(r'<task-id>(a[0-9a-f]{12,24})</task-id>')
_TASK_ID = re.compile(r'<task-id>([A-Za-z0-9_-]{1,64})</task-id>')
_TASK_STATUS = re.compile(r'<status>([a-z_]{1,20})</status>')
_TASK_OUTCOMES = frozenset({'completed', 'stopped', 'killed', 'failed'})
# The tools a subagent ends its work with, handing its result to the session:
# a background agent's report, and a workflow agent's structured answer.
_HANDBACK_TOOL = 'SubagentHandback'
_STRUCTURED_OUTPUT_TOOL = 'StructuredOutput'
# How the session started each subagent: the tool call (``Agent``, or ``Task``
# in older versions) names whether it runs in the background and its effort,
# and the call's result - the only line carrying both - names the agent's id.
# A subagent's own lines carry an ``agentId`` too, and are told apart by being
# sidechain lines.  Launches kept per session, newest last.
_AGENT_TOOLS = frozenset({'Agent', 'Task'})
_MAX_AGENT_LAUNCHES = 200
# A tool's name as the graph shows it: what Claude Code and an MCP server name
# their tools, nothing that could carry text.
_TOOL_NAME_PATTERN = re.compile(r'^[A-Za-z0-9_.:-]{1,128}$')
_MAX_TOOL_NAMES = 200
# A failed tool call: its result carries ``is_error``, and the call's id names
# the tool (the ids of recent calls are kept for that).  Three kinds of call are
# marked the same way without the tool having failed, each told apart by the
# fixed wording Claude Code opens its result with: one you rejected, one a
# permission rule or the classifier denied, and one cut off because the session
# ended first.
_DECLINED_RESULTS = (
    (re.compile(r"^The user doesn't want to proceed with this tool use"), 'rejected'),
    (re.compile(r'^Permission for this \w+ was denied'), 'rejected'),
    (re.compile(r'^\[Tool call interrupted'), 'interrupted'),
)
_MAX_TOOL_IDS = 500
# A command's own exit status, as Claude Code opens a failed command's result.
_EXIT_CODE = re.compile(r'^\s*Exit code (\d{1,4})\b')
_MAX_PENDING_LAUNCHES = 50
# The commands left running in the background.  A shell call can become one
# without asking for it (Claude Code moves a slow command there), so every shell
# call is remembered until its result says whether it names a background task; a
# ``Monitor`` call always starts one, with a lifetime of its own.  A task ends
# with a task notification that carries a status, or with a ``TaskStop`` call.
_SHELL_TOOLS = frozenset({'Bash', 'PowerShell'})
_MONITOR_TOOL = 'Monitor'
_TASK_TOOLS = _SHELL_TOOLS | {_MONITOR_TOOL}
_TASK_STOP_TOOL = 'TaskStop'
_MAX_BACKGROUND_TASKS = 50
# A link to another Claude Desktop session, as a reply writes it:
# ``[title](#local_<uuid>)``.  Only the id is taken.
_SESSION_LINK = re.compile(r'\]\(#(local_[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12})\)')
_MAX_MENTIONS = 5
# How much of a session's own transcript its activity reads: the newest steps
# of a conversation that can run to hundreds of megabytes.
_SESSION_STEPS_TAIL_BYTES = 2 * 1024 * 1024
# The worked intervals and messages kept per session, newest last.
_MAX_INTERVALS = 400
_MAX_MESSAGES = 500

# What opened the newest turn, from the prompt entry's own ``origin.kind`` (or
# the older ``turnOrigin`` spelling): typed by you, a background task that
# finished, or a message from another session.  Mapped through this table so
# an unknown value reads as nothing instead of reaching the UI verbatim.
# The origin labels of the injected (isMeta) prompts that open a turn: a message
# from another session, and a loop's scheduled wakeup.
_INJECTED_TURN_ORIGINS = frozenset({'peer', 'scheduled'})

_TURN_ORIGINS = {
    'human': 'human',
    'task-notification': 'task-notification',
    'task_notification': 'task-notification',
    'peer': 'peer',
}

# Entry types that carry a conversational turn, and therefore the only ones
# whose timestamp counts as session activity - the same types ``_parse`` reads
# ``last_entry_kind`` from, so age and status are driven by the same entries.
# Everything else Claude Code appends (``queue-operation``, ``file-history-*``,
# ``ai-title``, ...) is bookkeeping about the session rather than movement in
# it.  ``system`` is included for the local-command execution record, the one
# subtype that yields a kind; another subtype yields none but is still the
# session doing something, so its timestamp counts too.  Unknown types are
# treated as bookkeeping, the quieter reading: a new conversational type would
# leave the age standing rather than refresh it on something that never
# happened.
_TURN_ENTRY_TYPES = frozenset({'assistant', 'user', 'system'})

# Byte markers of the lines a running first scan's stand-in looks at (see
# _recent_title_and_mode).  The permission mode matches the field name, which
# both of its shapes carry (see _absorb_line); the type name alone would see
# only the dedicated ``permission-mode`` entry.
_AI_TITLE_MARKER = b'ai-title'
_CUSTOM_TITLE_MARKER = b'custom-title'
_PERMISSION_MODE_MARKER = b'permissionMode'
_CWD_MARKER = b'"cwd"'

# How much of a transcript's start head_cwd reads for the session's cwd.
_HEAD_CWD_BYTES = 256 * 1024
_WORKTREE_STATE_MARKER = b'worktree-state'

# Claude Code records a switch into a git worktree (and back out, as a null
# ``worktreeSession``) as an entry of this type.  The session keeps writing its
# transcript under the project it was launched in, while the registry's ``cwd``
# follows it into the worktree - this entry is what ties the two together.
_WORKTREE_STATE_TYPE = 'worktree-state'
# Worktrees remembered per session; a session that hops between more than this
# many finds the agents of the later ones only through the registry's cwd.
_MAX_WORKTREE_PATHS = 20

# A context compaction is recorded as a ``system`` entry of this subtype.
_COMPACT_BOUNDARY_SUBTYPE = 'compact_boundary'

# A tool result, as a byte marker for the activity reader (see _read_steps).
_TOOL_RESULT_MARKER = b'"tool_result"'

# The one denial kind that counts.  Claude Code writes several (`user-rejected`,
# `permission-rule`, `cancelled`, `automode-unavailable`), and only a classifier
# block counts towards the pause: a denial raised when a safety check refuses
# the classifier's own request is documented as not counting, and the others are
# not the classifier's verdict at all.
_AUTO_MODE_DENIAL_KIND = 'automode-blocked'

# Display length cap for the first-prompt fallback title.
_TITLE_MAX_CHARS = 80

# Display length cap for the one line of an API-error turn's own message that
# the status tooltip shows. Wide enough for the longest wording Claude Code
# writes (the 529 overload sentence, about 150 characters); anything longer - a
# raw JSON body from an edge proxy, say - is clipped rather than shown in full.
_ERROR_DETAIL_MAX_CHARS = 160

# A refusal's own explanation (``stop_details.explanation``), shown in the
# details below the error line.  The API's wording runs to about 200 characters;
# anything longer is clipped like the error line.
_REFUSAL_EXPLANATION_MAX_CHARS = 320

# A refusal category is the API's own short name for the policy that refused the
# request (``reasoning_extraction``, ``cyber``); it is shown as written, so it has
# to look like one.
_REFUSAL_CATEGORY_PATTERN = re.compile(r'[a-z][a-z0-9_-]{0,47}')

# The same cap for the error line of a request the CLI is still retrying - its
# own short summary of the failure ("Connection dropped (ECONNRESET)").
_RETRY_DETAIL_MAX_CHARS = _ERROR_DETAIL_MAX_CHARS

# Wrapper blocks Claude Code injects around prompts; stripped before using a
# prompt as the fallback title, mirroring what Claude Code's own UI displays.
_WRAPPER_TAGS = (
    'local-command-caveat', 'local-command-stdout', 'local-command-stderr',
    'system-reminder', 'ide_opened_file', 'ide_selection', 'ide_diagnostics',
    'command-name', 'command-message', 'command-args', 'command-contents',
)
_WRAPPER_PATTERN = re.compile('|'.join(f'<{tag}>.*?</{tag}>' for tag in _WRAPPER_TAGS), re.S)

# A slash command is stored as structured blocks; the name plus its arguments
# ("/work-on-issue #123") is what names the session, so both are read.
_COMMAND_NAME_PATTERN = re.compile(r'<command-name>(.*?)</command-name>', re.S)
_COMMAND_ARGS_PATTERN = re.compile(r'<command-args>(.*?)</command-args>', re.S)

# Housekeeping commands the fallback title looks past: every post-/clear
# session opens with the /clear entry itself, so it can never say what the
# session is about.  A meaningful opening command (/pr-review, a project's own
# slash command) stays the title, exactly like any other first prompt.
_HOUSEKEEPING_TITLE_COMMANDS = frozenset({'/clear'})


class _Node(msgspec.Struct, gc=False):
    """One JSON object of a transcript line, holding only the fields its subclass declares.

    The full scan decodes every line into these (see :func:`_scan_entry`):
    msgspec skips each undeclared field without building it, which is what
    keeps the scan fast on transcripts whose bulk is tool output, and a field
    declared ``Raw`` is skipped the same way until it is read.  The dict-style
    accessors let the scan's helpers take a decoded line and a ``json`` dict
    alike: a field absent from the line, or not declared, reads as missing.
    """

    def get(self, key: str, default: Any = None, _unset: Any = msgspec.UNSET, _raw: type = msgspec.Raw) -> Any:
        # The two constants are bound as defaults: this runs millions of times per scan.
        value = getattr(self, key, _unset)
        if value is _unset:
            return default
        if type(value) is _raw:
            value = _decode_raw(value)
            setattr(self, key, value)

        return value

    def __contains__(self, key: str) -> bool:
        return getattr(self, key, msgspec.UNSET) is not msgspec.UNSET

    def __getitem__(self, key: str) -> Any:
        if key not in self:
            raise KeyError(key)

        return self.get(key)


class _ToolInput(_Node):
    """The control values of a tool call's input; its text (a file's content, a prompt) is never decoded, a command's only when read."""

    file_path: Any = msgspec.UNSET
    notebook_path: Any = msgspec.UNSET
    effort: Any = msgspec.UNSET
    run_in_background: Any = msgspec.UNSET
    to: Any = msgspec.UNSET
    recipient: Any = msgspec.UNSET
    description: msgspec.Raw | msgspec.UnsetType = msgspec.UNSET
    command: msgspec.Raw | msgspec.UnsetType = msgspec.UNSET


class _Block(_Node):
    """A message content block; its text and a tool result's content are decoded only when read."""

    type: Any = msgspec.UNSET
    id: Any = msgspec.UNSET
    name: Any = msgspec.UNSET
    input: _ToolInput | None | msgspec.UnsetType = msgspec.UNSET
    tool_use_id: Any = msgspec.UNSET
    is_error: Any = msgspec.UNSET
    text: msgspec.Raw | msgspec.UnsetType = msgspec.UNSET
    content: msgspec.Raw | msgspec.UnsetType = msgspec.UNSET


class _Message(_Node):
    """An entry's ``message``: the reply's id, model, stop reason, usage and content blocks."""

    id: Any = msgspec.UNSET
    model: Any = msgspec.UNSET
    stop_reason: Any = msgspec.UNSET
    usage: Any = msgspec.UNSET
    content: list[_Block] | str | None | msgspec.UnsetType = msgspec.UNSET


class _ToolResult(_Node):
    """An entry's ``toolUseResult``: counts, an edit's patch, a subagent's id and launch, a background task's id and lifetime.

    A created file's content is decoded only when read.
    """

    type: Any = msgspec.UNSET
    searchCount: Any = msgspec.UNSET
    structuredPatch: Any = msgspec.UNSET
    toolStats: Any = msgspec.UNSET
    agentId: Any = msgspec.UNSET
    status: Any = msgspec.UNSET
    isAsync: Any = msgspec.UNSET
    backgroundTaskId: Any = msgspec.UNSET
    taskId: Any = msgspec.UNSET
    task_id: Any = msgspec.UNSET
    timeoutMs: Any = msgspec.UNSET
    persistent: Any = msgspec.UNSET
    content: msgspec.Raw | msgspec.UnsetType = msgspec.UNSET


class _Attachment(_Node):
    """An entry's ``attachment``: its type and, for a queued message, its sender; a queued prompt's text only when read."""

    type: Any = msgspec.UNSET
    origin: Any = msgspec.UNSET
    prompt: msgspec.Raw | msgspec.UnsetType = msgspec.UNSET


class _Entry(_Node):
    """A transcript line as the full scan reads it (see :func:`_absorb_line`)."""

    type: Any = msgspec.UNSET
    subtype: Any = msgspec.UNSET
    timestamp: Any = msgspec.UNSET
    isSidechain: Any = msgspec.UNSET
    isMeta: Any = msgspec.UNSET
    isApiErrorMessage: Any = msgspec.UNSET
    permissionMode: Any = msgspec.UNSET
    toolDenialKind: Any = msgspec.UNSET
    attributionSkill: Any = msgspec.UNSET
    version: Any = msgspec.UNSET
    entrypoint: Any = msgspec.UNSET
    aiTitle: Any = msgspec.UNSET
    customTitle: Any = msgspec.UNSET
    frameUrl: Any = msgspec.UNSET
    title: Any = msgspec.UNSET
    origin: Any = msgspec.UNSET
    turnOrigin: Any = msgspec.UNSET
    worktreeSession: Any = msgspec.UNSET
    message: _Message | None | msgspec.UnsetType = msgspec.UNSET
    toolUseResult: _ToolResult | str | list[msgspec.Raw] | None | msgspec.UnsetType = msgspec.UNSET
    attachment: _Attachment | None | msgspec.UnsetType = msgspec.UNSET


# A JSON object as the scan's helpers meet it: decoded by the schema above, or by ``json``.
_JSON_OBJECT = (dict, _Node)

# Holds no state between calls, and a decode never gives up the GIL, so one
# decoder serves the background scan thread and the snapshot alike.
_ENTRY_DECODER = msgspec.json.Decoder(_Entry)

@dataclass
class _ScanState:
    """Accumulated state of a full incremental scan of one transcript.

    Titles and the permission mode can sit megabytes before the tail window,
    so they are tracked here rather than in the tail parser.  ``title()``
    mirrors Claude Code's precedence: a manual rename, then the auto-generated
    title, then the first prompt.
    """

    consumed: int = 0
    totals: dict[str, int] = field(default_factory=lambda: {key: 0 for key in _USAGE_TOTAL_KEYS})
    by_model: dict[str, dict[str, int]] = field(default_factory=dict)
    model_events: list[tuple[str, str]] = field(default_factory=list)
    cli_events: list[tuple[str, str, str]] = field(default_factory=list)
    ai_title: str | None = None
    custom_title: str | None = None
    first_prompt: str | None = None
    first_command_prompt: str | None = None
    permission_mode: str | None = None
    # Consecutive and total classifier blocks (see _absorb_line).  Two plain
    # counts: whether they add up to a paused auto mode is a classification and
    # therefore the UI's to make.
    auto_denials_consecutive: int = 0
    auto_denials_total: int = 0
    # The newest worktree-state entry; None before any, and again after the
    # session left its worktree.
    worktree: WorktreeState | None = None
    # Output tokens already summed per API message id (see _unclaimed_usage).
    counted_output_by_message: dict[str, int] = field(default_factory=dict)
    # Distinct files a file-writing tool was called on (see _FILE_EDIT_TOOLS),
    # kept only to be counted, and the number of context compactions.
    edited_files: set[str] = field(default_factory=set)
    compactions: int = 0
    # Usage per skill a turn ran under (see _SKILL_NAME_PATTERN) and model, and
    # the web searches made - both only for the cost tooltip.
    by_skill: dict[str, dict[str, dict[str, int]]] = field(default_factory=dict)
    web_searches: int = 0
    # The artifacts published, address -> title, in order of first publication.
    artifacts: dict[str, str] = field(default_factory=dict)
    # Lines edits added and removed; the turn in progress (its start) and the
    # turns completed (start, end); the messages sent and received.
    lines_added: int = 0
    lines_removed: int = 0
    turn_started_at: float | None = None
    intervals: list[tuple[float, float]] = field(default_factory=list)
    messages: list[MessageEvent] = field(default_factory=list)
    # Every worktree the session switched into, first seen first: a subagent
    # started there is filed under that worktree's project folder.
    worktree_paths: list[str] = field(default_factory=list)
    # When the file's first entry was written; the tool calls its replies made,
    # and the lines its sidechain edits changed - for a subagent's own file,
    # where every entry is a sidechain one, that is the agent's work.
    started_at: float | None = None
    tool_calls: int = 0
    sidechain_lines_added: int = 0
    sidechain_lines_removed: int = 0
    # How each subagent was started, by agent id, and the subagent calls still
    # waiting for the result that names their agent (tool-use id -> launch).
    agent_launches: dict[str, AgentLaunch] = field(default_factory=dict)
    pending_launches: dict[str, AgentLaunch] = field(default_factory=dict)
    # Each tool the replies called, by name: how often, when last (POSIX) and how
    # often it failed; the tool each recent call id belongs to.
    tool_uses: dict[str, list] = field(default_factory=dict)
    tool_names_by_id: dict[str, str] = field(default_factory=dict)
    # The commands running in the background, by task id, and the calls whose
    # result has yet to say whether they do (tool-use id -> the task they would be).
    background_tasks: dict[str, BackgroundTask] = field(default_factory=dict)
    pending_tasks: dict[str, BackgroundTask] = field(default_factory=dict)
    # Memoized run-compressed timelines, one per value field, each kept with the
    # event count it was built from.  Deliberately the last field, so the
    # positional ``copy()`` below stays correct without carrying it over - a copy
    # exists to absorb one more line, so its timelines have to be rebuilt anyway.
    timeline_cache: dict[tuple[str, ...], tuple[int, list[dict[str, str]]]] = field(default_factory=dict)

    def title(self) -> str | None:
        # The housekeeping-command name is the last resort: anything later that
        # can actually name the session (a prompt, a meaningful command) wins.
        return self.custom_title or self.ai_title or self.first_prompt or self.first_command_prompt

    def timeline(self, keys: tuple[str, ...], events: Sequence[tuple[str, ...]]) -> list[dict[str, str]]:
        """Return the run-compressed timeline for *events*, rebuilt only when they have grown.

        ``_scan_result`` runs on every poll, but a transcript has usually not
        grown since the last one - and building a timeline sorts every event,
        parsing each timestamp for the sort key, which dominates the cost of an
        otherwise no-op scan (tens of milliseconds per second for a session with
        thousands of turns).  Events are only ever appended, so an unchanged
        count means an unchanged timeline.  A fresh list of fresh dicts is handed
        out, keeping the cached one unreachable from the caller.

        Parameters
        ----------
        keys : tuple of str
            Names the values are reported under in each entry, and the cache key.
        events : sequence of tuple of str
            The ``(timestamp, *values)`` events accumulated so far.
        """
        cached = self.timeline_cache.get(keys)
        if cached is None or cached[0] != len(events):
            cached = (len(events), _run_timeline(events, keys))
            self.timeline_cache[keys] = cached

        return [dict(entry) for entry in cached[1]]

    def copy(self) -> '_ScanState':
        return _ScanState(
            self.consumed,
            dict(self.totals),
            {model: dict(usage) for model, usage in self.by_model.items()},
            list(self.model_events),
            list(self.cli_events),
            self.ai_title, self.custom_title, self.first_prompt, self.first_command_prompt, self.permission_mode,
            self.auto_denials_consecutive, self.auto_denials_total, self.worktree, dict(self.counted_output_by_message),
            set(self.edited_files), self.compactions, _copy_skill_usage(self.by_skill), self.web_searches,
            dict(self.artifacts), self.lines_added, self.lines_removed, self.turn_started_at, list(self.intervals),
            list(self.messages), list(self.worktree_paths), self.started_at, self.tool_calls,
            self.sidechain_lines_added, self.sidechain_lines_removed, dict(self.agent_launches), dict(self.pending_launches),
            {name: list(use) for name, use in self.tool_uses.items()}, dict(self.tool_names_by_id),
            dict(self.background_tasks), dict(self.pending_tasks),
        )

    def usage(self) -> UsageScan:
        """Return the usage this state holds as a :class:`UsageScan` that shares no dict with it."""
        return UsageScan(
            by_model={model: dict(usage) for model, usage in self.by_model.items()},
            by_skill=_copy_skill_usage(self.by_skill),
            web_searches=self.web_searches,
            started_at=self.started_at,
            tool_calls=self.tool_calls,
            lines_added=self.sidechain_lines_added,
            lines_removed=self.sidechain_lines_removed,
            tools=_tool_use_tuples(self.tool_uses),
        )


@dataclass(frozen=True)
class _ScanResult:
    """One incremental scan's plain, JSON-serializable outcome."""

    usage: dict[str, int]
    usage_by_model: dict[str, dict[str, int]]
    model_timeline: list[dict[str, str]]
    cli_timeline: list[dict[str, str]]
    title: str | None
    permission_mode: str | None
    auto_denials_consecutive: int
    auto_denials_total: int
    worktree: WorktreeState | None
    files_edited: int
    compactions: int
    usage_by_skill: dict[str, dict[str, dict[str, int]]]
    web_searches: int
    artifacts: tuple[Artifact, ...]
    lines_added: int
    lines_removed: int
    work_intervals: tuple[tuple[float, float], ...]
    turn_open_since: float | None
    messages: tuple[MessageEvent, ...]
    worktree_paths: tuple[str, ...]
    agent_launches: dict[str, AgentLaunch]
    started_at: float | None
    tool_calls: int
    sidechain_lines_added: int
    sidechain_lines_removed: int
    tool_uses: dict[str, tuple[int, float | None, int]]
    background_tasks: tuple[BackgroundTask, ...]


@dataclass(frozen=True)
class WorktreeState:
    """The git worktree a session switched into, as its newest ``worktree-state`` entry records it.

    Attributes
    ----------
    launch_cwds : tuple of str
        The directories the session was launched from, as Claude Code records
        them (``originalCwd``, then ``preEnterOriginalCwd``) - the project the
        transcript stays filed under.  The two usually differ only in the case
        of a drive letter, which matters when matching a project-folder slug.
    path : str
        The worktree directory the session works in.
    branch : str or None
        The worktree's branch, when the entry names one.
    """

    launch_cwds: tuple[str, ...]
    path: str
    branch: str | None = None


# The first poll reads the whole file once; afterwards only newly appended
# bytes are parsed (tracked per path up to the last complete line).
_scan_cache: dict[str, _ScanState] = {}

# Serializes the read-absorb-store sequence below. pywebview runs each js_api
# call on its own thread, so two overlapping snapshot builds can otherwise share
# one cached state, both absorb the same appended bytes, and double-count usage.
_scan_lock = threading.Lock()


def prune_scan_cache(active: Iterable[tuple[SessionRoot, str, str]], located: Iterable[Path] = ()) -> None:
    """Drop scan-cache entries for sessions no longer in the registry.

    The cache holds one ``_ScanState`` per transcript ever scanned - per-model
    totals, the title, the full model-event list - and is otherwise never
    evicted, so a long-running monitor's memory grows with every session ever
    observed.  ``build_snapshot`` calls this each poll with the ``(root,
    session_id, cwd)`` of every current registry record across every session
    root, so only live sessions are retained.

    Parameters
    ----------
    active : iterable of (root, session_id, cwd)
        Every current registry session, paired with the root it came from; its
        cache key is computed exactly like :func:`_scan_appended` (path,
        case-normalized), so the two always agree - and including the root
        keeps two roots' transcripts apart even when a session_id/cwd pair
        happens to repeat across them.  The scans of the session's subagent
        transcripts (see :func:`usage_scan`) are kept with it: they lie in a
        folder named after the session - the transcript's, or that of a
        worktree the session switched into, under another project folder.
    located : iterable of Path
        Further transcripts to keep: those a current registry record's worktree
        lookup found under another project folder than its ``cwd`` names (see
        :mod:`~agent_monitor_for_claude.worktrees`), whose scan the lookup
        reads again.
    """
    keep = _ScanKeys()
    for root, session_id, cwd in active:
        if session_id and cwd:
            keep.add(os.path.normcase(str(transcript_path(root, session_id, cwd))), os.path.normcase(session_id))
    for path in located:
        keep.add(os.path.normcase(str(path)), os.path.normcase(path.stem))

    with _scan_lock:
        for key in list(_scan_cache):
            if key not in keep:
                del _scan_cache[key]
        for key in list(_pending_memo):
            if key not in keep:
                del _pending_memo[key]

    # A queued scan of a session that has left the registry would only produce
    # an entry this function drops on its next call.
    drop_pending(keep)


class _ScanKeys:
    """The scan-cache keys of a set of session transcripts and of every file below a folder named after one of the sessions."""

    def __init__(self) -> None:
        self._transcripts: set[str] = set()
        self._session_ids: set[str] = set()

    def add(self, transcript_key: str, session_id: str) -> None:
        self._transcripts.add(transcript_key)
        self._session_ids.add(session_id)

    def __contains__(self, key: object) -> bool:
        if not isinstance(key, str):
            return False

        # The last part is the file itself; a folder above it may be a session's.
        return key in self._transcripts or not self._session_ids.isdisjoint(key.split(os.sep)[:-1])


@dataclass(frozen=True)
class ApiRetry:
    """A failed API request the CLI is retrying, from its trailing ``system``/``api_error`` entry."""

    attempt: int
    max_attempts: int
    # Claude Code's own verdict that the machine is offline, as opposed to one
    # dropped connection or a server-side failure.
    offline: bool = False
    # The CLI's one-line summary of the failure, clipped - CLI text, not
    # conversation, shown in the status tooltip alone.
    detail: str | None = None


@dataclass(frozen=True)
class HookError:
    """A hook that failed without blocking: the hook's name, its exit code, how often, and its newest error line."""

    hook: str
    exit_code: int | None
    count: int
    message: str = ''


@dataclass(frozen=True)
class Question:
    """One question of an open question dialog, with the labels of its answers."""

    text: str
    options: tuple[str, ...] = ()


@dataclass(frozen=True)
class ToolCall:
    """The call a session runs or waits on: the tool, what it acts on, and what it says it does.

    ``text`` is the call's own subject - a command, a path, an address, a plan;
    ``detail`` the description the call gave itself; ``questions`` an open
    question dialog's questions.
    """

    tool: str
    text: str = ''
    detail: str = ''
    questions: tuple[Question, ...] = ()


@dataclass(frozen=True)
class PlanItem:
    """One step of a Claude Desktop plan: its text and status."""

    text: str
    status: str


@dataclass(frozen=True)
class MessageEvent:
    """A message the session sent or received: to or from whom, when, and whether it was a subagent's hand-back.

    ``peer`` is the other side as the transcript names it - a session name for
    a message sent, the sender's id for one received - and ``label`` what that
    sender calls itself.  A hand-back from a task notification carries how the
    agent ended in ``outcome`` (``completed``, ``stopped``, ``killed``,
    ``failed``); every other message leaves it empty.
    """

    direction: str
    peer: str
    at: float
    label: str = ''
    handback: bool = False
    outcome: str = ''


@dataclass(frozen=True)
class AgentLaunch:
    """How the session started one subagent: ``foreground``, ``background`` or ``skill`` (a forked skill), and the effort it asked for."""

    mode: str
    effort: str = ''


@dataclass(frozen=True)
class BackgroundTask:
    """A command the session left running: its description, when it was started and, for a monitor, when it expires (POSIX seconds)."""

    kind: str
    label: str
    started_at: float
    expires_at: float | None = None


@dataclass(frozen=True)
class Artifact:
    """An artifact the session published: its title and address as Claude Code recorded them."""

    title: str
    url: str


@dataclass(frozen=True)
class PullRequest:
    """A pull request Claude Code linked to the session: its repository, number, and web address as recorded."""

    repository: str
    number: int
    url: str | None = None


@dataclass(frozen=True)
class TranscriptState:
    """Control-metadata extracted from a session transcript."""

    has_transcript: bool
    last_stop_reason: str | None = None
    pending_tool: bool = False
    last_tool_name: str | None = None
    last_timestamp: str | None = None
    last_entry_kind: str | None = None
    # Whether any line parsed into a valid entry (even one skipped for state, like
    # a sidechain turn). Drives tail-window escalation: escalate only when nothing
    # parsed (an unreadable tail), not merely when no main-conversation timestamp
    # was captured - a long sidechain-only tail parses fine and must not re-read
    # up to 16 MB every poll.
    any_parsed: bool = False
    # The trailing API-error turn's own error token and HTTP status, exactly as
    # Claude Code writes them; both absent when the newest entry is not an error.
    # Naming the cause from them (a usage limit, an overload, a rejected request)
    # is a classification and therefore the UI's job.
    api_error_kind: str | None = None
    api_error_status: int | None = None
    # The first line of that error turn's own message, truncated - the one thing
    # the two fields above cannot express (when a limit resets, which of the
    # invalid-request cases applied). Claude Code writes this line itself, so it
    # is CLI text, not conversation, and it is shown verbatim in the status
    # tooltip alone - never parsed, and never for any other entry type.
    api_error_detail: str | None = None
    # When the error turn is a refusal by the model's safeguards: the policy
    # category and the API's own explanation of it (``message.stop_details``),
    # both absent for every other error.  API text, not conversation.
    api_refusal_category: str | None = None
    api_refusal_explanation: str | None = None
    # A usage limit's own reset: which limit was hit (``five_hour``,
    # ``seven_day``, ...) and when it lifts, in POSIX seconds - both read from the
    # trailing error entry's ``quotaLimits``, both absent for any other error.
    rate_limit_type: str | None = None
    rate_limit_resets_at: float | None = None
    # Set while the newest entry is a failed request the CLI is retrying.
    api_retry: ApiRetry | None = None
    # When a scheduled ``/loop`` run is due, in POSIX seconds: the newest
    # wakeup call's time plus its delay.  Kept even once past: the snapshot
    # turns it into seconds from now, and a past one simply no longer applies.
    wakeup_at: float | None = None
    # How the newest turn ended in Claude Desktop's wrap-up call: ``blocked``
    # (cannot go on without your decision), ``ask`` (ends on a question for
    # you), or None.  Cleared by any later tool call or prompt.
    turn_end_signal: str | None = None
    # What opened the newest turn (see _TURN_ORIGINS), or None when unknown.
    turn_origin: str | None = None
    # Display details from the tail, each the newest value Claude Code wrote (see
    # _TailDetails): the git branch, the reply's effort level and speed, how many
    # tokens the newest reply's context held and on which model, the session's
    # dollar budget, prompts still queued, Claude Desktop's progress list (the
    # 1-based step in progress and the step count), the hooks that failed, the
    # artifact count, and the pull requests Claude Code linked.
    git_branch: str | None = None
    effort: str | None = None
    speed: str | None = None
    context_tokens: int | None = None
    context_model: str | None = None
    # The prompt cache's lifetime as the newest reply that wrote to it set it (300
    # or 3600 seconds), and when it lapses (POSIX seconds): every request that
    # reads or writes the cache restarts that lifetime.
    cache_ttl_seconds: int | None = None
    cache_expires_at: float | None = None
    budget_used: float | None = None
    budget_total: float | None = None
    queued: int = 0
    plan_step: int | None = None
    plan_total: int = 0
    hook_errors: tuple[HookError, ...] = ()
    artifact_count: int | None = None
    pr_links: tuple[PullRequest, ...] = ()
    # From the full scan: the artifacts published (empty while that scan is
    # pending), distinct files edited and context compactions (both None then).
    artifacts: tuple[Artifact, ...] = ()
    # The call the session runs or waits on, and when it was made (POSIX
    # seconds); the newest reply's text; the plan's steps.
    current_tool: ToolCall | None = None
    current_tool_at: float | None = None
    last_reply: str | None = None
    # The Claude Desktop sessions that reply links to (``local_<uuid>`` ids).
    mentions: tuple[str, ...] = ()
    plan_items: tuple[PlanItem, ...] = ()
    # From the full scan: lines the session's edits added and removed (its
    # subagents' included), the intervals it worked (start, end), and the
    # messages it sent and received.
    lines_added: int | None = None
    lines_removed: int | None = None
    work_intervals: tuple[tuple[float, float], ...] = ()
    # When the turn still running started (a prompt with no final reply yet).
    turn_open_since: float | None = None
    messages: tuple[MessageEvent, ...] = ()
    # Every worktree the session switched into, and how each subagent was
    # started, by agent id (full scan).
    worktree_paths: tuple[str, ...] = ()
    agent_launches: dict[str, AgentLaunch] = field(default_factory=dict)
    # Each tool the conversation called: how often, and when last (full scan).
    tool_uses: dict[str, tuple[int, float | None, int]] = field(default_factory=dict)
    # The commands still running in the background, oldest first (full scan).
    background_tasks: tuple[BackgroundTask, ...] = ()
    files_edited: int | None = None
    compactions: int | None = None
    age_seconds: float | None = None
    title: str | None = None
    model: str | None = None
    cli_version: str | None = None
    # The app that wrote the newest main-conversation entry naming one (tail).
    cli_entrypoint: str | None = None
    usage: dict[str, int] | None = None
    usage_by_model: dict[str, dict[str, int]] | None = None
    # Usage per skill and model, and the web searches made; None/0 while the
    # full scan is pending, like the usage above.
    usage_by_skill: dict[str, dict[str, dict[str, int]]] | None = None
    web_searches: int = 0
    model_timeline: list[dict[str, str]] | None = None
    cli_timeline: list[dict[str, str]] | None = None
    permission_mode: str | None = None
    # How many tool calls the auto-mode classifier blocked in a row, and in the
    # session overall.  Counted from the denial entries' own ``toolDenialKind``
    # field; no part of the refusal's text is read.
    auto_denials_consecutive: int = 0
    auto_denials_total: int = 0
    # True while the transcript's first full scan still runs in the background:
    # usage and both timelines are then None - unknown rather than empty - the
    # denial counts read zero (the calmer reading: no pause badge), and the
    # title and mode are the newest ones near the end of the file.
    scan_pending: bool = False


@dataclass(frozen=True)
class HistoryState:
    """Display metadata for a past (non-live) session transcript."""

    session_id: str
    cwd: str | None = None
    title: str | None = None
    model: str | None = None
    cli_version: str | None = None
    cli_entrypoint: str | None = None
    git_branch: str | None = None
    age_seconds: float | None = None
    usage: UsageScan = field(default_factory=UsageScan)
    artifacts: tuple[Artifact, ...] = ()
    # Every worktree the session switched into: the agents it started there lie
    # under that worktree's project folder.
    worktree_paths: tuple[str, ...] = ()


def state_for(root: SessionRoot, session_id: str, cwd: str) -> TranscriptState:
    """Return the transcript state for a session under *root*, or an empty state if none exists."""
    if not session_id or not cwd:
        return TranscriptState(has_transcript=False)

    path = transcript_path(root, session_id, cwd)
    if not path.is_file():
        return TranscriptState(has_transcript=False)

    try:
        mtime = path.stat().st_mtime
    except OSError:
        return TranscriptState(has_transcript=False)

    state = _parse(_read_tail(path))
    for window in _TAIL_ESCALATION[1:]:
        if state.any_parsed:
            break
        state = _parse(_read_tail(path, window))

    scan = _scan_or_defer(path)
    age_seconds = _activity_age(state.last_timestamp, mtime)
    if scan is None:
        title, permission_mode = _recent_title_and_mode(path)
        return replace(state, age_seconds=age_seconds, title=title, permission_mode=permission_mode, scan_pending=True)

    return replace(state, age_seconds=age_seconds, usage=scan.usage, usage_by_model=scan.usage_by_model,
                   usage_by_skill=scan.usage_by_skill, web_searches=scan.web_searches,
                   model_timeline=scan.model_timeline, cli_timeline=scan.cli_timeline,
                   title=scan.title, permission_mode=scan.permission_mode,
                   auto_denials_consecutive=scan.auto_denials_consecutive,
                   auto_denials_total=scan.auto_denials_total,
                   files_edited=scan.files_edited, compactions=scan.compactions, artifacts=scan.artifacts,
                   lines_added=scan.lines_added, lines_removed=scan.lines_removed,
                   work_intervals=scan.work_intervals, turn_open_since=scan.turn_open_since, messages=scan.messages,
                   worktree_paths=scan.worktree_paths, agent_launches=scan.agent_launches, tool_uses=scan.tool_uses,
                   background_tasks=scan.background_tasks)


def full_texts(root: SessionRoot, session_id: str, cwd: str) -> TranscriptState | None:
    """Return the session's tail state with its current call and last reply uncut, or None without a transcript.

    The snapshot cuts both to a display length for every session on every poll;
    this reads them whole for the one session the details show, on request.
    Only those two values differ from :func:`state_for`'s tail parse.
    """
    if not session_id or not cwd:
        return None

    path = transcript_path(root, session_id, cwd)
    if not path.is_file():
        return None

    state = _parse(_read_tail(path), full=True)
    for window in _TAIL_ESCALATION[1:]:
        if state.any_parsed:
            break
        state = _parse(_read_tail(path, window), full=True)

    return state


def final_reply(path: Path) -> str | None:
    """Return a subagent's result, whole, or None when it has given none yet.

    The result is what the session it reports to receives: the report a
    background agent hands back through the ``SubagentHandback`` tool (its
    ``message``), a workflow agent's ``StructuredOutput`` (its input, as JSON),
    or else its newest reply's text - whichever of them is newest.  Every entry
    of its file is a sidechain one, which the tail parse skips, so the tail is
    read here for that one value and nothing else of the entry.  The window
    grows like :func:`state_for`'s when the tail holds none of them.
    """
    for window in _TAIL_ESCALATION:
        for line in reversed(_read_tail(path, window)):
            if '"assistant"' not in line:
                continue
            entry = _load(line)
            if entry is None or entry.get('type') != 'assistant':
                continue
            message = entry.get('message')
            content = message.get('content') if isinstance(message, dict) else None
            result = _handed_back(content) or _reply_text(content, full=True)
            if result:
                return result

    return None


def result_from_steps(steps: list[dict[str, Any]]) -> str | None:
    """Return the result :func:`final_reply` reads, taken from :func:`agent_steps`' list instead of the file.

    The newest of a ``SubagentHandback`` call's ``message``, a ``StructuredOutput``
    call's input as JSON, or a reply's text - its text blocks joined as
    :func:`_reply_text` joins them.  The steps are read incrementally anyway, so
    a working agent whose newest entries are tool calls only costs no re-read of
    its tail.
    """
    for index in range(len(steps) - 1, -1, -1):
        step = steps[index]
        if step.get('kind') == 'call':
            tool_input = step.get('input') or {}
            message = tool_input.get('message')
            if step.get('tool') == _HANDBACK_TOOL and isinstance(message, str) and message.strip():
                return message.strip()
            if step.get('tool') == _STRUCTURED_OUTPUT_TOOL and tool_input:
                return json.dumps(tool_input, ensure_ascii=False, indent=2)
            continue
        if step.get('kind') == 'text':
            parts = [step['text']]
            while index > 0 and steps[index - 1].get('kind') == 'text' and steps[index - 1].get('reply') == step.get('reply'):
                index -= 1
                parts.insert(0, steps[index]['text'])
            return '\n'.join(part for part in parts if part)

    return None


def agent_steps(path: Path) -> list[dict[str, Any]]:
    """Return everything a subagent did, in order: each tool call with its input and its result, and each reply's text.

    Read in full, on request, for the one agent the details show - the whole
    file, since a step's request and result are the point.  A call is
    ``{kind: 'call', id, tool, input, at, result, error, result_at}`` (the
    result ``None`` while it runs, ``error`` the result's own ``is_error``),
    a reply ``{kind: 'text', text, at}``; ``at`` is POSIX seconds or None.
    Thinking blocks stay unread.  An unreadable file has no steps.

    A running agent's details ask again whenever it writes, so the steps read
    so far are kept per file and only what was appended since is read; a line
    still being written waits for the next call, and a file that shrank is read
    afresh.  The newest few files are kept (``_STEPS_CACHE_MAX``).
    """
    key = os.path.normcase(str(path))
    try:
        size = path.stat().st_size
    except OSError:
        return []

    with _steps_lock:
        cache = _steps_cache.pop(key, None)
        if cache is None or size < cache.consumed:
            cache = _StepsCache()
        if size > cache.consumed:
            try:
                with path.open('rb') as handle:
                    handle.seek(cache.consumed)
                    data = handle.read(size - cache.consumed)
            except OSError:
                return []
            complete = data.rfind(b'\n') + 1
            _absorb_steps(data[:complete].split(b'\n'), False, cache.steps, cache.calls)
            cache.consumed += complete
        _steps_cache[key] = cache
        while len(_steps_cache) > _STEPS_CACHE_MAX:
            _steps_cache.pop(next(iter(_steps_cache)))

        # Copies, so a later result filled into a cached step never reaches an answer already given.
        return [dict(step) for step in cache.steps]


@dataclass
class _StepsCache:
    """The steps read from one agent file so far, the calls among them by id (for their results), and the bytes consumed."""

    consumed: int = 0
    steps: list[dict[str, Any]] = field(default_factory=list)
    calls: dict[str, dict[str, Any]] = field(default_factory=dict)


_steps_cache: dict[str, _StepsCache] = {}
# pywebview answers each bridge call on its own thread.
_steps_lock = threading.Lock()
_STEPS_CACHE_MAX = 8


def session_steps(path: Path, tail_bytes: int = _SESSION_STEPS_TAIL_BYTES) -> tuple[list[dict[str, Any]], bool]:
    """Return what a session's own conversation did lately, as :func:`agent_steps` describes it, and whether older steps were left out.

    A session's transcript can run to hundreds of megabytes, so only its last
    *tail_bytes* are read - on request, for the session the details show.  A
    call whose result lies beyond the window shows without one, a result
    whose call does not is dropped; sidechain entries (an older version's
    subagent turns) are not the session's own and are skipped.
    """
    try:
        with path.open('rb') as handle:
            size = handle.seek(0, os.SEEK_END)
            partial = size > tail_bytes
            handle.seek(size - tail_bytes if partial else 0)
            if partial:
                handle.readline()
            return _read_steps(handle, main_only=True), partial
    except OSError:
        return [], False


def _read_steps(handle: BinaryIO, main_only: bool) -> list[dict[str, Any]]:
    """Read the steps from *handle*'s position on; *main_only* skips sidechain entries."""
    steps: list[dict[str, Any]] = []
    _absorb_steps(handle, main_only, steps, {})
    return steps


# --- failed hooks in a transcript, each with what it ran and answered ---

_HOOK_FAILURE_MARKER = b'"hook_non_blocking_error"'
# The newest failures listed, and the most of a hook's command and output passed on.
_MAX_HOOK_FAILURES = 100
_HOOK_TEXT_MAX_CHARS = 4000


def hook_failures(path: Path) -> list[dict[str, Any]]:
    """Return the session's failed hooks, newest first, each whole: what ran, how it ended, what it wrote, and which call set it off.

    A failure is ``{at, event, hook, command, exit_code, duration_ms, stderr,
    stdout, tool, tool_text}`` - ``tool``/``tool_text`` describe the tool call
    whose use started the hook (empty for a hook no call started, such as one
    on a prompt).  Read on request, for the session the details show: only the
    lines holding a failure are parsed, then only the call lines naming one of
    their ids.  Command and output are cut to ``_HOOK_TEXT_MAX_CHARS``.
    """
    failures: list[dict[str, Any]] = []
    try:
        with path.open('rb') as handle:
            for line in handle:
                if _HOOK_FAILURE_MARKER in line:
                    failure = _hook_failure(line)
                    if failure is not None:
                        failures.append(failure)
            failures = failures[-_MAX_HOOK_FAILURES:]
            wanted = {failure['tool_use_id'] for failure in failures if failure['tool_use_id']}
            calls = _calls_by_id(handle, wanted) if wanted else {}
    except OSError:
        return []

    for failure in failures:
        call = calls.get(failure.pop('tool_use_id'))
        failure['tool'] = call.tool if call else ''
        failure['tool_text'] = call.text if call else ''

    return list(reversed(failures))


def _hook_failure(line: bytes) -> dict[str, Any] | None:
    """One ``hook_non_blocking_error`` attachment's fields, or None when the line is something else."""
    try:
        entry = json.loads(line)
    except ValueError:
        return None
    attachment = entry.get('attachment') if isinstance(entry, dict) else None
    if not isinstance(attachment, dict) or attachment.get('type') != 'hook_non_blocking_error':
        return None

    def text(key: str) -> str:
        value = attachment.get(key)
        return _clip(value, _HOOK_TEXT_MAX_CHARS) if isinstance(value, str) else ''

    def number(key: str) -> int | None:
        value = attachment.get(key)
        return value if isinstance(value, int) and not isinstance(value, bool) else None

    stderr = text('stderr')
    if _hook_message(stderr) == '' and _HOOK_NO_OUTPUT in stderr:
        stderr = ''

    return {
        'at': _timestamp_epoch(entry.get('timestamp') if isinstance(entry.get('timestamp'), str) else None),
        'event': text('hookEvent'), 'hook': text('hookName'), 'command': text('command'),
        'exit_code': number('exitCode'), 'duration_ms': number('durationMs'), 'stderr': stderr, 'stdout': text('stdout'),
        'tool_use_id': attachment.get('toolUseID') if isinstance(attachment.get('toolUseID'), str) else '',
    }


def _calls_by_id(handle: BinaryIO, wanted: set[str]) -> dict[str, ToolCall]:
    """The tool calls in *handle* whose ids are in *wanted*, described like the current call; the file is read again from its start."""
    markers = [identifier.encode('utf-8') for identifier in wanted]
    calls: dict[str, ToolCall] = {}
    handle.seek(0)
    for line in handle:
        if b'"tool_use"' not in line or not any(marker in line for marker in markers):
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        message = entry.get('message') if isinstance(entry, dict) else None
        content = message.get('content') if isinstance(message, dict) else None
        for block in content if isinstance(content, list) else []:
            if isinstance(block, dict) and block.get('type') == 'tool_use' and _text(block.get('id')) in wanted:
                call = _tool_call(block)
                if call is not None:
                    calls[block['id']] = call

    return calls


# --- images in a transcript: where they are, and one of them on request ---

# A line holding an image block; Claude Code writes its JSON without spaces.
_IMAGE_MARKER = b'"type":"image"'
# A line holding a call that can return an image: a file read, or an MCP tool (a browser screenshot).
_IMAGE_TOOL_MARKERS = (b'"name":"Read"', b'"name":"mcp__')
# The image formats shown; anything else in a transcript is left out.
_IMAGE_MEDIA_TYPES = frozenset({'image/png', 'image/jpeg', 'image/gif', 'image/webp'})
# The newest images listed per file, and the largest one handed over (decoded bytes).
_MAX_MEDIA = 200
_MAX_IMAGE_BYTES = 12 * 1024 * 1024
# Calls remembered by id while a file is indexed, for the tool name and path beside an image.
_MAX_MEDIA_CALLS = 4000
_MEDIA_CACHE_MAX = 8
_BASE64_PATTERN = re.compile(r'[A-Za-z0-9+/]*={0,2}')


def media_index(path: Path) -> list[dict[str, Any]]:
    """Return the images in a transcript, newest first: where each came from and when, never its data.

    An image is ``{id, at, origin, tool, path, media_type, bytes}``: ``origin``
    is ``pasted`` for one the user put into a prompt and ``tool`` for one a tool
    returned - ``tool`` names it, ``path`` is the file a ``Read`` opened;
    ``bytes`` is its size decoded; ``id`` locates it for :func:`media_image`.
    Read on request, for the session or subagent the details show; only lines
    holding an image block or a call that can return one are parsed, the file
    is indexed once and then only what was appended since, like
    :func:`agent_steps`.  An unreadable file has no images.
    """
    key = os.path.normcase(str(path))
    try:
        size = path.stat().st_size
    except OSError:
        return []

    with _media_lock:
        cache = _media_cache.pop(key, None)
        if cache is None or size < cache.consumed:
            cache = _MediaCache()
        if size > cache.consumed:
            try:
                _absorb_media(path, cache, size)
            except OSError:
                return []
        _media_cache[key] = cache
        while len(_media_cache) > _MEDIA_CACHE_MAX:
            _media_cache.pop(next(iter(_media_cache)))

        return [dict(item) for item in reversed(cache.images[-_MAX_MEDIA:])]


def media_image(path: Path, media_id: str) -> dict[str, str] | None:
    """Return one image :func:`media_index` listed for *path*: ``{media_type, data}`` with the data base64, or None.

    Only an id the index holds is read, so a request can never point the read
    at another place in the file; the image must be one of the listed formats,
    real base64 and no larger than ``_MAX_IMAGE_BYTES``.
    """
    if not isinstance(media_id, str):
        return None
    with _media_lock:
        cache = _media_cache.get(os.path.normcase(str(path)))
        known = cache is not None and any(item['id'] == media_id for item in cache.images)
    if not known:
        return None
    offset_text, _, index_text = media_id.partition('.')
    if not offset_text.isdigit() or not index_text.isdigit():
        return None

    try:
        with path.open('rb') as handle:
            handle.seek(int(offset_text))
            line = handle.readline()
    except OSError:
        return None
    try:
        entry = json.loads(line)
    except ValueError:
        return None
    images = list(_entry_images(entry))
    index = int(index_text)
    if index >= len(images):
        return None
    source = images[index][0]
    media_type, data = source.get('media_type'), source.get('data')
    if media_type not in _IMAGE_MEDIA_TYPES or not isinstance(data, str) or len(data) * 3 // 4 > _MAX_IMAGE_BYTES:
        return None
    if not _BASE64_PATTERN.fullmatch(data):
        return None

    return {'media_type': media_type, 'data': data}


@dataclass
class _MediaCache:
    """The images found in one file so far, the calls that can return one (id -> (tool, path)), and the bytes consumed."""

    consumed: int = 0
    images: list[dict[str, Any]] = field(default_factory=list)
    calls: dict[str, tuple[str, str]] = field(default_factory=dict)


_media_cache: dict[str, _MediaCache] = {}
_media_lock = threading.Lock()


def _absorb_media(path: Path, cache: _MediaCache, size: int) -> None:
    """Index the complete lines of *path* from ``cache.consumed`` up to *size*, line by line, keeping each image line's offset."""
    with path.open('rb') as handle:
        handle.seek(cache.consumed)
        offset = cache.consumed
        while offset < size:
            line = handle.readline()
            if not line or not line.endswith(b'\n'):
                break
            if _IMAGE_MARKER in line or (b'"tool_use"' in line and any(marker in line for marker in _IMAGE_TOOL_MARKERS)):
                _note_media_line(line, offset, cache)
            offset += len(line)
        cache.consumed = offset
    del cache.images[:-_MAX_MEDIA]


def _note_media_line(line: bytes, offset: int, cache: _MediaCache) -> None:
    """Remember the image-capable calls of one line and list its images."""
    try:
        entry = json.loads(line)
    except ValueError:
        return
    if not isinstance(entry, dict):
        return
    message = entry.get('message')
    content = message.get('content') if isinstance(message, dict) else None
    if entry.get('type') == 'assistant' and isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and block.get('type') == 'tool_use' and isinstance(block.get('id'), str):
                name = block.get('name') if isinstance(block.get('name'), str) else ''
                tool_input = block.get('input') if isinstance(block.get('input'), dict) else {}
                file_path = tool_input.get('file_path') if name == 'Read' else None
                cache.calls[block['id']] = (name, file_path if isinstance(file_path, str) else '')
        while len(cache.calls) > _MAX_MEDIA_CALLS:
            cache.calls.pop(next(iter(cache.calls)))
        return

    at = _timestamp_epoch(entry.get('timestamp') if isinstance(entry.get('timestamp'), str) else None)
    for index, (source, tool_use_id) in enumerate(_entry_images(entry)):
        media_type = source.get('media_type')
        data = source.get('data')
        # The checks media_image applies: an image it would refuse is not listed,
        # or its tile could never load and would be asked for on every render.
        if media_type not in _IMAGE_MEDIA_TYPES or not isinstance(data, str) or len(data) * 3 // 4 > _MAX_IMAGE_BYTES:
            continue
        if not _BASE64_PATTERN.fullmatch(data):
            continue
        tool, file_path = cache.calls.get(tool_use_id, ('', '')) if tool_use_id else ('', '')
        cache.images.append({
            'id': f'{offset}.{index}', 'at': at, 'origin': 'tool' if tool_use_id else 'pasted',
            'tool': tool, 'path': file_path, 'media_type': media_type, 'bytes': len(data) * 3 // 4,
        })


def _entry_images(entry: Any) -> Iterator[tuple[dict[str, Any], str]]:
    """Each base64 image block of a user entry, in order, with the id of the call whose result holds it ('' for a prompt's own)."""
    if not isinstance(entry, dict) or entry.get('type') != 'user':
        return
    message = entry.get('message')
    content = message.get('content') if isinstance(message, dict) else None
    for block in content if isinstance(content, list) else []:
        if not isinstance(block, dict):
            continue
        if block.get('type') == 'image':
            source = block.get('source')
            if isinstance(source, dict) and source.get('type') == 'base64':
                yield source, ''
        elif block.get('type') == 'tool_result':
            tool_use_id = block.get('tool_use_id') if isinstance(block.get('tool_use_id'), str) else ''
            inner = block.get('content')
            for item in inner if isinstance(inner, list) else []:
                if isinstance(item, dict) and item.get('type') == 'image':
                    source = item.get('source')
                    if isinstance(source, dict) and source.get('type') == 'base64':
                        yield source, tool_use_id


def _absorb_steps(lines: Iterable[bytes], main_only: bool, steps: list[dict[str, Any]], calls: dict[str, dict[str, Any]]) -> None:
    """Add the steps in *lines* to *steps*, matching each result to its call in *calls*; *main_only* skips sidechain entries."""
    for raw_line in lines:
        if b'"assistant"' not in raw_line and _TOOL_RESULT_MARKER not in raw_line:
            continue
        entry = _load(raw_line.decode('utf-8', errors='replace'))
        if entry is None or (main_only and entry.get('isSidechain') is True):
            continue
        message = entry.get('message')
        content = message.get('content') if isinstance(message, dict) else None
        if not isinstance(content, list):
            continue
        at = _timestamp_epoch(entry.get('timestamp'))
        if entry.get('type') == 'assistant':
            _note_steps(content, at, steps, calls)
        elif entry.get('type') == 'user':
            _note_results(entry, content, at, calls)


# Numbers the replies _note_steps reads, so the text blocks of one can be told apart from the next's.
_reply_numbers = itertools.count()


def _note_steps(content: list, at: float | None, steps: list[dict[str, Any]], calls: dict[str, dict[str, Any]]) -> None:
    """Add a reply's tool calls and texts to *steps*, each call kept by its id for its result.

    A text step carries ``reply``, the same number for every text block of one
    reply, so its texts can be joined again (see :func:`result_from_steps`).
    """
    reply = next(_reply_numbers)
    for block in content:
        if not isinstance(block, dict):
            continue
        if block.get('type') == 'tool_use' and isinstance(block.get('id'), str):
            name = block.get('name')
            tool_input = block.get('input')
            step = {
                'kind': 'call', 'id': block['id'], 'tool': name if isinstance(name, str) else '',
                'input': tool_input if isinstance(tool_input, dict) else {}, 'at': at, 'result': None, 'error': False,
                'outcome': '', 'exit_code': None, 'result_at': None,
            }
            calls[block['id']] = step
            steps.append(step)
        elif block.get('type') == 'text' and isinstance(block.get('text'), str) and block['text'].strip():
            steps.append({'kind': 'text', 'text': block['text'].strip(), 'at': at, 'reply': reply})


def _note_results(entry: dict, content: list, at: float | None, calls: dict[str, dict[str, Any]]) -> None:
    """Attach each tool result in a user entry to the call it answers, with how it ended.

    ``outcome`` is ``failed`` for an error result (``exit_code`` its command's
    exit status when it opens with one), ``rejected`` for a call you turned
    down, ``interrupted`` for a command stopped before it finished, else ``''``.
    """
    tool_result = entry.get('toolUseResult')
    interrupted = isinstance(tool_result, dict) and tool_result.get('interrupted') is True
    for block in content:
        if not isinstance(block, dict) or block.get('type') != 'tool_result' or _text(block.get('tool_use_id')) not in calls:
            continue
        step = calls[block['tool_use_id']]
        text = _result_text(block.get('content'))
        error = block.get('is_error') is True
        exit_code = _EXIT_CODE.match(text) if error else None
        declined = _declined_outcome(text) if error else None
        if declined is not None:
            outcome = declined
        elif interrupted:
            outcome = 'interrupted'
        else:
            outcome = 'failed' if error else ''
        step['result'] = text
        step['error'] = outcome == 'failed'
        step['outcome'] = outcome
        step['exit_code'] = int(exit_code.group(1)) if exit_code else None
        step['result_at'] = at


def _result_text(content: object) -> str:
    """A tool result's text: the string itself, or its text blocks joined, an image standing in as ``[image]``."""
    if isinstance(content, str):
        return content
    parts: list[str] = []
    for block in content if isinstance(content, list) else ():
        if isinstance(block, dict) and block.get('type') == 'text' and isinstance(block.get('text'), str):
            parts.append(block['text'])
        elif isinstance(block, dict) and block.get('type') == 'image':
            parts.append('[image]')

    return '\n'.join(parts)


def _handed_back(content: object) -> str | None:
    """The report a reply's result tool hands back - a ``SubagentHandback`` message, a ``StructuredOutput`` as JSON - or None."""
    for block in content if isinstance(content, list) else ():
        if not isinstance(block, dict) or block.get('type') != 'tool_use' or not isinstance(block.get('input'), dict):
            continue
        tool_input = block['input']
        if block.get('name') == _HANDBACK_TOOL and isinstance(tool_input.get('message'), str) and tool_input['message'].strip():
            return tool_input['message'].strip()
        if block.get('name') == _STRUCTURED_OUTPUT_TOOL and tool_input:
            return json.dumps(tool_input, ensure_ascii=False, indent=2)

    return None


def worktree_for(path: Path) -> WorktreeState | None:
    """Return the worktree the session behind transcript *path* currently works in, or None.

    Runs the same incremental scan :func:`state_for` uses, so the scan cache it
    leaves behind serves the next :func:`state_for` call for the same file.  A
    large file not scanned yet is not read in full here - the lookup runs on the
    poll - but queued for the background scan, and answered meanwhile from its
    newest ``worktree-state`` entry within the last ``_PENDING_LOOKBACK_BYTES``
    (see :func:`_recent_worktree`).
    """
    result = _scan_or_defer(path)
    if result is not None:
        return result.worktree

    return _recent_worktree(path)


def history_state_for(path: Path, before_chunk: Callable[[], None] | None = None) -> HistoryState:
    """Return display metadata for a past session transcript, keyed by its file.

    Unlike :func:`state_for` - which begins from a live registry record and
    needs only the tail plus an incremental usage scan - a history entry is
    discovered by walking ``projects/`` and has no registry record, so its
    ``cwd`` (used to group the session under its project) is unknown up front
    and must be recovered from the transcript itself.

    The correct title can sit anywhere in the file (a late rename writes its
    entry at that point, not at the head), and the cost needs every reply's
    usage, so the whole file runs once through the same scan a live session
    gets (:func:`_scan_history`), plus the first ``cwd``.  The current model,
    the branch and the activity age come from a cheap tail read.

    Parameters
    ----------
    path : Path
        The session-level transcript file (``projects/<slug>/<session>.jsonl``).
    before_chunk : Callable, optional
        Runs before every chunk of the full read, where a background build gives way to the poll.
    """
    session_id = path.stem
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return HistoryState(session_id=session_id)

    scan, cwd = _scan_history(path, before_chunk)
    tail = _parse(_read_tail(path))
    # Escalate the tail window only when nothing parsed (an unreadable tail),
    # exactly like state_for: a single trailing entry larger than 256 KB (a giant
    # tool result) yields no complete line, leaving the model blank and the age
    # from mtime. A parseable-but-timestampless tail must not keep escalating.
    for window in _TAIL_ESCALATION[1:]:
        if tail.any_parsed:
            break
        tail = _parse(_read_tail(path, window))
    age_seconds = _activity_age(tail.last_timestamp, mtime)

    return HistoryState(
        session_id=session_id, cwd=cwd, title=scan.title(), model=tail.model, cli_version=tail.cli_version,
        cli_entrypoint=tail.cli_entrypoint, git_branch=tail.git_branch, age_seconds=age_seconds, usage=scan.usage(),
        artifacts=_artifact_list(scan.artifacts), worktree_paths=tuple(scan.worktree_paths),
    )


def usage_scan(path: Path) -> UsageScan | None:
    """Return the usage in a live session's subagent transcript, or None while its first scan runs in the background.

    The incremental, cached scan :func:`state_for` uses, on a state that never
    looks for a first prompt: a subagent's prompt is not the session's title,
    and only the usage of this file is wanted.
    """
    scan = _scan_or_defer(path, _usage_only_state)
    if scan is None:
        return None

    return UsageScan(
        by_model=scan.usage_by_model, by_skill=scan.usage_by_skill, web_searches=scan.web_searches, started_at=scan.started_at,
        tool_calls=scan.tool_calls, lines_added=scan.sidechain_lines_added, lines_removed=scan.sidechain_lines_removed, tools=scan.tool_uses,
    )


def usage_scan_once(path: Path, before_chunk: Callable[[], None] | None = None) -> UsageScan:
    """Return the usage in a past session's subagent transcript, read once and not cached.

    A file that cannot be read counts as empty - the session's cost is then
    the part that could be read, never an error.
    """
    state = _usage_only_state()
    try:
        _absorb_file(path, state, path.stat().st_size, before_chunk)
    except OSError:
        return UsageScan()

    return state.usage()


def _usage_only_state() -> _ScanState:
    """Return a fresh scan state that skips the search for a first prompt (see :func:`usage_scan`)."""
    return _ScanState(first_prompt='')


def _scan_history(path: Path, before_chunk: Callable[[], None] | None = None) -> tuple[_ScanState, str | None]:
    """Read a past transcript once through the full scan, also resolving the session cwd.

    Every line goes through ``_absorb_line``, exactly as a live session's
    first scan, which yields the title (Claude Code's precedence: a manual
    rename, then the generated title, then the first prompt) and the usage the
    cost is priced from.  The first entry carrying a ``cwd`` is parsed once
    more for that path.  Read in chunks, so a large transcript is never held
    in memory whole.  An unreadable file yields an empty state and no cwd.
    *before_chunk*, when given, runs before every chunk is read (see :func:`_absorb_file`).
    """
    state = _ScanState()
    cwd: str | None = None

    try:
        with path.open('rb') as handle:
            remainder = b''
            while True:
                if before_chunk is not None:
                    before_chunk()
                chunk = handle.read(_SCAN_CHUNK_BYTES)
                if not chunk:
                    break

                lines = (remainder + chunk).split(b'\n')
                remainder = lines.pop()
                for raw_line in lines:
                    if cwd is None and _CWD_MARKER in raw_line:
                        cwd = _entry_cwd(raw_line)
                    _absorb_line(raw_line, state)
    except OSError:
        return _ScanState(), None

    if remainder:
        if cwd is None and _CWD_MARKER in remainder:
            cwd = _entry_cwd(remainder)
        _absorb_line(remainder, state)

    return state, cwd


def head_cwd(path: Path) -> str | None:
    """Return the ``cwd`` of the first entry naming one within the first ``_HEAD_CWD_BYTES`` of the transcript at *path*, or None.

    Only the first entries are read, and of those only the one carrying a
    ``cwd`` is parsed; an unreadable file yields None.
    """
    try:
        with path.open('rb') as handle:
            head = handle.read(_HEAD_CWD_BYTES)
    except OSError:
        return None

    for raw_line in head.split(b'\n'):
        if _CWD_MARKER in raw_line:
            cwd = _entry_cwd(raw_line)
            if cwd is not None:
                return cwd

    return None


def _entry_cwd(raw_line: bytes) -> str | None:
    """Return the ``cwd`` of the entry on *raw_line*, or None."""
    entry = _load(raw_line.decode('utf-8', errors='ignore'))
    value = entry.get('cwd') if entry is not None else None
    return value if isinstance(value, str) and value else None


def _activity_age(last_timestamp: str | None, mtime: float) -> float:
    """Return seconds since the session's last transcript activity.

    Prefers the newest entry's timestamp, so an idle process that rewrites
    session metadata in place - bumping the file mtime without appending a
    turn - does not reset the age.  Falls back to the file mtime only when no
    entry carries a parseable timestamp.
    """
    epoch = _timestamp_epoch(last_timestamp)
    if epoch is None:
        epoch = mtime

    return max(0.0, time.time() - epoch)


def _timestamp_epoch(timestamp: str | None) -> float | None:
    """Convert an ISO-8601 transcript timestamp to POSIX seconds, or None.

    Claude Code records timestamps in UTC with a trailing ``Z``; that suffix
    is normalized to an explicit offset, and a value without any offset is
    read as UTC, so the result is directly comparable to ``time.time()``.
    """
    if not isinstance(timestamp, str) or not timestamp:
        return None

    text = timestamp.strip()
    if text.endswith('Z'):
        text = text[:-1] + '+00:00'

    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None

    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)

    return parsed.timestamp()


def _read_tail(path: Path, max_bytes: int = _TAIL_BYTES) -> list[str]:
    """Return the last lines of *path*, dropping a leading partial line."""
    try:
        with path.open('rb') as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            start = max(0, size - max_bytes)
            handle.seek(start)
            data = handle.read()
    except OSError:
        return []

    # Split on the record delimiter only, exactly like the incremental scanner
    # (``_scan_appended``): str.splitlines() also breaks on U+0085/U+2028 and
    # other Unicode boundaries a JSON value may legitimately contain, which would
    # shred that entry into unparseable fragments and lose the newest state.
    lines = data.decode('utf-8', errors='ignore').split('\n')
    if start > 0 and lines:
        return lines[1:]

    return lines


def _leading_text_starts_with(content: object, prefixes: tuple[str, ...]) -> bool:
    """Return True if a user entry's leading text opens with one of *prefixes*.

    The entry's text never leaves this function: it is compared against fixed
    control strings and only the boolean result is returned.  That is what keeps
    the two marker checks below inside the module's privacy boundary - a helper
    handing the text back would put conversation content in reach of every
    caller in the module.
    """
    text = None
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        for block in content:
            if isinstance(block, _JSON_OBJECT) and block.get('type') == 'text':
                text = block.get('text')
                break

    if not isinstance(text, str):
        return False

    stripped = text.lstrip()

    return any(stripped.startswith(prefix) for prefix in prefixes)


def _is_interrupt_marker(content: object) -> bool:
    """Return True if a user entry's content is Claude Code's interrupt marker.

    Matches only the fixed control string (via prefix), and its result is
    surfaced as an entry kind - the text itself is never returned or stored.
    """
    return _leading_text_starts_with(content, (_INTERRUPT_MARKER,))


def _is_local_command_output(content: object) -> bool:
    """Return True if a user entry is the captured output of a local command.

    Newer Claude Code versions record a slash or ``!`` command's execution as an
    ordinary ``user`` entry wrapping its captured output, instead of (or besides)
    the ``system``/``local_command`` entry ``_parse`` already knows.  On disk that
    is indistinguishable from a fresh prompt, yet it means the opposite: the
    command ran outside the model, so no reply is owed.  Matched only to the
    fixed wrapper prefix and surfaced as an entry kind; the output is never
    returned or stored.
    """
    return _leading_text_starts_with(content, _LOCAL_COMMAND_OUTPUT_MARKERS)


def _parse(lines: list[str], full: bool = False) -> TranscriptState:
    """Extract control-metadata from transcript lines.

    Only structural keys are read; no conversation content is ever accessed.
    *full* leaves the call the session runs or waits on and its last reply
    uncut (see :func:`full_texts`); the snapshot's parse cuts them to a
    display length.
    """
    resolved_tool_ids: set[str] = set()
    # The tool calls of the newest response, in reply order: (id, name, block,
    # time).  Parallel calls share one response id, written one entry per block.
    batch: list[tuple[str | None, Any, dict, float | None]] = []
    batch_message_id: object = None
    last_tool_name: str | None = None
    last_stop_reason: str | None = None
    last_timestamp: str | None = None
    # When the newest request was sent: the user entry (prompt or tool result) a reply answers.
    request_at: str | None = None
    last_entry_kind: str | None = None
    api_error_kind: str | None = None
    api_error_status: int | None = None
    api_error_detail: str | None = None
    api_refusal_category: str | None = None
    api_refusal_explanation: str | None = None
    model: str | None = None
    cli_version: str | None = None
    cli_entrypoint: str | None = None
    rate_limit_type: str | None = None
    rate_limit_resets_at: float | None = None
    api_retry: ApiRetry | None = None
    wakeup_at: float | None = None
    turn_end_signal: str | None = None
    turn_origin: str | None = None
    any_parsed: bool = False
    last_tool_block: dict | None = None
    last_tool_at: float | None = None
    last_reply: str | None = None
    mentions: tuple[str, ...] = ()
    details = _TailDetails()

    for line in lines:
        entry = _load(line)
        if entry is None:
            continue

        # A valid entry parsed - even if it is skipped for state below (sidechain
        # or isMeta). This marks the tail as readable so escalation can stop.
        any_parsed = True

        # Sidechain entries belong to embedded subagent conversations; their
        # turns and tool calls must not drive the main conversation's state.
        if entry.get('isSidechain') is True:
            continue

        entry_type = entry.get('type')
        message = entry.get('message')
        content = message.get('content') if isinstance(message, dict) else None

        # A prompt opens a new turn, and whatever the previous turn ended on is
        # over with it.  Read ahead of the isMeta skip below: Claude Code injects
        # a peer's message and a loop's wakeup as meta entries, and both open a
        # turn all the same.
        if entry_type == 'user' and not _carries_tool_result(content):
            turn_origin = _turn_origin(entry)
            turn_end_signal = None
            batch = []
            batch_message_id = None

        # Notices Claude Code injects into the conversation (the local-command
        # "DO NOT respond" caveat, continuation summaries, ...) carry isMeta.
        # They are not conversational turns, so - like sidechain entries - they
        # must never be read as a prompt the model owes a response to.  A peer's
        # message and a loop's wakeup are injected the same way but are exactly
        # such a prompt, read below like a typed one.
        if entry.get('isMeta') is True and not _opens_injected_turn(entry, content):
            continue

        # Claude Code also appends bookkeeping entries - queue operations,
        # file-history snapshots and deltas, the generated title - which say
        # nothing about the conversation having moved.  Letting one of those set
        # the age is the very mistake ``_activity_age`` avoids by preferring the
        # entry timestamp over the file mtime, merely arriving as an appended
        # line instead of an in-place rewrite.
        timestamp = entry.get('timestamp')
        if isinstance(timestamp, str) and entry_type in _TURN_ENTRY_TYPES:
            last_timestamp = timestamp

        # The Claude Code version is stamped on every entry, not just assistant
        # turns, so the newest one of any kind is the version currently in use -
        # the counterpart of the model below, which only an assistant turn can
        # report.
        entry_version = entry.get('version')
        if isinstance(entry_version, str) and entry_version:
            cli_version = entry_version
        # Likewise the app that wrote it, as a token only.
        entry_entrypoint = entry.get('entrypoint')
        if isinstance(entry_entrypoint, str) and _ENTRYPOINT_PATTERN.fullmatch(entry_entrypoint):
            cli_entrypoint = entry_entrypoint

        details.absorb_entry(entry_type, entry)

        if entry_type == 'assistant' and isinstance(message, dict):
            if entry.get('isApiErrorMessage') is True:
                # A locally-generated error turn (a usage/session limit, an
                # overload, or a server error). The turn stopped and nothing is
                # running, so it is its own kind - never the pending assistant
                # turn that a non-end_turn stop_reason would otherwise imply and
                # read as "working". The structural error fields are read, plus
                # the bounded first line of the CLI's own error message (see
                # _api_error_detail) - which is the only entry type whose text is
                # read here at all.
                last_entry_kind = 'api_error'
                last_stop_reason = message.get('stop_reason')
                api_error_kind = _api_error_kind(entry)
                api_error_status = _api_error_status(entry)
                api_error_detail = _api_error_detail(content)
                api_refusal_category, api_refusal_explanation = _api_refusal(message)
                rate_limit_type, rate_limit_resets_at = _rate_limit_reset(entry)
                # The retries ran out: the request is no longer being retried.
                api_retry = None
            else:
                last_entry_kind = 'assistant'
                # A real turn superseded any earlier API error, so the error
                # fields (set only in the api_error branch) must not linger -
                # they describe the trailing entry alone.  The same holds for a
                # retry: the request went through.
                api_error_kind = None
                api_error_status = None
                api_error_detail = None
                api_refusal_category = api_refusal_explanation = None
                rate_limit_type = rate_limit_resets_at = None
                api_retry = None
                last_stop_reason = message.get('stop_reason')
                entry_model = message.get('model')
                # Keep the last *real* model for the column; the synthetic sentinel
                # (locally-generated turns) is not a model and must not be displayed.
                if isinstance(entry_model, str) and entry_model and entry_model != _SYNTHETIC_MODEL:
                    model = entry_model
                details.absorb_reply(entry, message, request_at)
                reply = _reply_text(content, full)
                if reply:
                    last_reply = reply
                    mentions = _session_links(content)
                message_id = message.get('id')
                if message_id is None or message_id != batch_message_id:
                    batch = []
                    batch_message_id = message_id
                if isinstance(content, list):
                    for block in content:
                        if isinstance(block, dict) and block.get('type') == 'tool_use':
                            batch.append((_text(block.get('id')), block.get('name'), block, _timestamp_epoch(timestamp)))
                            last_tool_name = block.get('name')
                            last_tool_block = block
                            last_tool_at = _timestamp_epoch(timestamp)
                            # Only the wrap-up call says how the turn ended, so any
                            # other call after it means the turn went on.
                            turn_end_signal = _wrap_up_signal(block)
                            if last_tool_name == _WAKEUP_TOOL:
                                wakeup_at = _wakeup_at(block, timestamp)
                            elif last_tool_name == _PLAN_TOOL:
                                details.absorb_plan_call(block.get('input'))

        elif entry_type == 'user':
            if isinstance(timestamp, str):
                request_at = timestamp
            # A user entry is a fresh prompt, a tool_result answering a request,
            # the fixed marker Claude Code writes when the user interrupts a
            # running turn, or a local command's captured output.  Both markers
            # are plain user turns on disk but mean the opposite of a fresh
            # prompt - control is back with the user, or the command already ran
            # outside the model - so each is tracked as its own kind.
            is_interrupt = _is_interrupt_marker(content)
            is_local_command = not is_interrupt and _is_local_command_output(content)
            if is_interrupt:
                last_entry_kind = 'user_interrupt'
            elif is_local_command:
                last_entry_kind = 'local_command'
            else:
                last_entry_kind = 'user_text'
            api_error_kind = None
            api_error_status = None
            api_error_detail = None
            api_refusal_category = api_refusal_explanation = None
            rate_limit_type = rate_limit_resets_at = None
            api_retry = None
            if isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and block.get('type') == 'tool_result':
                        # Still record the resolved id so a pending tool is
                        # cleared, but never let a tool_result downgrade either
                        # marker: the whole turn was stopped, or the entry is a
                        # command's own record, so the marker wins (matching the
                        # documented precedence).
                        if not is_interrupt and not is_local_command:
                            last_entry_kind = 'tool_result'
                        tool_use_id = _text(block.get('tool_use_id'))
                        if tool_use_id:
                            resolved_tool_ids.add(tool_use_id)

        elif entry_type == 'system' and entry.get('subtype') == 'local_command':
            # A local command (a slash or `!` command) executed. It runs outside
            # the model - Claude Code even writes a caveat telling the model not
            # to respond - so no reply is owed. Recorded as its own kind so the
            # trailing command entries are not misread as a pending prompt.
            # Claude Code writes this record for some commands and the wrapped
            # user entry above for others (`/compact` produces only the latter),
            # so both shapes have to yield the same kind.
            last_entry_kind = 'local_command'
            api_error_kind = None
            api_error_status = None
            api_error_detail = None
            api_refusal_category = api_refusal_explanation = None
            rate_limit_type = rate_limit_resets_at = None
            api_retry = None

        elif entry_type == 'system' and entry.get('subtype') == 'api_error':
            # A request failed and the CLI is retrying it.  The turn is still
            # running - nothing about the entry kind changes - but the session is
            # waiting on the network rather than thinking, which the label can say.
            api_retry = _api_retry(entry)

    # Pending is any call of the newest response without its result - not only
    # its last: of two parallel calls the allowed one answers while the other
    # waits on a permission dialog.  The call named is the first unanswered one
    # after the newest answered sibling (the one running or prompting in a
    # serial batch), else the first unanswered one.
    unanswered = [index for index, call in enumerate(batch) if call[0] is not None and call[0] not in resolved_tool_ids]
    pending_tool = bool(unanswered)
    if pending_tool:
        answered = [index for index, call in enumerate(batch) if call[0] in resolved_tool_ids]
        after = [index for index in unanswered if not answered or index > answered[-1]]
        _, last_tool_name, last_tool_block, last_tool_at = batch[(after or unanswered)[0]]
    current_tool = _tool_call(last_tool_block, full) if pending_tool and last_tool_block is not None else None

    return TranscriptState(
        has_transcript=True,
        last_stop_reason=last_stop_reason,
        pending_tool=pending_tool,
        last_tool_name=last_tool_name,
        last_timestamp=last_timestamp,
        last_entry_kind=last_entry_kind,
        any_parsed=any_parsed,
        api_error_kind=api_error_kind,
        api_error_status=api_error_status,
        api_error_detail=api_error_detail,
        api_refusal_category=api_refusal_category,
        api_refusal_explanation=api_refusal_explanation,
        rate_limit_type=rate_limit_type,
        rate_limit_resets_at=rate_limit_resets_at,
        api_retry=api_retry,
        wakeup_at=wakeup_at,
        turn_end_signal=turn_end_signal,
        turn_origin=turn_origin,
        model=model,
        cli_version=cli_version,
        cli_entrypoint=cli_entrypoint,
        current_tool=current_tool,
        current_tool_at=last_tool_at if current_tool is not None else None,
        last_reply=last_reply,
        mentions=mentions,
        **details.state_fields(),
    )


@dataclass
class _TailDetails:
    """The display details :func:`_parse` collects beside the status, over the main conversation's entries in the tail.

    Each is the newest value Claude Code wrote, or a count over the window -
    nothing here feeds the status.  Values are control fields and numbers;
    of the hooks, the plan and the queue only names, statuses and operations
    are read, never a hook's output, a step's text or a queued prompt.
    """

    git_branch: str | None = None
    effort: str | None = None
    speed: str | None = None
    context_tokens: int | None = None
    context_model: str | None = None
    cache_ttl_seconds: int | None = None
    cache_touched_at: float | None = None
    budget_used: float | None = None
    budget_total: float | None = None
    queued: int = 0
    plan_statuses: list[str] = field(default_factory=list)
    plan_texts: list[str] = field(default_factory=list)
    plan_current: int | None = None
    hook_error_counts: dict[tuple[str, int | None], int] = field(default_factory=dict)
    hook_error_messages: dict[tuple[str, int | None], str] = field(default_factory=dict)
    artifact_count: int | None = None
    pull_requests: dict[tuple[str, int], str | None] = field(default_factory=dict)

    def absorb_entry(self, entry_type: object, entry: dict) -> None:
        """Fold the branch stamped on any entry, and the bookkeeping entries that carry a detail."""
        branch = entry.get('gitBranch')
        if isinstance(branch, str) and branch:
            self.git_branch = _clip(branch, _NAME_MAX_CHARS)

        if entry_type == 'attachment':
            self._absorb_attachment(entry.get('attachment'))
        elif entry_type == 'queue-operation':
            # A dequeue or removal of a prompt queued before the window is
            # ignored rather than counted below zero.
            operation = entry.get('operation')
            if operation == 'enqueue':
                self.queued += 1
            elif operation in ('dequeue', 'remove'):
                self.queued = max(0, self.queued - 1)
        elif entry_type == 'pr-link':
            self._absorb_pull_request(entry)
        elif entry_type == 'frame-link':
            count = entry.get('artifactCount')
            if _is_count(count):
                self.artifact_count = count

    def absorb_reply(self, entry: dict, message: dict, request_at: str | None = None) -> None:
        """Fold a real (not error, not synthetic) assistant reply: its effort, speed, and context size."""
        effort = entry.get('effort')
        if isinstance(effort, str) and _LABEL_TOKEN_PATTERN.match(effort):
            self.effort = effort

        usage = message.get('usage')
        model = message.get('model')
        if not isinstance(usage, dict) or not isinstance(model, str) or not model or model == _SYNTHETIC_MODEL:
            return

        speed = usage.get('speed')
        if isinstance(speed, str) and _LABEL_TOKEN_PATTERN.match(speed):
            self.speed = speed

        # What the request sent is what the context held: fresh input plus the
        # cached prefix, read or written.
        context = 0
        for key in ('input_tokens', 'cache_read_input_tokens', 'cache_creation_input_tokens'):
            value = usage.get(key)
            if _is_count(value):
                context += value
        if context > 0:
            self.context_tokens = context
            self.context_model = model

        # A reply that only read the cache says nothing about its lifetime, so the
        # one an earlier write set stands; reading it still restarts the clock.
        ttl = _cache_ttl(usage.get('cache_creation'))
        if ttl is not None:
            self.cache_ttl_seconds = ttl
        cached = (usage.get('cache_read_input_tokens'), usage.get('cache_creation_input_tokens'))
        # The API refreshes the entry when it processes the request, so the clock
        # starts at the request the reply answers (*request_at*); the reply's own
        # time, written as it ends, is late by however long it streamed.
        touched = _timestamp_epoch(entry.get('timestamp'))
        requested = _timestamp_epoch(request_at)
        if touched is not None and requested is not None and requested <= touched:
            touched = requested
        if touched is not None and any(_is_count(value) and value > 0 for value in cached):
            self.cache_touched_at = touched

    def absorb_plan_call(self, tool_input: object) -> None:
        """Apply one call of Claude Desktop's progress tool to the plan (see _PLAN_TOOL)."""
        if not isinstance(tool_input, dict):
            return

        items = tool_input.get('items')
        if isinstance(items, list):
            steps = [item for item in items if isinstance(item, dict)]
            self.plan_statuses = [_plan_status(item) for item in steps]
            self.plan_texts = [_clip(item.get('content'), _PLAN_ITEM_MAX_CHARS) if isinstance(item.get('content'), str) else '' for item in steps]
            self.plan_current = _index_of(self.plan_statuses, _PLAN_IN_PROGRESS)
            return

        statuses = self.plan_statuses
        if tool_input.get('advance') is True:
            current = _index_of(statuses, _PLAN_IN_PROGRESS)
            if current is not None:
                statuses[current] = _PLAN_COMPLETED
            following = _index_of(statuses, _PLAN_PENDING, 0 if current is None else current + 1)
            if following is not None:
                statuses[following] = _PLAN_IN_PROGRESS
            self.plan_current = following
            return

        done = tool_input.get('done')
        for number in done if isinstance(done, list) else ():
            if _is_count(number) and 1 <= number <= len(statuses):
                statuses[number - 1] = _PLAN_COMPLETED
        start = tool_input.get('start')
        if _is_count(start) and 1 <= start <= len(statuses):
            statuses[start - 1] = _PLAN_IN_PROGRESS
            self.plan_current = start - 1
        elif self.plan_current is not None and statuses[self.plan_current] == _PLAN_COMPLETED:
            self.plan_current = None

    def state_fields(self) -> dict[str, object]:
        """Return these details under their :class:`TranscriptState` field names."""
        unfinished = self.plan_current is not None and any(status != _PLAN_COMPLETED for status in self.plan_statuses)
        hook_errors = sorted(self.hook_error_counts.items(), key=lambda item: -item[1])[:_MAX_HOOK_ERRORS]
        pull_requests = list(self.pull_requests.items())[-_MAX_PR_LINKS:]
        cache_known = self.cache_ttl_seconds is not None and self.cache_touched_at is not None

        return {
            'git_branch': self.git_branch,
            'effort': self.effort,
            'speed': self.speed,
            'context_tokens': self.context_tokens,
            'context_model': self.context_model,
            'cache_ttl_seconds': self.cache_ttl_seconds if cache_known else None,
            'cache_expires_at': self.cache_touched_at + self.cache_ttl_seconds if cache_known else None,
            'budget_used': self.budget_used,
            'budget_total': self.budget_total,
            'queued': self.queued,
            'plan_step': self.plan_current + 1 if unfinished else None,
            'plan_total': len(self.plan_statuses) if unfinished else 0,
            'hook_errors': tuple(
                HookError(hook, code, count, self.hook_error_messages.get((hook, code), '')) for (hook, code), count in hook_errors
            ),
            'plan_items': tuple(PlanItem(text, status) for text, status in zip(self.plan_texts, self.plan_statuses)),
            'artifact_count': self.artifact_count,
            'pr_links': tuple(PullRequest(repository, number, url) for (repository, number), url in reversed(pull_requests)),
        }

    def _absorb_attachment(self, attachment: object) -> None:
        """Fold a budget notice or a failed-hook notice; every other attachment, and their text, stay unread."""
        if not isinstance(attachment, dict):
            return

        kind = attachment.get('type')
        if kind == 'budget_usd':
            used = attachment.get('used')
            total = attachment.get('total')
            if _is_amount(used) and _is_amount(total) and total > 0:
                self.budget_used = float(used)
                self.budget_total = float(total)
        elif kind == 'hook_non_blocking_error':
            # Which hook failed, with which exit code, and the first line it
            # wrote to stderr - the reason a fix starts from.
            hook = attachment.get('hookName')
            code = attachment.get('exitCode')
            if isinstance(hook, str) and hook:
                key = (_clip(hook, _NAME_MAX_CHARS), code if _is_count(code) else None)
                self.hook_error_counts[key] = self.hook_error_counts.get(key, 0) + 1
                message = _hook_message(attachment.get('stderr'))
                if message:
                    self.hook_error_messages[key] = _clip(message, _HOOK_MESSAGE_MAX_CHARS)

    def _absorb_pull_request(self, entry: dict) -> None:
        """Fold a ``pr-link`` entry; one pull request linked again moves to the newest position."""
        repository = entry.get('prRepository')
        number = entry.get('prNumber')
        if not isinstance(repository, str) or not repository or not _is_count(number) or number <= 0:
            return

        # Passed on as recorded and judged by the UI, which alone decides whether
        # an address is safe to link (logic.pullRequestUrl).
        url = entry.get('prUrl')
        if not isinstance(url, str) or not url or len(url) > _PR_URL_MAX_CHARS:
            url = None
        key = (_clip(repository, _NAME_MAX_CHARS), number)
        self.pull_requests.pop(key, None)
        self.pull_requests[key] = url


def _plan_status(item: dict) -> str:
    """Return a plan item's status, reading anything unexpected as still pending."""
    status = item.get('status')
    return status if status in (_PLAN_COMPLETED, _PLAN_IN_PROGRESS) else _PLAN_PENDING


def _index_of(statuses: list[str], wanted: str, start: int = 0) -> int | None:
    """Return the index of the first *wanted* status at or after *start*, or None."""
    for index in range(start, len(statuses)):
        if statuses[index] == wanted:
            return index

    return None


def _is_count(value: object) -> bool:
    """Return True for a non-negative integer that is not a bool."""
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


# The prompt cache's two lifetimes, keyed by the field of `usage.cache_creation`
# that counts the tokens written with each.
_CACHE_TTL_SECONDS = {'ephemeral_5m_input_tokens': 300, 'ephemeral_1h_input_tokens': 3600}


def _cache_ttl(creation: object) -> int | None:
    """Return the lifetime of the cache a reply wrote, or None when it wrote nothing.

    A reply can write with both lifetimes at once; the one that wrote more
    tokens holds most of the context, so it decides.
    """
    if not isinstance(creation, dict):
        return None

    best_ttl = None
    best_tokens = 0
    for key, ttl in _CACHE_TTL_SECONDS.items():
        tokens = creation.get(key)
        if _is_count(tokens) and tokens > best_tokens:
            best_ttl, best_tokens = ttl, tokens

    return best_ttl


def _is_amount(value: object) -> bool:
    """Return True for a finite, non-negative number that is not a bool."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False

    return value >= 0 and value != float('inf')


def _api_error_kind(entry: dict) -> str | None:
    """Return an API-error entry's error token, or None if it carries none.

    The token is Claude Code's own short name for the failure (``rate_limit``,
    ``server_error``, ``invalid_request``, ``authentication_failed``, ...).  It
    is passed through verbatim - what it means for the label is decided in the
    UI, like every other classification.
    """
    kind = entry.get('error')
    if isinstance(kind, str) and kind:
        return kind

    return None


def _api_error_status(entry: dict) -> int | None:
    """Return an API-error entry's HTTP status, or None if it carries none.

    A failure that never reached the API (a lost connection) has no status at
    all, and the field has been seen both as a number and as a string, so both
    readings are accepted and anything else degrades to None.
    """
    status = entry.get('apiErrorStatus')
    if isinstance(status, bool):
        return None
    if isinstance(status, int):
        return status
    if isinstance(status, str) and status.strip().isdigit():
        return int(status.strip())

    return None


def _api_error_detail(content: object) -> str | None:
    """Return the first line of an API-error turn's own message, truncated.

    This is a sanctioned, bounded read of message text, and the only one the
    status needs: the wording carries what the structural fields cannot - which
    limit was hit and when it resets, or which of the invalid-request cases
    applied - and Claude Code generates the line itself, so it is CLI text
    rather than conversation.  Only the first text block's first non-empty line
    is read, clipped to ``_ERROR_DETAIL_MAX_CHARS``, and it is passed through
    verbatim: the label above it comes from the structural fields, so this line
    is never parsed for meaning.  Called for an ``isApiErrorMessage`` entry
    alone; no other entry type's text is read here.
    """
    text = None
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and block.get('type') == 'text':
                text = block.get('text')
                break

    if not isinstance(text, str):
        return None

    for line in text.splitlines():
        stripped = line.strip()
        if stripped:
            return _clip(stripped, _ERROR_DETAIL_MAX_CHARS)

    return None


def _api_refusal(message: dict) -> tuple[str | None, str | None]:
    """Return the policy category and explanation of a refused API-error turn.

    When the model's safeguards refuse a request, Claude Code ends the turn with
    an ``isApiErrorMessage`` entry whose ``message.stop_details`` carries the
    API's own verdict: ``type: refusal``, the ``category`` of the policy that
    applied and a one-sentence ``explanation``.  Only these two fields are read,
    the category only when it looks like a token and the explanation as its
    first non-empty line, clipped to ``_REFUSAL_EXPLANATION_MAX_CHARS``.  Any
    other error - or a refusal without them - yields ``(None, None)``.
    """
    details = message.get('stop_details')
    if not isinstance(details, _JSON_OBJECT) or details.get('type') != 'refusal':
        return None, None

    category = details.get('category')
    if not isinstance(category, str) or not _REFUSAL_CATEGORY_PATTERN.fullmatch(category):
        category = None

    explanation = None
    text = details.get('explanation')
    if isinstance(text, str):
        for line in text.splitlines():
            stripped = line.strip()
            if stripped:
                explanation = _clip(stripped, _REFUSAL_EXPLANATION_MAX_CHARS)
                break

    return category, explanation


def _clip(text: str, limit: int) -> str:
    """Return *text* cut to *limit* characters, ending in an ellipsis when it had to be cut."""
    if len(text) <= limit:
        return text

    return text[:limit - 1] + '…'


def _carries_tool_result(content: object) -> bool:
    """Return True if a user entry's content answers a tool call rather than opening a turn."""
    if not isinstance(content, list):
        return False

    return any(isinstance(block, _JSON_OBJECT) and block.get('type') == 'tool_result' for block in content)


def _opens_injected_turn(entry: Any, content: object) -> bool:
    """Whether a meta user entry is a prompt the model owes a reply to: a peer's message or a loop's wakeup.

    Claude Code injects both as ``isMeta`` entries, like the notices that are
    no turn at all (the local-command caveat, a continuation summary), and tells
    them apart only by their origin label - ``origin.kind``, or the older
    ``turnOrigin`` - never by the text around it.
    """
    if entry.get('type') != 'user' or _carries_tool_result(content):
        return False
    origin = entry.get('origin')
    kind = origin.get('kind') if isinstance(origin, _JSON_OBJECT) else None
    if not isinstance(kind, str):
        kind = entry.get('turnOrigin')

    return kind in _INJECTED_TURN_ORIGINS


def _text(value: object) -> str | None:
    """*value* when it is a string, else None - a tool name or id looked up in a dict or a set must be hashable."""
    return value if isinstance(value, str) else None


def _turn_origin(entry: dict) -> str | None:
    """Return what opened the turn a prompt entry starts, or None when the entry does not say.

    Only the entry's own origin label is read - ``origin.kind``, or the older
    ``turnOrigin`` - never the ``origin`` payload around it, which for a message
    from another session carries that message's text.
    """
    origin = entry.get('origin')
    kind = origin.get('kind') if isinstance(origin, dict) else None
    if not isinstance(kind, str):
        kind = entry.get('turnOrigin')

    return _TURN_ORIGINS.get(kind) if isinstance(kind, str) else None


def _wrap_up_signal(block: dict) -> str | None:
    """Return how a Claude Desktop wrap-up call ends the turn (``blocked``/``ask``), or None.

    Any other tool call returns None, so a later call clears an earlier signal.
    Both inputs are read as flags only: whether ``blocked`` is set, and whether
    an ``ask`` was given at all - never what it asks.
    """
    if block.get('name') != _WRAP_UP_TOOL:
        return None

    tool_input = block.get('input')
    if not isinstance(tool_input, dict):
        return None
    if tool_input.get('blocked') is True:
        return 'blocked'
    ask = tool_input.get('ask')
    if isinstance(ask, str) and ask.strip():
        return 'ask'

    return None


def _wakeup_at(block: dict, timestamp: object) -> float | None:
    """Return when a ``ScheduleWakeup`` call is due, in POSIX seconds, or None.

    A call that stops the loop, or one whose delay or timestamp does not read
    as a number, schedules nothing.  Only ``stop`` and ``delaySeconds`` are read.
    """
    tool_input = block.get('input')
    if not isinstance(tool_input, dict) or tool_input.get('stop') is True:
        return None

    delay = tool_input.get('delaySeconds')
    scheduled = _timestamp_epoch(timestamp) if isinstance(timestamp, str) else None
    if isinstance(delay, bool) or not isinstance(delay, (int, float)) or delay <= 0 or scheduled is None:
        return None

    return scheduled + float(delay)


def _api_retry(entry: dict) -> ApiRetry | None:
    """Return the retry a ``system``/``api_error`` entry records, or None if it does not read as one.

    The attempt counters and the offline flag are structural; the one text read
    is the CLI's own short ``formatted`` summary of the failure, first line only
    and clipped - the same kind of line as ``_api_error_detail``.
    """
    attempt = entry.get('retryAttempt')
    max_attempts = entry.get('maxRetries')
    for value in (attempt, max_attempts):
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            return None

    error = entry.get('error')
    error = error if isinstance(error, dict) else {}
    formatted = error.get('formatted')
    detail = None
    if isinstance(formatted, str):
        lines = [line.strip() for line in formatted.splitlines() if line.strip()]
        detail = _clip(lines[0], _RETRY_DETAIL_MAX_CHARS) if lines else None

    return ApiRetry(attempt=attempt, max_attempts=max_attempts, offline=error.get('isNetworkDown') is True, detail=detail)


def _rate_limit_reset(entry: dict) -> tuple[str | None, float | None]:
    """Return which usage limit an API-error entry hit and when it resets, from its ``quotaLimits``.

    Either value degrades to None on its own: a limit with no readable reset
    still names itself, and a reset with no limit type is still a reset.
    """
    limits = entry.get('quotaLimits')
    if not isinstance(limits, dict):
        return None, None

    limit_type = limits.get('rateLimitType')
    resets_at = limits.get('resetsAt')
    if isinstance(resets_at, bool) or not isinstance(resets_at, (int, float)) or resets_at <= 0:
        resets_at = None

    return (limit_type if isinstance(limit_type, str) and limit_type else None), (float(resets_at) if resets_at is not None else None)


def _scan_appended(path: Path, fresh: Callable[[], _ScanState] = _ScanState) -> _ScanResult:
    """Return the incremental scan's accumulated result for *path*.

    The first call reads the whole file; subsequent calls parse only newly
    appended bytes.  Tracks summed usage (overall and per model - subagents
    often run on a cheaper model, so a valid cost needs the split), the ordered
    model-switch and CLI-version timelines of the main conversation, the display
    title, and the latest permission mode.  *fresh* makes the state a scan
    starts from (see :func:`usage_scan`).
    """
    # Normalize case so two registry cwds that differ only in case (they resolve
    # to the same case-insensitive file) share one cache entry instead of each
    # paying a full-file scan.
    cache_key = os.path.normcase(str(path))

    with _scan_lock:
        state = _scan_cache.get(cache_key) or fresh()

        try:
            size = path.stat().st_size
        except OSError:
            return _scan_result(state)

        if size < state.consumed:
            state = fresh()

        result = state

        if size > state.consumed:
            # A failed read leaves a cached state consistent (see _absorb_file);
            # a fresh one is simply not stored, so nothing is counted twice.
            try:
                trailing = _absorb_file(path, state, size)
            except OSError:
                return _scan_result(state)

            # The trailing bytes may be a line still being written (or a file
            # without a trailing newline): reflect them in the result, but keep
            # them out of the cache so they are re-read - never double-counted -
            # on the next poll.
            _scan_cache[cache_key] = state

            # Only an actual partial line needs the throwaway copy. A transcript
            # normally ends on a newline, leaving nothing trailing - and reporting
            # off the cached state directly is what lets its memoized timelines
            # survive this poll, instead of being built on a copy that is
            # discarded and rebuilt on the next one.
            if trailing:
                result = state.copy()
                _absorb_line(trailing, result)

        return _scan_result(result)


def _absorb_file(path: Path, state: _ScanState, end: int, before_chunk: Callable[[], None] | None = None) -> bytes:
    """Fold the complete lines of *path* between ``state.consumed`` and *end* into *state*.

    Read in bounded chunks, so a transcript of hundreds of megabytes is never
    held in memory whole.  ``state.consumed`` advances after every chunk to the
    end of the last complete line folded in, so a read that fails midway leaves
    it describing exactly what *state* holds.  Returns the partial line left
    over at *end*, which is not folded in.  Raises ``OSError`` if the file
    cannot be read.

    *before_chunk*, when given, runs before every chunk is read - the point at
    which a background scan gives way (see
    :func:`~agent_monitor_for_claude.background_scans.pause_background_scans`).
    """
    remainder = b''
    with path.open('rb') as handle:
        position = handle.seek(state.consumed)
        while position < end:
            if before_chunk is not None:
                before_chunk()
            chunk = handle.read(min(_SCAN_CHUNK_BYTES, end - position))
            if not chunk:
                break
            position += len(chunk)

            lines = (remainder + chunk).split(b'\n')
            remainder = lines.pop()
            for raw_line in lines:
                # One line the scan cannot digest is skipped like a malformed
                # one: raising here failed the file, and a first scan that fails
                # is queued again by the next poll - forever, on the same line.
                try:
                    _absorb_line(raw_line, state)
                except Exception:  # noqa: BLE001  # last-resort isolation per line
                    continue
            state.consumed = position - len(remainder)

    return remainder


def _scan_or_defer(path: Path, fresh: Callable[[], _ScanState] = _ScanState) -> _ScanResult | None:
    """Return :func:`_scan_appended`'s result for *path*, or None while its first full scan runs in the background.

    Only the *first* scan of a large transcript is deferred; it is what costs
    seconds, and every later one parses just the appended bytes.  A snapshot
    that met the scan synchronously would keep the whole window on its loading
    skeleton until the largest transcript had been read - the deferred one
    instead lets it show every session at once and fill in the rest when the
    scan has stored its result.  The queue and its thread live in
    :mod:`~agent_monitor_for_claude.background_scans`; :func:`_first_scan` is
    the scan it runs.
    """
    cache_key = os.path.normcase(str(path))
    with _scan_lock:
        scanned = cache_key in _scan_cache

    if not scanned:
        try:
            size = path.stat().st_size
        except OSError:
            size = 0
        if size > _SYNC_SCAN_BYTES:
            queue_scan(cache_key, path, size, partial(_first_scan, fresh=fresh), _modified(path))
            return None

    return _scan_appended(path, fresh)


def prioritize_session(root: SessionRoot, session_id: str, cwd: str) -> int:
    """Move the queued first scans of one session - its transcript and its subagents' - to the front.

    Called when the session is selected, so its cost and details are the next
    thing the background thread completes.  Returns how many scans were moved.
    """
    if not session_id or not cwd:
        return 0

    transcript_key = os.path.normcase(str(transcript_path(root, session_id, cwd)))
    # Its agents lie in folders named after it - the transcript's, and those of
    # the worktrees it switched into (see prune_scan_cache).
    keys = _ScanKeys()
    keys.add(transcript_key, os.path.normcase(session_id))

    return prioritize(lambda key: key in keys)


def edited_files(root: SessionRoot, session_id: str, cwd: str) -> tuple[str, ...]:
    """The paths the session's file-writing tool calls named, as its full scan collected them; empty before that scan."""
    if not session_id or not cwd:
        return ()

    cache_key = os.path.normcase(str(transcript_path(root, session_id, cwd)))
    with _scan_lock:
        state = _scan_cache.get(cache_key)
        return tuple(sorted(state.edited_files)) if state is not None else ()


def _modified(path: Path) -> float:
    """Return *path*'s modification time, or 0 when it cannot be read."""
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _first_scan(cache_key: str, path: Path, fresh: Callable[[], _ScanState] = _ScanState) -> bool:
    """Scan *path* in full and store the result under *cache_key*; return True if it was stored.

    The read runs outside ``_scan_lock`` - it can take seconds, and holding the
    lock would stall every snapshot behind it - which is safe because the state
    being filled is private until it is stored.  A key some other caller has
    filled in the meantime (a synchronous :func:`_scan_appended`) is left as it
    is: that state has already moved on from where this one would start.
    """
    with _scan_lock:
        if cache_key in _scan_cache:
            return False

    state = fresh()
    try:
        _absorb_file(path, state, path.stat().st_size, wait_for_readers)
    except OSError:
        return False

    with _scan_lock:
        if cache_key in _scan_cache:
            return False
        _scan_cache[cache_key] = state
        _pending_memo.pop(cache_key, None)

    return True


def _recent_title_and_mode(path: Path) -> tuple[str | None, str | None]:
    """Return the newest title and permission mode within the last ``_PENDING_LOOKBACK_BYTES`` of *path*.

    The stand-in for a first full scan still running in the background.  Both
    are last-wins fields of that scan, so the newest occurrence is its exact
    value whenever it lies inside the window, and each candidate line goes
    through ``_absorb_line`` on a throwaway state, so a value is accepted by the
    very rules the full scan applies.  What the window cannot see: a manual
    rename older than it, which leaves the generated title showing until the
    scan completes, and the first prompt - the window's oldest prompt is not the
    session's first - so a session named only by its prompt shows its short
    name until then.

    Asked on every poll until the scan lands, so the answer is remembered
    (``_pending_memo``): an unchanged file is not read again, and a grown one
    only from a little before where the last read ended - the fields are
    last-wins, so anything newer found there replaces what was remembered.
    """
    try:
        status = path.stat()
    except OSError:
        return None, None

    key = os.path.normcase(str(path))
    with _scan_lock:
        memo = _pending_memo.get(key)
    if memo is not None and (memo.size, memo.mtime_ns) == (status.st_size, status.st_mtime_ns):
        return memo.custom_title or memo.ai_title, memo.permission_mode

    grown = memo is not None and status.st_size > memo.size
    window = min(_PENDING_LOOKBACK_BYTES, status.st_size - memo.size + _PENDING_OVERLAP_BYTES) if grown else _PENDING_LOOKBACK_BYTES
    custom_title, ai_title, permission_mode = _newest_title_and_mode(path, window)
    if grown:
        custom_title = custom_title or memo.custom_title
        ai_title = ai_title or memo.ai_title
        permission_mode = permission_mode or memo.permission_mode

    with _scan_lock:
        _pending_memo[key] = _PendingMemo(status.st_size, status.st_mtime_ns, custom_title, ai_title, permission_mode)

    return custom_title or ai_title, permission_mode


@dataclass(frozen=True)
class _PendingMemo:
    """What :func:`_recent_title_and_mode` found in a transcript of this size and modification time."""

    size: int
    mtime_ns: int
    custom_title: str | None
    ai_title: str | None
    permission_mode: str | None


# Transcript cache key -> the stand-in's last answer; dropped when the full
# scan lands and with the scan cache (see prune_scan_cache).
_pending_memo: dict[str, _PendingMemo] = {}

# How far before the end of the last read a grown transcript is read again: a
# line still being written then was skipped, and is complete now.
_PENDING_OVERLAP_BYTES = 1024 * 1024


def _newest_title_and_mode(path: Path, window: int) -> tuple[str | None, str | None, str | None]:
    """Return the newest custom title, generated title and permission mode within the last *window* bytes of *path*."""
    custom_title: str | None = None
    ai_title: str | None = None
    permission_mode: str | None = None
    try:
        for raw_line in _lines_newest_first(path, window):
            if not (_PERMISSION_MODE_MARKER in raw_line or _AI_TITLE_MARKER in raw_line or _CUSTOM_TITLE_MARKER in raw_line):
                continue

            # A known first prompt keeps _absorb_line from parsing every user
            # entry in search of one, which this read has no use for.
            probe = _ScanState(first_prompt='')
            _absorb_line(raw_line, probe)
            custom_title = custom_title or probe.custom_title
            ai_title = ai_title or probe.ai_title
            permission_mode = permission_mode or probe.permission_mode
            # A rename outranks the generated title, so only finding one ends
            # the search for a title.
            if custom_title and permission_mode:
                break
    except OSError:
        pass

    return custom_title, ai_title, permission_mode


def _recent_worktree(path: Path) -> WorktreeState | None:
    """Return the worktree the newest ``worktree-state`` entry within the last ``_PENDING_LOOKBACK_BYTES`` of *path* names.

    The stand-in for a first full scan still running in the background.  The
    worktree is a last-wins field of that scan, so the newest entry that says
    anything is its exact value, and each candidate goes through
    ``_absorb_line`` on a throwaway state, so it is read by the scan's own
    rules.  None when the session left its worktree, or when no entry lies
    inside the window - a lookup the full scan settles once it has finished.
    """
    unset = WorktreeState(path='', branch=None, launch_cwds=())
    try:
        for raw_line in _lines_newest_first(path, _PENDING_LOOKBACK_BYTES):
            if _WORKTREE_STATE_MARKER not in raw_line:
                continue
            probe = _ScanState(first_prompt='')
            probe.worktree = unset
            _absorb_line(raw_line, probe)
            # An entry of an unexpected shape leaves the field as it was and
            # says nothing; an older one may.
            if probe.worktree is not unset:
                return probe.worktree
    except OSError:
        pass

    return None


def _lines_newest_first(path: Path, max_bytes: int) -> Iterator[bytes]:
    """Yield the lines of the last *max_bytes* of *path*, newest first, dropping a leading partial line."""
    with path.open('rb') as handle:
        position = handle.seek(0, os.SEEK_END)
        floor = max(0, position - max_bytes)
        partial = b''
        while position > floor:
            start = max(floor, position - _LOOKBACK_CHUNK_BYTES)
            handle.seek(start)
            lines = (handle.read(position - start) + partial).split(b'\n')
            position = start
            # The first piece may continue in the chunk before this one.
            partial = lines.pop(0)
            yield from reversed(lines)

        if floor == 0:
            yield partial


def _scan_result(state: _ScanState) -> _ScanResult:
    """Snapshot a scan state into plain, JSON-serializable return values."""
    by_model = {model: dict(usage) for model, usage in state.by_model.items()}
    return _ScanResult(
        usage=dict(state.totals),
        usage_by_model=by_model,
        model_timeline=state.timeline(_MODEL_KEYS, state.model_events),
        cli_timeline=state.timeline(_CLI_KEYS, state.cli_events),
        title=state.title(),
        permission_mode=state.permission_mode,
        auto_denials_consecutive=state.auto_denials_consecutive,
        auto_denials_total=state.auto_denials_total,
        worktree=state.worktree,
        files_edited=len(state.edited_files),
        compactions=state.compactions,
        usage_by_skill=_copy_skill_usage(state.by_skill),
        web_searches=state.web_searches,
        artifacts=_artifact_list(state.artifacts),
        lines_added=state.lines_added,
        lines_removed=state.lines_removed,
        work_intervals=tuple(state.intervals),
        turn_open_since=state.turn_started_at,
        messages=tuple(state.messages),
        worktree_paths=tuple(state.worktree_paths),
        agent_launches=dict(state.agent_launches),
        started_at=state.started_at,
        tool_calls=state.tool_calls,
        sidechain_lines_added=state.sidechain_lines_added,
        sidechain_lines_removed=state.sidechain_lines_removed,
        tool_uses=_tool_use_tuples(state.tool_uses),
        background_tasks=tuple(state.background_tasks.values()),
    )


def _copy_skill_usage(by_skill: dict[str, dict[str, dict[str, int]]]) -> dict[str, dict[str, dict[str, int]]]:
    """Return a copy of per-skill, per-model usage that shares no dict with *by_skill*."""
    return {skill: {model: dict(usage) for model, usage in models.items()} for skill, models in by_skill.items()}


def _run_timeline(events: Sequence[tuple[str, ...]], keys: tuple[str, ...]) -> list[dict[str, str]]:
    """Sort ``(timestamp, *values)`` events by time and collapse runs of equal values.

    Transcript entries are not strictly ordered on disk, so the events are sorted
    by time first, then runs of the same values are collapsed to a single entry
    carrying the moment that run began.  The result is a chronological switch
    log: one entry per *run*, so a value used, left, and returned to appears more
    than once - and the final entry is the values in use, with the time they were
    last switched to.  A run ends when *any* of the values changes.

    Parameters
    ----------
    events : sequence of tuple of str
        Raw events in on-disk order, which is not necessarily chronological.
    keys : tuple of str
        Names the values are reported under in each resulting entry, in the
        order the events hold them.  An empty value is left out of its entry.
    """
    # Sort by parsed epoch, not the raw string: lexicographic order matches
    # chronological order only while every timestamp has an identical shape, but
    # a fractional-seconds value ('...07.500Z') sorts before a whole-second one
    # ('...07Z') though it is later, and an explicit offset mis-sorts against 'Z'.
    # The raw string is kept for display; it breaks ties for equal epochs.
    timeline: list[dict[str, str]] = []
    last_values: tuple[str, ...] | None = None
    for event in sorted(events, key=lambda event: (_timestamp_epoch(event[0]) or 0.0, event[0])):
        values = event[1:]
        if values == last_values:
            continue
        entry = {'time': event[0]}
        entry.update((key, value) for key, value in zip(keys, values) if value)
        timeline.append(entry)
        last_values = values

    return timeline


def _add_usage(totals: dict[str, int], key: str, value: object) -> None:
    """Add a positive integer usage *value* to ``totals[key]``, ignoring anything else."""
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        totals[key] += value


def _unclaimed_usage(message: dict[str, object], usage: dict[str, object], state: _ScanState) -> dict[str, object]:
    """Return the part of *usage* not yet summed for *message*'s API response, and record it as summed.

    Claude Code writes one API response as several transcript entries - one per
    content block (thinking, text, each tool call) - and every one of them
    repeats the response's ``usage``.  Summing each entry counted a session's
    tokens and cost about twice over.  The response's ``message.id`` ties the
    entries together: its first entry counts in full, a later one only by the
    output tokens it adds - an early entry can carry a mid-stream output count,
    while the input and cache figures are the same in every one.  An entry
    without a usable id cannot be matched to its siblings and counts on its own.
    """
    message_id = message.get('id')
    if not isinstance(message_id, str) or not message_id:
        return usage

    output = usage.get('output_tokens')
    if not isinstance(output, int) or isinstance(output, bool) or output < 0:
        output = 0

    counted = state.counted_output_by_message.get(message_id)
    if counted is None:
        state.counted_output_by_message[message_id] = output
        return usage

    if output <= counted:
        return {}

    state.counted_output_by_message[message_id] = output
    return {'output_tokens': output - counted}


def _absorb_line(raw_line: bytes, state: _ScanState) -> None:
    """Fold one transcript line into the scan state (usage, title, mode, denials)."""
    entry = _scan_entry(raw_line)
    if entry is None:
        return

    # A tool result that is not a denial means a tool ran, which ends the streak
    # (Claude Code resets the consecutive count on any allowed action).  A
    # sidechain's tool result resets the main streak too: that can only clear a
    # streak early, never invent one, and an unnoticed pause is the calmer failure.
    message = entry.get('message')
    main_line = entry.get('isSidechain') is not True
    if 'toolDenialKind' not in entry and _carries_tool_result(message.get('content') if isinstance(message, _JSON_OBJECT) else None):
        state.auto_denials_consecutive = 0

    # The permission mode is recorded in two shapes, and a session can write only
    # one of them: the CLI logs a switch as its own ``permission-mode`` entry,
    # while a VS Code session never writes that entry at all and instead stamps
    # the mode in force onto each ordinary entry.  Both say the same thing about
    # the same point in the file, so reading the field wherever it appears - last
    # one wins - covers either shape without a per-entrypoint rule.  Sidechain
    # turns are skipped like everywhere else: a subagent's entries do not report
    # the main conversation's mode.
    if main_line:
        permission_mode = entry.get('permissionMode')
        if isinstance(permission_mode, str) and permission_mode:
            state.permission_mode = permission_mode

    # A classifier block, read from the denial's own control field.  Sidechain
    # entries are skipped as everywhere else: a subagent's refusal is not the
    # main conversation's streak.  Every other denial kind - a rejection by the
    # user, a deny rule, a cancelled call - neither counts nor resets, matching
    # the documented rule that only an *allowed* action clears the streak.
    if entry.get('toolDenialKind') == _AUTO_MODE_DENIAL_KIND and main_line:
        state.auto_denials_consecutive += 1
        state.auto_denials_total += 1

    entry_type = entry.get('type')
    if state.started_at is None:
        state.started_at = _timestamp_epoch(entry.get('timestamp'))

    if entry_type == 'user':
        state.web_searches += _search_count(entry)
        _note_tool_failures(entry, state)
        if main_line:
            _note_user_entry(entry, state)
        else:
            added, removed = _edit_lines(entry)
            state.sidechain_lines_added += added
            state.sidechain_lines_removed += removed

    if entry_type == 'attachment' and main_line:
        _note_queued_message(entry, state)

    if entry_type == 'frame-link':
        _note_artifact(entry, state.artifacts)

    if entry_type == 'assistant':
        is_message = isinstance(message, _JSON_OBJECT)
        content = message.get('content') if is_message else None
        _note_edited_files(content, state.edited_files)
        state.tool_calls += _note_tool_uses(content, _timestamp_epoch(entry.get('timestamp')), state)
        if main_line and is_message:
            _note_assistant_entry(entry, message, state)
        usage = message.get('usage') if is_message else None
        if isinstance(usage, dict):
            usage = _unclaimed_usage(message, usage, state)
            # Sum into the overall totals always, and into a per-model bucket for
            # real models only. The synthetic sentinel (locally-generated turns,
            # zero usage) is not a real model - bucketing it would put an
            # unpriceable key in usage_by_model and wrongly drop the whole
            # session's cost to a plain token total.
            model = message.get('model')
            buckets = [state.totals]
            if model != _SYNTHETIC_MODEL:
                model_key = model if isinstance(model, str) and model else ''
                buckets.append(state.by_model.setdefault(model_key, {key: 0 for key in _USAGE_TOTAL_KEYS}))
                skill = entry.get('attributionSkill')
                if isinstance(skill, str) and _SKILL_NAME_PATTERN.fullmatch(skill):
                    skill_models = state.by_skill.setdefault(skill, {})
                    buckets.append(skill_models.setdefault(model_key, {key: 0 for key in _USAGE_TOTAL_KEYS}))

            for key in _USAGE_KEYS:
                value = usage.get(key)
                for bucket in buckets:
                    _add_usage(bucket, key, value)

            creation = usage.get('cache_creation')
            if isinstance(creation, dict):
                for nested_key, total_key in _CACHE_TTL_KEYS.items():
                    value = creation.get(nested_key)
                    for bucket in buckets:
                        _add_usage(bucket, total_key, value)

            # Record each assistant turn in the MAIN conversation as an event for
            # the two switch logs (see _MODEL_KEYS / _CLI_KEYS). Ordering is
            # resolved in _run_timeline, not here, because transcript entries are
            # not strictly ordered on disk. The model excludes the synthetic
            # sentinel; the version does not.
            timestamp = entry.get('timestamp')
            main_turn = main_line and isinstance(timestamp, str) and bool(timestamp)
            if main_turn and isinstance(model, str) and model and model != _SYNTHETIC_MODEL:
                state.model_events.append((timestamp, model))

            # Deliberately not gated on the synthetic sentinel like the model
            # above: that sentinel means "no real model", but a locally-generated
            # turn still comes from a real CLI version, so its version is valid
            # evidence.
            version = entry.get('version')
            if main_turn and isinstance(version, str) and version:
                # The writer goes in beside the version (see _CLI_KEYS); a
                # missing or mistyped entrypoint is stored as '' and left out
                # of the reported entry.
                entrypoint = entry.get('entrypoint')
                state.cli_events.append((timestamp, version, entrypoint if isinstance(entrypoint, str) else ''))

    elif entry_type == 'ai-title':
        value = entry.get('aiTitle')
        if isinstance(value, str) and value:
            state.ai_title = value

    elif entry_type == 'custom-title':
        value = entry.get('customTitle')
        if isinstance(value, str) and value:
            state.custom_title = value

    elif entry_type == _WORKTREE_STATE_TYPE:
        # An explicit null is the session leaving its worktree; a missing field or
        # a value of any other unexpected shape says nothing and leaves the
        # previous one.
        if 'worktreeSession' in entry and entry['worktreeSession'] is None:
            state.worktree = None
        else:
            worktree = _worktree_state(entry.get('worktreeSession'))
            if worktree is not None:
                state.worktree = worktree
                if worktree.path not in state.worktree_paths and len(state.worktree_paths) < _MAX_WORKTREE_PATHS:
                    state.worktree_paths.append(worktree.path)

    elif entry_type == 'system' and entry.get('subtype') == _COMPACT_BOUNDARY_SUBTYPE:
        if main_line:
            state.compactions += 1

    elif (entry_type == 'user' and state.first_prompt is None
            and main_line and entry.get('isMeta') is not True):
        # Skip injected isMeta entries (a continuation summary), mirroring _parse:
        # the machine digest must not become the title, and it is a wider read
        # than the title path intends.
        text, is_housekeeping = _prompt_display_parts(entry)
        if is_housekeeping:
            if state.first_command_prompt is None:
                state.first_command_prompt = text
        else:
            state.first_prompt = text


def _search_count(entry: dict) -> int:
    """Return how many web searches the tool result on *entry* made, or 0; nothing else of the result is read."""
    result = entry.get('toolUseResult')
    count = result.get('searchCount') if isinstance(result, _JSON_OBJECT) else None
    return count if _is_count(count) else 0


def _note_user_entry(entry: dict, state: _ScanState) -> None:
    """Fold a main-conversation user entry: a prompt opens a worked interval, an edit's result adds its lines, a peer's message is logged."""
    at = _timestamp_epoch(entry.get('timestamp'))
    message = entry.get('message')
    content = message.get('content') if isinstance(message, _JSON_OBJECT) else None

    added, removed = _edit_lines(entry)
    state.lines_added += added
    state.lines_removed += removed
    _note_agent_launch(entry, content, state)
    _note_task_result(entry, content, state)

    origin = entry.get('origin')
    _note_peer_message(origin, at, state)
    if _is_task_notification(origin):
        _note_task_notification(_prompt_text(content), at, state)

    if at is None or _carries_tool_result(content) or (entry.get('isMeta') is True and not _opens_injected_turn(entry, content)):
        return
    # A local command's output ends the turn like an interrupt: it ran outside
    # the model, so no reply is owed - its invocation must not stay a worked turn.
    if _is_interrupt_marker(content) or _is_local_command_output(content):
        _close_turn(state, at)
        return
    # A prompt while a turn runs (a queued one, a peer's message) continues it.
    if state.turn_started_at is None:
        state.turn_started_at = at


def _note_tool_uses(content: object, at: float | None, state: _ScanState) -> int:
    """Count a reply's tool calls by tool name (how often, when last), keep each call's tool by its id, and return how many it made."""
    uses = state.tool_uses
    count = 0
    for block in content if isinstance(content, list) else ():
        if not isinstance(block, _JSON_OBJECT) or block.get('type') != 'tool_use':
            continue
        count += 1
        name = block.get('name')
        if not isinstance(name, str) or not _TOOL_NAME_PATTERN.fullmatch(name):
            continue
        use = uses.get(name)
        if use is None:
            if len(uses) >= _MAX_TOOL_NAMES:
                continue
            use = uses[name] = [0, None, 0]
        use[0] += 1
        if at is not None and (use[1] is None or at > use[1]):
            use[1] = at
        if isinstance(block.get('id'), str):
            state.tool_names_by_id[block['id']] = name
            while len(state.tool_names_by_id) > _MAX_TOOL_IDS:
                state.tool_names_by_id.pop(next(iter(state.tool_names_by_id)))

    return count


def _note_tool_failures(entry: dict, state: _ScanState) -> None:
    """Count each failed tool result in a user entry against its tool; a rejected, denied or cut-off call is no failure."""
    message = entry.get('message')
    content = message.get('content') if isinstance(message, _JSON_OBJECT) else None
    for block in content if isinstance(content, list) else ():
        if not isinstance(block, _JSON_OBJECT) or block.get('type') != 'tool_result' or block.get('is_error') is not True:
            continue
        name = state.tool_names_by_id.get(_text(block.get('tool_use_id')))
        if name in state.tool_uses and _declined_outcome(_leading_result_text(block.get('content'))) is None:
            state.tool_uses[name][2] += 1


def _declined_outcome(text: str) -> str | None:
    """``rejected`` or ``interrupted`` when an error result is one of Claude Code's fixed refusals, else None."""
    opening = text.lstrip()
    for pattern, outcome in _DECLINED_RESULTS:
        if pattern.match(opening):
            return outcome

    return None


def _leading_result_text(content: object) -> str:
    """A tool result's text, or its first text block's, for the refusal check alone."""
    if isinstance(content, list):
        content = next((block.get('text') for block in content if isinstance(block, _JSON_OBJECT) and block.get('type') == 'text'), None)

    return content if isinstance(content, str) else ''


def _tool_use_tuples(uses: dict[str, list]) -> dict[str, tuple[int, float | None, int]]:
    """The per-tool counts as plain ``(calls, last, failed)`` triples that share nothing with the scan state."""
    return {name: (use[0], use[1], use[2]) for name, use in uses.items()}


def _edit_lines(entry: dict) -> tuple[int, int]:
    """The lines a tool result's edit added and removed, plus a subagent's own totals on its result."""
    result = entry.get('toolUseResult')
    if not isinstance(result, _JSON_OBJECT):
        return 0, 0

    added, removed = _patch_lines(result)
    stats = result.get('toolStats')
    if isinstance(stats, _JSON_OBJECT):
        added += stats.get('linesAdded') if _is_count(stats.get('linesAdded')) else 0
        removed += stats.get('linesRemoved') if _is_count(stats.get('linesRemoved')) else 0

    return added, removed


def _note_agent_launch(entry: dict, content: object, state: _ScanState) -> None:
    """Record how the subagent a tool result names was started: its call's mode and effort, or a forked skill."""
    result = entry.get('toolUseResult')
    agent_id = result.get('agentId') if isinstance(result, _JSON_OBJECT) else None
    if not isinstance(agent_id, str) or not agent_id:
        return

    tool_use_id = next((block.get('tool_use_id') for block in (content if isinstance(content, list) else ())
                        if isinstance(block, _JSON_OBJECT) and block.get('type') == 'tool_result'), None)
    call = state.pending_launches.pop(tool_use_id, None) if isinstance(tool_use_id, str) else None
    effort = call.effort if call is not None else ''
    if result.get('status') == 'forked':
        launch = AgentLaunch('skill')
    elif result.get('isAsync') is True or (call is not None and call.mode == 'background'):
        launch = AgentLaunch('background', effort)
    else:
        launch = AgentLaunch('foreground', effort)

    state.agent_launches.pop(agent_id, None)
    state.agent_launches[agent_id] = launch
    while len(state.agent_launches) > _MAX_AGENT_LAUNCHES:
        state.agent_launches.pop(next(iter(state.agent_launches)))


def _note_agent_call(block: dict, state: _ScanState) -> None:
    """Remember a subagent call until its result names the agent: whether it runs in the background, and its effort."""
    tool_use_id = block.get('id')
    tool_input = block.get('input')
    if not isinstance(tool_use_id, str) or not isinstance(tool_input, _JSON_OBJECT):
        return

    effort = tool_input.get('effort')
    mode = 'background' if tool_input.get('run_in_background') is True else 'foreground'
    state.pending_launches[tool_use_id] = AgentLaunch(mode, effort if isinstance(effort, str) and _LABEL_TOKEN_PATTERN.fullmatch(effort) else '')
    while len(state.pending_launches) > _MAX_PENDING_LAUNCHES:
        state.pending_launches.pop(next(iter(state.pending_launches)))


def _note_task_call(block: dict, at: float | None, state: _ScanState) -> None:
    """Remember a shell or monitor call until its result says whether it runs in the background."""
    tool_use_id = block.get('id')
    tool_input = block.get('input')
    if at is None or not isinstance(tool_use_id, str) or not isinstance(tool_input, _JSON_OBJECT):
        return

    label = _first_line(tool_input.get('description')) or _first_line(tool_input.get('command'))
    kind = 'monitor' if block.get('name') == _MONITOR_TOOL else 'command'
    state.pending_tasks[tool_use_id] = BackgroundTask(kind, _clip(label, _NAME_MAX_CHARS), at)
    while len(state.pending_tasks) > _MAX_PENDING_LAUNCHES:
        state.pending_tasks.pop(next(iter(state.pending_tasks)))


def _note_task_result(entry: dict, content: object, state: _ScanState) -> None:
    """Record the background task a call's result names, or drop the one a ``TaskStop`` call ended."""
    tool_use_id = next((block.get('tool_use_id') for block in (content if isinstance(content, list) else ())
                        if isinstance(block, _JSON_OBJECT) and block.get('type') == 'tool_result'), None)
    if not isinstance(tool_use_id, str):
        return

    task = state.pending_tasks.pop(tool_use_id, None)
    result = entry.get('toolUseResult')
    if not isinstance(result, _JSON_OBJECT):
        return

    if task is None:
        stopped = result.get('task_id')
        if isinstance(stopped, str) and state.tool_names_by_id.get(tool_use_id) == _TASK_STOP_TOOL:
            state.background_tasks.pop(stopped, None)
        return

    task_id = result.get('taskId' if task.kind == 'monitor' else 'backgroundTaskId')
    if not isinstance(task_id, str) or not task_id:
        return

    # A monitor that runs out ends without a status, so its lifetime is what drops it.
    timeout = result.get('timeoutMs')
    if task.kind == 'monitor' and result.get('persistent') is not True and _is_amount(timeout) and timeout > 0:
        task = replace(task, expires_at=task.started_at + timeout / 1000)
    for known_id, known in list(state.background_tasks.items()):
        if known.expires_at is not None and known.expires_at <= task.started_at:
            del state.background_tasks[known_id]
    state.background_tasks[task_id] = task
    while len(state.background_tasks) > _MAX_BACKGROUND_TASKS:
        state.background_tasks.pop(next(iter(state.background_tasks)))


def _note_queued_message(entry: dict, state: _ScanState) -> None:
    """Log a peer's message that arrived while a turn ran: Claude Code queues it as a ``queued_command`` attachment instead of a prompt."""
    attachment = entry.get('attachment')
    if not isinstance(attachment, _JSON_OBJECT) or attachment.get('type') != _QUEUED_COMMAND_ATTACHMENT:
        return

    at = _timestamp_epoch(entry.get('timestamp'))
    origin = attachment.get('origin')
    _note_peer_message(origin, at, state)
    if _is_task_notification(origin):
        _note_task_notification(_prompt_text(attachment.get('prompt')), at, state)


def _prompt_text(content: object) -> str:
    """A prompt's text: the string itself, or its first text block's."""
    if isinstance(content, list):
        content = next((block.get('text') for block in content if isinstance(block, _JSON_OBJECT) and block.get('type') == 'text'), None)

    return content if isinstance(content, str) else ''


def _is_task_notification(origin: object) -> bool:
    """Whether a prompt's ``origin`` marks it as a background subagent's task notification; only then is its text decoded."""
    return isinstance(origin, _JSON_OBJECT) and origin.get('kind') == _TASK_NOTIFICATION_ORIGIN


def _note_task_notification(text: str, at: float | None, state: _ScanState) -> None:
    """Drop the background task a notification says has ended, and log a subagent's as a hand-back from it - never its summary or result."""
    if at is None or not text:
        return

    head = text[:_TASK_NOTIFICATION_HEAD_CHARS].split(_TASK_NOTIFICATION_END, 1)[0]
    status = _TASK_STATUS.search(head)
    task = _TASK_ID.search(head)
    if task is not None and status is not None and status.group(1) in _TASK_OUTCOMES:
        state.background_tasks.pop(task.group(1), None)

    agent = _TASK_AGENT_ID.search(head)
    if agent is None:
        return

    outcome = status.group(1) if status is not None and status.group(1) in _TASK_OUTCOMES else ''
    _append_capped(state.messages, MessageEvent('received', agent.group(1), at, '', True, outcome), _MAX_MESSAGES)


def _note_peer_message(origin: object, at: float | None, state: _ScanState) -> None:
    """Log a received message from its ``origin``: the sender's id and the name it goes by, never the body."""
    if not isinstance(origin, dict) or origin.get('kind') != 'peer' or at is None:
        return
    sender = origin.get('from')
    if not isinstance(sender, str) or not sender:
        return

    name = origin.get('name')
    _append_capped(state.messages, MessageEvent(
        'received', _clip(sender, _NAME_MAX_CHARS), at, _clip(name, _NAME_MAX_CHARS) if isinstance(name, str) else '',
        origin.get('handback') is True,
    ), _MAX_MESSAGES)


def _note_assistant_entry(entry: dict, message: dict, state: _ScanState) -> None:
    """Fold a main-conversation reply: a finished turn closes its worked interval, a sent message is logged."""
    at = _timestamp_epoch(entry.get('timestamp'))
    content = message.get('content')
    for block in content if isinstance(content, list) else ():
        if isinstance(block, _JSON_OBJECT) and block.get('type') == 'tool_use' and _text(block.get('name')) in _AGENT_TOOLS:
            _note_agent_call(block, state)
        if isinstance(block, _JSON_OBJECT) and block.get('type') == 'tool_use' and _text(block.get('name')) in _TASK_TOOLS:
            _note_task_call(block, at, state)
        if not isinstance(block, _JSON_OBJECT) or block.get('type') != 'tool_use' or block.get('name') != _SEND_MESSAGE_TOOL or at is None:
            continue
        tool_input = block.get('input')
        target = None
        if isinstance(tool_input, _JSON_OBJECT):
            target = next((tool_input.get(key) for key in ('to', 'recipient') if isinstance(tool_input.get(key), str) and tool_input.get(key)), None)
        if target:
            _append_capped(state.messages, MessageEvent('sent', _clip(target, _NAME_MAX_CHARS), at), _MAX_MESSAGES)

    # A turn ends on its final reply, or stopped by an API error.
    if at is not None and (message.get('stop_reason') == 'end_turn' or entry.get('isApiErrorMessage') is True):
        _close_turn(state, at)


def _close_turn(state: _ScanState, at: float) -> None:
    """End the open worked interval at *at*, if one is open."""
    if state.turn_started_at is None:
        return
    if at >= state.turn_started_at:
        _append_capped(state.intervals, (state.turn_started_at, at), _MAX_INTERVALS)
    state.turn_started_at = None


def _patch_lines(result: dict) -> tuple[int, int]:
    """Count the lines an Edit/Write result's patch adds and removes; a new file counts every line as added."""
    patch = result.get('structuredPatch')
    if not isinstance(patch, list):
        return 0, 0

    added = removed = 0
    for hunk in patch:
        lines = hunk.get('lines') if isinstance(hunk, dict) else None
        for line in lines if isinstance(lines, list) else ():
            if isinstance(line, str) and line.startswith('+'):
                added += 1
            elif isinstance(line, str) and line.startswith('-'):
                removed += 1
    if not patch and result.get('type') == 'create' and isinstance(result.get('content'), str):
        added = result['content'].count('\n') + (0 if result['content'].endswith('\n') or not result['content'] else 1)

    return added, removed


def _append_capped(items: list, item: object, limit: int) -> None:
    """Append *item*, dropping the oldest entries beyond *limit*."""
    items.append(item)
    if len(items) > limit:
        del items[:len(items) - limit]


def _tool_call(block: dict, full: bool = False) -> ToolCall | None:
    """Describe a tool call by what it acts on: a command, a path, a question, a plan - cut to a display length unless *full*."""
    name = block.get('name')
    if not isinstance(name, str) or not name:
        return None
    tool_input = block.get('input') if isinstance(block.get('input'), dict) else {}

    def text_of(*keys: str, limit: int = _TOOL_TEXT_MAX_CHARS) -> str:
        for key in keys:
            value = tool_input.get(key)
            if isinstance(value, str) and value.strip():
                return _clip_unless(full, value.strip(), limit)
        return ''

    description = text_of('description', limit=_NAME_MAX_CHARS)
    if name == 'AskUserQuestion':
        return ToolCall(name, questions=_questions(tool_input.get('questions'), full))
    if name == 'ExitPlanMode':
        return ToolCall(name, text=text_of('plan', limit=_PLAN_TEXT_MAX_CHARS))
    if name in ('Agent', 'Task'):
        return ToolCall(name, text=text_of('subagent_type', limit=_NAME_MAX_CHARS), detail=description)
    subject = text_of('command', 'file_path', 'notebook_path', 'url', 'query', 'pattern', 'path', 'prompt')
    if not subject:
        values = (value.strip() for value in tool_input.values() if isinstance(value, str) and value.strip())
        subject = next((_clip_unless(full, value, _TOOL_TEXT_MAX_CHARS) for value in values), '')

    return ToolCall(name, text=subject, detail=description)


def _questions(questions: object, full: bool = False) -> tuple[Question, ...]:
    """The questions of an open question dialog with their answer labels, cut to display lengths unless *full*."""
    result: list[Question] = []
    for question in questions[:_MAX_QUESTIONS] if isinstance(questions, list) else ():
        if not isinstance(question, dict) or not isinstance(question.get('question'), str):
            continue
        options = question.get('options')
        labels: list[str] = []
        for option in (options if isinstance(options, list) else ())[:_MAX_OPTIONS]:
            if isinstance(option, dict) and isinstance(option.get('label'), str):
                labels.append(_clip(option['label'], _NAME_MAX_CHARS))
        result.append(Question(_clip_unless(full, question['question'], _TOOL_TEXT_MAX_CHARS), tuple(labels)))

    return tuple(result)


def _reply_text(content: object, full: bool = False) -> str | None:
    """The text of a reply's text blocks, joined and cut to a display length unless *full*; None when it has none."""
    if not isinstance(content, list):
        return None
    parts = [block.get('text') for block in content if isinstance(block, dict) and block.get('type') == 'text' and isinstance(block.get('text'), str)]
    text = '\n'.join(part.strip() for part in parts if part.strip())

    return _clip_unless(full, text, _REPLY_MAX_CHARS) if text else None


def _session_links(content: object) -> tuple[str, ...]:
    """The ids of the Claude Desktop sessions a reply's text blocks link to, each once, in order; nothing else of the text."""
    links: dict[str, None] = {}
    for block in content if isinstance(content, list) else ():
        if isinstance(block, dict) and block.get('type') == 'text' and isinstance(block.get('text'), str):
            links.update(dict.fromkeys(_SESSION_LINK.findall(block['text'])))

    return tuple(links)[:_MAX_MENTIONS]


def _clip_unless(full: bool, text: str, limit: int) -> str:
    """*text* cut to *limit*, or whole when *full*."""
    return text if full else _clip(text, limit)


def _hook_message(stderr: object) -> str:
    """The first line a failing hook wrote to stderr, without Claude Code's own prefix; '' when it wrote nothing."""
    line = _first_line(stderr)
    if line.startswith(_HOOK_MESSAGE_PREFIX):
        line = line[len(_HOOK_MESSAGE_PREFIX):].strip()
    if line == _HOOK_NO_OUTPUT:
        return ''

    return line


def _first_line(text: object) -> str:
    """The first non-empty line of *text*, or ''."""
    if not isinstance(text, str):
        return ''

    return next((line.strip() for line in text.splitlines() if line.strip()), '')


def _note_artifact(entry: dict, artifacts: dict[str, str]) -> None:
    """Record the artifact a ``frame-link`` entry names: its address and, when given, its title."""
    url = entry.get('frameUrl')
    if not isinstance(url, str) or not url.startswith('https://') or len(url) > _PR_URL_MAX_CHARS:
        return
    title = entry.get('title')
    known = artifacts.get(url, '')
    artifacts[url] = _clip(title, _NAME_MAX_CHARS) if isinstance(title, str) and title.strip() else known
    while len(artifacts) > _MAX_ARTIFACTS:
        del artifacts[next(iter(artifacts))]


def _artifact_list(artifacts: dict[str, str]) -> tuple[Artifact, ...]:
    """The collected artifacts as plain values, in order of first publication."""
    return tuple(Artifact(title, url) for url, title in artifacts.items())


def _note_edited_files(content: object, edited_files: set[str]) -> None:
    """Add the file each file-writing tool call in *content* names to *edited_files*; nothing else of the call is read."""
    if not isinstance(content, list):
        return

    for block in content:
        if not isinstance(block, _JSON_OBJECT) or block.get('type') != 'tool_use':
            continue
        path_key = _FILE_EDIT_TOOLS.get(_text(block.get('name')))
        tool_input = block.get('input')
        if path_key is None or not isinstance(tool_input, _JSON_OBJECT):
            continue
        path = tool_input.get(path_key)
        if isinstance(path, str) and path:
            edited_files.add(path)


def _worktree_state(session: object) -> WorktreeState | None:
    """Parse a ``worktreeSession`` value, or None when it lacks a worktree path or a launch directory."""
    if not isinstance(session, dict):
        return None

    path = session.get('worktreePath')
    launch_cwds = tuple(
        value for value in (session.get('originalCwd'), session.get('preEnterOriginalCwd'))
        if isinstance(value, str) and value
    )
    if not isinstance(path, str) or not path or not launch_cwds:
        return None

    branch = session.get('worktreeBranch')
    return WorktreeState(launch_cwds=launch_cwds, path=path, branch=branch if isinstance(branch, str) and branch else None)


def _prompt_display_parts(entry: dict) -> tuple[str | None, bool]:
    """Extract the display text of a prompt entry, as Claude Code's UI shows it.

    This is the one sanctioned read of prompt text (used solely as the
    fallback session title): wrapper blocks are stripped, whitespace is
    collapsed, and the result is truncated.  Entries carrying tool results
    or only wrapper content yield ``(None, False)``.

    Returns
    -------
    tuple[str or None, bool]
        The display text, and whether that text is a housekeeping command
        (``_HOUSEKEEPING_TITLE_COMMANDS``) the title fallback should look
        past when a later prompt can name the session better.
    """
    message = entry.get('message')
    content = message.get('content') if isinstance(message, _JSON_OBJECT) else None

    text = None
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        for block in content:
            if not isinstance(block, _JSON_OBJECT):
                continue
            if block.get('type') == 'tool_result':
                return None, False
            if text is None and block.get('type') == 'text':
                text = block.get('text')

    if not isinstance(text, str):
        return None, False

    # A slash-command prompt: its name plus arguments, clipped like any title.
    command_match = _COMMAND_NAME_PATTERN.search(text)
    if command_match:
        command_name = command_match.group(1).strip()
        if command_name:
            # Collapsed, not just edge-stripped: the args block matches across
            # newlines (re.S), and a raw newline must never reach a title.
            args_match = _COMMAND_ARGS_PATTERN.search(text)
            args = ' '.join(args_match.group(1).split()) if args_match else ''
            display = _clip(f'{command_name} {args}' if args else command_name, _TITLE_MAX_CHARS)

            return display, command_name in _HOUSEKEEPING_TITLE_COMMANDS

    cleaned = ' '.join(_WRAPPER_PATTERN.sub('', text).split())
    if not cleaned:
        return None, False

    return _clip(cleaned, _TITLE_MAX_CHARS), False


def _scan_entry(raw_line: bytes) -> _Entry | dict | None:
    """Decode one transcript line for the full scan, or return None when it is not a JSON object.

    The schema decode (see :class:`_Node`) reads only the fields the scan uses.
    A line whose shape it does not expect - a field of another type, malformed
    JSON, invalid UTF-8 - is parsed in full by ``json`` instead, so it is read
    exactly as before, only slower.
    """
    if not raw_line:
        return None

    try:
        return _ENTRY_DECODER.decode(raw_line)
    except msgspec.MsgspecError:
        return _load(raw_line.decode('utf-8', errors='ignore'))


def _decode_raw(raw: msgspec.Raw) -> Any:
    """Decode a field the schema left undecoded, or return None if it does not decode."""
    try:
        return msgspec.json.decode(raw)
    except msgspec.MsgspecError:
        return None


def _load(line: str) -> dict | None:
    """Parse one JSONL line into a dict, or return None on any error."""
    line = line.strip()
    if not line:
        return None

    try:
        value = json.loads(line)
    except (ValueError, RecursionError):
        # RecursionError: a line nested deeper than the decoder follows.
        return None

    return value if isinstance(value, dict) else None
