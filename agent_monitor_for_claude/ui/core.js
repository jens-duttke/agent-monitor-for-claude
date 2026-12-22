'use strict';

/* Agent Monitor for Claude - UI controller, shared core.

   The Python bridge is a pure data provider: get_snapshot returns raw session
   records, and all derivation (status, formatting, grouping, sorting) happens
   in logic.js. The controller consumes that logic, renders the overview with
   granular DOM reconciliation (no full rebuilds - open menus and scroll
   position survive a refresh), and owns the DOM/bridge side effects. Opened
   directly in a browser (a file:// page, or ?mock) there is no bridge, so it
   loads the unbundled dev-mock.js and renders from that mock data instead.

   The controller is split by concern into classic scripts that share one
   global scope, loaded in the order boot-scripts.js lists them. This file
   comes first: the error bridge, the shared state, the labels and filter
   definitions, and the bridge access every other file builds on. index.js
   comes last and starts everything; the files in between only declare, so
   none of them may run code at load time that needs a later one. */

const logic = window.AMC_LOGIC;

// A UI error would otherwise be swallowed inside WebView2 (no terminal, no
// console). Surface it: forward to the Python bridge (-> stderr) and show it
// in the window instead of leaving the loading skeleton up forever.
function reportUiError(detail) {
    const message = detail && detail.stack ? detail.stack : String(detail);
    try {
        const bridge = (window.pywebview && window.pywebview.api) ? window.pywebview.api : null;
        if (bridge && typeof bridge.log === 'function') {
            // Contain an async rejection inline (not via logic.settleCall, which
            // may not have loaded): a rejected bridge.log would otherwise re-enter
            // unhandledrejection -> reportUiError and loop.
            const pending = bridge.log(message);
            if (pending && typeof pending.then === 'function') {
                pending.then(undefined, () => {});
            }
        }
    } catch (e) { /* bridge unavailable */ }
    try {
        const content = document.getElementById('content');
        if (content) {
            // Escaped inline, not via logic.esc: this handler has to survive
            // logic.js itself failing to load, which is one of the errors it
            // reports. `&` and `<` are the two that matter in text position -
            // and `&` first, so the entities below are not re-escaped.
            content.innerHTML = '<div class="empty error">UI error - see details below:\n\n'
                + message.replace(/&/g, '&amp;').replace(/</g, '&lt;') + '</div>';
        }
    } catch (e) { /* DOM unavailable */ }
}

window.addEventListener('error', (event) => reportUiError(event.error || event.message));
window.addEventListener('unhandledrejection', (event) => reportUiError(event.reason));

const state = {
    labels: {},
    labelsLoaded: false,
    bootstrapLoaded: false,
    pricing: {},
    // The global default effort the header names; a row names its own effort
    // only when it differs.
    defaultEffort: '',
    pollInterval: 5,
    // Whether a list entry names how full its context is (the list_context setting).
    listContext: false,
    // The full poll's timer, restarted when the interval setting changes.
    pollTimer: null,
    filters: new Set(),
    // Free-text search over the session CONTENT (transcript text), in-session
    // only (deliberately not persisted, so a restart never hides everything
    // behind a stale query). The match is computed by the Python bridge, which
    // reads the transcripts and returns each hit session's id, its hit count and
    // a few short excerpts - bounded there, and all this side ever holds.
    // `searchMatches` is that Map, keyed by session id; null means no content
    // filter is active yet.
    search: '',
    searchMatches: null,
    searchLoading: false,
    searchProcessed: 0,
    searchTotal: 0,
    searchSeq: 0,
    searchTimer: null,
    // Editor-style search options (persisted), plus whether the current query is
    // an invalid regular expression (turns the box red).
    searchMatchCase: false,
    searchWholeWord: false,
    searchRegex: false,
    searchError: false,
    // Set only by the empty result's widening offer: the search then reads past
    // the active chips (see logic.searchScopeRefs) and its extra hits are shown
    // even though their chip is off. It belongs to the QUERY, not to the chips -
    // toggling a chip keeps it, and any edit to the search text drops it, so the
    // widened view is a one-off answer that disappears with the question.
    searchIncludeHidden: false,
    // How the list is grouped: 'urgency' (the sections) or 'project'.
    group: 'urgency',
    // The session the detail pane shows, by its list key (session id + pid). It
    // belongs to the app rather than to the list, so another view can share it.
    // detailOpen is the narrow layout's drill-in: the detail replaces the list.
    selectedKey: null,
    detailOpen: false,
    // One of the selected session's subagents, by agent id, when the graph's
    // node for it was clicked: the detail then describes that agent instead.
    selectedAgent: null,
    // Likewise one of its background processes, by pid.
    selectedProcess: null,
    // The processes each session ran and the ones that ended lately
    // (logic.trackEndedProcesses), kept in memory only.
    processTracker: null,
    // Each listed directory's latest git record (git_overview.py), by logic.gitDirKey.
    gitOverview: new Map(),
    // Claude Desktop's groups (logic.normalizeDesktopGroups), refreshed by desktopGroupsLoop.
    desktopGroups: { groups: [], members: new Map(), archived: new Set(), starred: new Set(), lineage: new Map() },
    // A tool of the selected subagent, by its key (a tool name, or mcp:<server>):
    // its activity then lists that tool's calls alone.
    selectedTool: null,
    // Set by a tool picked in the graph: the detail scrolls to the agent's
    // activity once it is loaded.
    scrollToActivity: false,
    // Whether the details render the Markdown of a reply, a plan or a task, or
    // show it as written (amc-markdown).
    markdown: true,
    // The list pane's width per grouping ('list', 'graph') the splitter set, in
    // pixels; a grouping without one keeps the layout's default (amc-list-width).
    listWidths: {},
    // The list entries in display order, and each one's session, as of the last
    // render - for the keyboard navigation and the detail pane.
    listKeys: [],
    sessionsByKey: new Map(),
    // The keys of the sessions blocked on you at the last taskbar report; null
    // before the first, which sets the count without flashing.
    attentionKeys: null,
    // Project groups the user collapsed, by group key.
    collapsed: new Set(),
    // The pinned sessions, session id -> origin (amc-pins).
    pins: new Map(),
    // Consecutive `missing` answers per pinned id (see logic.prunePins).
    pinMisses: new Map(),
    // Whether the user folded (true) or unfolded (false) a Pinned or Desktop
    // group section, by section key (amc-group-collapsed); a section missing
    // here follows Desktop's own folding.
    groupCollapsed: new Map(),
    // The sub-headings folded inside a group section, by `<section key>|<list
    // section key>` (amc-group-sub-collapsed); every other one is open.
    groupSubCollapsed: new Set(),
    last: null,
    receivedAt: null,
    // Epoch (ms) when the history list was fetched. History age_seconds is frozen
    // at that moment, so history rows must age from here, not from receivedAt (the
    // latest live-snapshot poll), or their age would freeze.
    historyReceivedAt: null,
    fingerprint: null,
    checking: false,
    // Monotonic token so an older, slower snapshot cannot render over a newer
    // one when the interval poll and a fingerprint-triggered tick overlap.
    snapshotGen: 0,
    booted: false,
    // Past (non-live) sessions, fetched on demand the first time the history
    // chip is enabled and cached thereafter (dead sessions do not change). null
    // means "not fetched yet"; historyLoading guards against a double fetch and
    // drives the loading note.
    history: null,
    historyLoading: false,
    // A session a lineage link asked to select once it is listed (render.js applyPendingSelect).
    pendingSelect: null,
    // Whether the folds hiding that session were opened already, so they open once.
    pendingRevealed: false,
    // The cache misses something (a session that left the live list, a wider
    // window): fetched again - at once while the rows are shown, else on the
    // next opening - with the cached rows kept until the new ones land.
    historyStale: false,
    // How far back the history chip reaches (a logic.HISTORY_RANGES key), and
    // the window the cache above was actually fetched for. The two differ while
    // a narrower selection is served from a wider fetch; undefined means the
    // cache holds nothing yet.
    historyRange: logic.DEFAULT_HISTORY_RANGE,
    historyLoadedSeconds: undefined,
    // How far back the graph reaches (a logic.GRAPH_RANGES key).
    graphRange: logic.DEFAULT_GRAPH_RANGE,
    // The session ids whose subtree the graph keeps folded (amc-graph-collapsed).
    graphCollapsed: new Set(),
    // Whether the graph's legend is shown (amc-graph-legend).
    graphLegend: true,
    // Whether the graph stacks its sessions busiest first (amc-graph-load-sort).
    graphLoadSort: false,
    // The load table's order: a column and its direction (amc-load-sort).
    loadSort: logic.DEFAULT_LOAD_SORT,
    // The latest resource reading (get_resource_usage), each live session's
    // figures from it by logic.usageKey, and the curves of every figure.
    usage: null,
    usageSessions: new Map(),
    usageHistory: new Map(),
    // The compact view: the narrow, always-on-top window (see header.js).
    compact: false,
};

// Interval (ms) for the cheap change-fingerprint probe between full polls.
const FINGERPRINT_INTERVAL = 1000;

// English fallbacks so the UI never renders empty text, even if the
// bridge delivers its translations late.
const DEFAULT_LABELS = {
    app_title: 'Agent Monitor for Claude',
    status_working: 'Working',
    status_processing: 'Background',
    status_interrupted: 'Interrupted',
    status_errored: 'Error',
    status_errored_reason: 'Error: {reason}',
    status_usage_limit: 'Usage limit reached',
    error_overloaded: 'Servers overloaded',
    error_server: 'Server-side problem',
    error_invalid_request: 'Request rejected',
    error_auth: 'Authentication failed',
    error_http: 'HTTP {status}',
    refusal_category: 'Refusal category: {category}',
    status_awaiting_input: 'Idle',
    status_awaiting_permission: 'Permission needed',
    status_needs_you: 'Waiting for you',
    status_question: 'Question for you',
    status_plan_review: 'Plan review',
    status_new: 'New',
    status_completed: 'Finished',
    status_unknown: 'Unknown',
    status_sleeping: 'Wakes in {time}',
    status_retrying: 'Retrying ({attempt}/{max})',
    status_offline: 'Offline - retrying ({attempt}/{max})',
    status_blocked: 'Blocked - needs your decision',
    status_asks: 'Finished with a question',
    status_for: 'for {time}',
    status_limit_resets: '{limit} - resets in {time}',
    status_limit_over: '{limit} reset - you can continue',
    limit_five_hour: '5-hour limit',
    limit_seven_day: 'Weekly limit',
    limit_usage: 'Usage limit',
    origin_task: 'Started by a finished background task',
    origin_peer: 'Started by a message from another session',
    host_wsl_tip: 'This agent runs inside the WSL distribution “{distro}”. Its files are read over \\\\wsl.localhost; nothing is ever executed inside the distribution.',
    cli_changelog_tip: 'Claude Code {version} - opens the changelog for this version in your browser',
    empty_state: 'No active Claude Code agents.',
    empty_filter: 'No agents match this filter.',
    search_loading: 'Searching sessions…',
    search_match_case: 'Match case',
    search_whole_word: 'Match whole word',
    search_regex: 'Use regular expression',
    search_regex_invalid: 'Invalid regular expression',
    search_no_match: 'The search text was not found in any session.',
    search_hits_count: 'Found: {count}',
    search_hits_more: 'Not shown: {count}',
    search_hit_user: 'You',
    search_hit_assistant: 'Claude',
    search_hit_thinking: 'Thinking',
    search_hit_tool: 'Tool',
    search_hit_tool_result: 'Result',
    search_hit_system: 'System',
    search_hit_summary: 'Summary',
    search_scope_hint: 'Only the sessions currently shown were searched.',
    search_widen_hidden: 'Also search hidden sessions',
    search_widen_range: 'Search further back ({range})',
    search_widened_note: 'Outside the active filters: {count}',
    search_widened_reset: 'Reset',
    search_widened_reset_tip: 'Drop the extra hits and search only what your filters show. Your search text stays.',
    last_activity: 'Last activity {age} ago',
    no_activity: 'No activity yet',
    tool_running: 'tool running',
    kind_interactive: 'Interactive',
    kind_background: 'Background',
    copy_attach_command: 'Copy attach command',
    filter_needs_tip: 'The agent stopped and needs you - to grant a permission, answer a question, or approve a plan.',
    filter_errored_tip: "An API error or usage limit stopped the last run - it can't continue until that's resolved.",
    filter_interrupted_tip: "You stopped the agent mid-task, so it's your turn again - nothing is running.",
    filter_new_tip: "A just-started session that hasn't written anything to its transcript yet.",
    filter_idle_tip: 'The agent finished and is waiting for your next message. Nothing is required.',
    filter_working_tip: 'The agent is busy - thinking, running a tool, or working on your prompt.',
    filter_background_tip: 'The agent finished, but a subagent or background process is still running, or it will wake itself up later.',
    filter_quiet_tip: 'Finished or inactive sessions - nothing needs you and nothing is running.',
    age_seconds: '{s}s',
    age_minutes: '{m}m',
    age_hours: '{h}h {m}m',
    age_days: '{d}d',
    token_summary: '{input} in · {output} out',
    token_cache_read: '{cache_read} cache read',
    token_cache_5m: '{cache_5m} 5m write',
    token_cache_1h: '{cache_1h} 1h write',
    token_cache_write: '{cache_write} cache write',
    auto_paused: 'Auto mode paused - Claude Code is asking you again',
    auto_denials: 'Calls blocked by the classifier: {count}',
    worktree_tip: 'Works in a git worktree',
    worktree_branch: 'Branch: {branch}',
    branch_tip: 'Git branch: {branch}',
    pr_tip: 'Pull requests linked to this session',
    cache_warm_tip: 'Prompt cache warm for another {time}',
    cache_cold_tip: 'Prompt cache expired - the next prompt writes {tokens} tokens again ({cost})',
    cache_cold_tokens_tip: 'Prompt cache expired - the next prompt writes {tokens} tokens again',
    list_cache_warm: 'Cache {time}',
    list_cache_cold: 'Cache expired',
    list_cache_cold_cost: 'Cache expired · {cost}',
    list_cache_tip: 'Once the prompt cache expires, the next prompt writes {tokens} tokens again ({cost})',
    list_cache_tokens_tip: 'Once the prompt cache expires, the next prompt writes {tokens} tokens again',
    list_context: 'Context {percent}%',
    compactions: 'Context compactions: {count}',
    files_edited: 'Files edited: {count}',
    artifacts: 'Artifacts: {count}',
    artifacts_label: 'Artifacts',
    language_name: 'English',
    settings_open: 'Settings',
    settings_title: 'Settings',
    settings_group_general: 'General',
    settings_group_refresh: 'Refresh',
    settings_group_sessions: 'Sessions',
    settings_group_wsl: 'WSL',
    settings_group_window: 'Window',
    setting_language: 'Language',
    setting_language_auto: 'Automatic (system language)',
    setting_language_hint: 'The window reloads in the new language.',
    setting_poll_interval: 'Full refresh every',
    setting_poll_interval_hint: 'Changes to sessions show within about a second regardless.',
    setting_ended_max_age: 'Keep finished sessions for',
    setting_ended_max_age_hint: 'Counted from when their process exited. 0 hides them at once.',
    setting_include_completed: 'Always keep finished sessions',
    setting_include_completed_hint: 'Ignores the time above.',
    setting_subagent_recent_seconds: 'Count subagents for',
    setting_subagent_recent_seconds_hint: 'After their last write - as running, then as recently finished.',
    setting_list_context: 'Show context use in the list',
    setting_list_context_hint: 'How full each session\'s context is, next to its cost.',
    setting_wsl: 'Show sessions running in WSL',
    setting_wsl_hint: 'Off stops all access to WSL distributions.',
    setting_update_check: 'Check for new versions',
    setting_update_check_hint: 'Asks GitHub for the latest release a few times a day. Nothing else is sent.',
    app_version: 'Agent Monitor for Claude {version}',
    update_checking: 'Checking for a new version',
    update_current: 'This is the latest version.',
    update_failed: 'Could not check for a new version.',
    update_available: 'Version {version} is available',
    update_badge: 'Update {version}',
    update_badge_tip: 'Agent Monitor for Claude {version} is available - you run {current}. Opens the release page in your browser.',
    setting_window_width: 'Width',
    setting_window_height: 'Height',
    setting_window_hint: "The window's size at start. Applies at the next start.",
    settings_use_current_size: 'Use current size',
    unit_seconds: 'seconds',
    unit_pixels: 'px',
    settings_reset_tip: 'Back to the default: {value}',
    setting_on: 'On',
    setting_off: 'Off',
    settings_save: 'Save',
    settings_saved: 'Settings saved',
    settings_saved_restart: 'Saved - the window size applies at the next start',
    settings_file_label: 'Settings file',
    settings_file_new: 'Created when you save.',
    settings_legacy_note: 'These settings were read from {path}. Saving stores them in the settings file below; the old file is then no longer read.',
    settings_load_errors: 'The settings file has invalid entries. They use their default and are removed when you save.',
    settings_error_unknown: 'Unknown setting: {key}',
    settings_error_integer: 'Enter a whole number.',
    settings_error_minimum: 'At least {limit}.',
    settings_error_maximum: 'At most {limit}.',
    settings_error_language: 'Unknown language.',
    settings_error_type: 'Invalid value.',
    settings_error_file: 'The settings file could not be read: {detail}',
    settings_error_write: 'Could not save: {detail}',
    settings_unavailable: 'The settings could not be loaded.',
    settings_close: 'Close',
    cost_main: 'Main conversation: {cost}',
    cost_agents: 'Subagents: {cost}',
    cost_agent_unknown: 'other',
    cost_skills: 'By skill:',
    cost_web_search: 'Web searches: {count} · {cost}',
    plan_tip: 'Plan: step {step} of {total}',
    queued_tip: 'Queued messages: {count}',
    budget_tip: 'Budget: {used} of {total} used',
    cli_update_tip: 'Claude Code {available} is available - this agent still runs {running}. Restart it to switch.',
    hook_errors_tip: 'Hooks failing without blocking - check your hook configuration',
    hook_exit_code: 'Exit {code}',
    remote_control_tip: 'Remote Control is on - continue this agent from claude.ai or the Claude app',
    subagents_running: 'Running subagents: {count}',
    subagents_finished: 'Recently finished: {count}',
    subagents_workflow: 'Workflow: {done}/{total} agents',
    processes_running: 'Background processes: {count}',
    proc_processes_title: 'Processes',
    proc_tasks_title: 'Background tasks',
    proc_col_process: 'Process',
    proc_col_cpu: 'CPU',
    proc_col_memory: 'Memory',
    proc_col_uptime: 'Uptime',
    proc_none: 'No background processes.',
    proc_wsl_vm: 'WSL2 VM (all distributions)',
    proc_wsl_vm_tip: 'The whole WSL2 virtual machine, shared across all distributions and sessions - not this session alone. WSL runs Linux processes inside this VM, so they cannot be listed individually.',
    proc_tasks_none: 'No background-task output - only run_in_background tasks write a live log.',
    task_label: 'Task {id}',
    task_active: 'active',
    task_last_output: 'last output {age} ago',
    task_output_loading: 'Loading output…',
    task_output_empty: '(no output yet)',
    tasks_more: '+{count} older',
    copy_selection: 'Copy',
    copy_session_id: 'Copy session ID',
    copied: 'Copied to clipboard',
    show_in_file_manager: 'Show in file manager',
    project_this_computer: 'This computer',
    show_transcript: 'Show transcript in file manager',
    show_scratchpad: 'Show scratchpad in file manager',
    filter_history_tip: 'Older sessions that are no longer running and have left the overview (loaded on demand)',
    filter_archived_tip: 'Sessions archived in Claude Desktop that are no longer running (loaded on demand)',
    history_loading: 'Loading older sessions…',
    history_range_tip: 'How far back older sessions are listed. A shorter window also makes the scan faster.',
    history_range_hint: 'Only older sessions inside the selected window are listed and searched. Widen it to look further back.',
    history_range_1h: '1 h',
    history_range_24h: '24 h',
    history_range_7d: '7 days',
    history_range_30d: '30 days',
    history_range_all: 'All',
    delete_session: 'Delete session',
    delete_confirm_title: 'Delete this session?',
    delete_confirm_body: 'This permanently removes the session transcript and its subagent files from disk. This cannot be undone.',
    delete_confirm_ok: 'Delete',
    cancel: 'Cancel',
    deleted: 'Session deleted',
    delete_failed: 'Could not delete the session',
    search_placeholder: 'Title, project, branch, ID or content',
    section_needs: 'Needs you',
    section_stopped: 'Stopped',
    section_running: 'Running',
    section_recent: 'Recent',
    section_older: 'Older',
    section_pinned: 'Pinned',
    section_other_sessions: 'Other sessions',
    pin_session: 'Pin to top',
    unpin_session: 'Unpin',
    pinned_in_desktop: 'Pinned in Claude Desktop',
    pinned_in_agent_monitor: 'Pinned in Agent Monitor',
    pin_tip: 'Keeps this session at the top of the list, also after it ends (key P)',
    pins_full: 'At most {max} sessions can be pinned - unpin one first',
    section_archived: 'Archived',
    label_archived: 'Archived',
    group_collapse_tip: 'Fold or unfold this group',
    group_by: 'Group by',
    group_urgency: 'Urgency',
    group_project: 'Project',
    group_graph: 'Graph',
    group_load: 'Load',
    graph_sort_load: 'By load',
    graph_load_cpu: 'CPU {value}',
    graph_load_gpu: 'GPU {value}',
    list_load: 'CPU {cpu} · {memory}',
    list_load_tip: "The share of the whole machine's processor and the memory this session's processes use",
    block_usage: 'Load',
    load_waiting: 'Measuring…',
    load_cpu: 'CPU',
    load_memory: 'Memory',
    load_gpu: 'GPU',
    load_disk: 'Disk',
    load_cores: 'Logical processors: {count}',
    load_memory_of: 'of {total} ({percent}%)',
    load_memory_share: '{percent}% of the machine',
    load_network_split: 'Received {received} · sent {sent}',
    load_col_session: 'Session',
    load_col_io: 'I/O',
    load_col_disk: 'Disk',
    load_col_io_tip: 'Everything the processes read and write: files, pipes and network',
    load_gpu_memory: 'Dedicated GPU memory: {size}',
    load_processes: 'Processes: {count}',
    load_orphans: 'Orphaned process trees',
    load_orphans_tip: 'Processes whose starting shell has ended, so no session holds them any more - often a command a cancelled or timed-out tool call left running',
    load_orphan_from: 'from {name}',
    load_orphan_maybe: 'probably from {name}',
    load_orphan_cwd: 'Runs in {path}',
    load_others: 'Other processes',
    load_others_tip: 'Everything on this machine that no session holds, the orphaned trees included',
    load_others_total: 'All processes outside the sessions',
    proc_col_gpu: 'GPU',
    proc_col_io: 'I/O',
    summary_active: 'Active: {count}',
    summary_cache: 'In warm caches: {cost}',
    summary_cache_tip: 'What the sessions waiting on you would pay to write their context again once their warm prompt caches expire',
    compact: 'Compact',
    compact_tip: 'Compact view: a narrow window that stays above all other windows',
    compact_exit: 'Full view',
    compact_exit_tip: 'Back to the full window with the session details',
    signal_processes: 'Processes: {count}',
    signal_agents: 'Agents: {count}',
    signal_workflow: 'Workflow {done}/{total}',
    signal_budget: 'Budget {percent}%',
    signal_auto_paused: 'Auto mode paused',
    signal_update: 'Update {version}',
    signal_queued: 'Queued: {count}',
    search_match_title: 'in title',
    search_match_project: 'in project',
    search_match_branch: 'in branch',
    search_match_id: 'session ID',
    detail_empty: 'Select a session to see its details.',
    detail_back: 'List',
    action_open_window: 'Switch to window',
    action_copy_id: 'Copy ID',
    action_copy_attach: 'Copy attach command',
    action_transcript: 'Show transcript',
    action_scratchpad: 'Show scratchpad',
    action_delete: 'Delete…',
    action_show_details: 'Show details',
    fact_host: 'Host',
    fact_model: 'Model',
    fact_effort: 'Effort',
    fact_mode: 'Mode',
    fact_cli: 'Claude Code',
    fact_speed: 'Speed',
    speed_fast: 'Fast',
    fact_worktree: 'Worktree',
    fact_branch: 'Branch',
    remote_control_on: 'Remote Control',
    kpi_cost: 'Cost',
    kpi_tokens: 'Tokens',
    kpi_context: 'Context',
    kpi_context_of: '{percent}% of {size}',
    kpi_processes: 'Processes',
    kpi_agents: 'Subagents',
    kpi_plan: 'Plan',
    kpi_budget: 'Budget',
    kpi_cache: 'Prompt cache',
    kpi_cache_warm: 'warm',
    kpi_cache_cold: 'expired',
    kpi_lines: 'Lines changed',
    block_processes: 'Tasks & processes',
    block_agents: 'Subagents',
    block_background: 'In the background',
    background_left: '{time} left',
    block_cost: 'Cost',
    block_session: 'Session',
    block_hits: 'Search hits',
    activity_plan: 'Plan to review',
    kpi_files_sub: 'Files: {count}',
    kpi_work: 'Worked (24 h)',
    kpi_work_sub: 'Waited {wait} · turns: {turns}',
    kpi_work_tip: 'When the session worked, over the last {span}',
    block_waiting: 'Waiting for you',
    block_running: 'Running now',
    block_reply: 'Last answer',
    block_plan: 'Plan',
    block_git: 'Uncommitted in this working directory',
    git_ahead: 'ahead: {count}',
    git_behind: 'behind: {count}',
    git_diff_none: 'No changes to show',
    git_diff_truncated: 'Cut short - the diff is longer.',
    git_clean: 'Nothing uncommitted',
    git_summary: 'Changed: {changed} · new: {untracked}',
    git_edited: 'Edited by this session and not committed: {uncommitted} of {total}',
    git_edited_tip: 'Edited by this session',
    tests_passed: 'passed: {count}',
    tests_failed: 'failed: {count}',
    tests_skipped: 'skipped: {count}',
    graph_message_route: '{from} → {to}: {count}',
    graph_legend: 'Legend',
    graph_legend_lines: 'Lines',
    graph_legend_marks: 'Marks',
    graph_legend_boxes: 'Boxes',
    graph_legend_spawn: 'Started it, left to right',
    graph_legend_message: 'Message, toward its receiver',
    graph_legend_tool: 'Tool calls of the selection',
    graph_legend_started: 'Session started from another',
    graph_legend_forked: 'Session forked from another',
    graph_outside_window: 'Outside the time window',
    graph_lineage_started: '{child} was started from {parent}',
    graph_lineage_forked: '{child} was forked from {parent}',
    lineage_started_from: 'Started from',
    lineage_forked_from: 'Forked from',
    lineage_children: 'Started from here',
    lineage_fork: 'fork',
    list_lineage_children: 'Started from here: {count}',
    mentioned_sessions: 'Mentions',
    graph_legend_stale: 'Quiet for over an hour',
    graph_legend_session: 'Session, dot in its status color',
    graph_legend_box_running: 'Running subagent or process',
    graph_legend_box_done: 'Finished subagent',
    graph_legend_box_failed: 'Tool with failed calls',
    graph_legend_box_ended: 'Ended, or outside this list',
    graph_launch_foreground: 'Started in the foreground',
    graph_launch_background: 'Started in the background',
    graph_launch_skill: 'Started as a forked skill',
    graph_edge_running: 'Running',
    graph_edge_returned: 'Reported its result back',
    graph_edge_aborted: 'Ended without a result',
    graph_edge_no_return: 'No report back',
    graph_edge_messages_to: 'Messages to it: {count}',
    graph_edge_messages_from: 'Messages from it: {count}',
    graph_edge_age: 'Last active: {age}',
    graph_workflow: 'Workflow',
    graph_peer: 'Outside this list',
    graph_hidden: '{count} folded away',
    graph_collapse_all: 'Collapse all',
    graph_expand_all: 'Expand all',
    agent_running: 'Running',
    agent_finished: 'Finished',
    fact_agent_type: 'Type',
    fact_skill: 'Skill',
    fact_launch: 'Started as',
    launch_foreground: 'Foreground',
    launch_background: 'Background',
    launch_skill: 'Forked skill',
    fact_started_by: 'Started by',
    kpi_runtime: 'Runtime',
    kpi_runtime_sub: 'Started {time}',
    kpi_tool_calls: 'Tool calls',
    block_task: 'Task',
    block_result: 'Result',
    splitter_tip: 'Drag to resize the list. Double-click to reset.',
    block_activity: 'Tool calls & replies',
    activity_note: 'Tool calls: {count}',
    activity_partial: 'newest only',
    step_request: 'Request',
    step_error: 'Error',
    step_reply: 'Reply',
    graph_tool_calls: 'Calls: {count}',
    graph_mcp: 'MCP server',
    graph_tool_failed: 'Failed: {count}',
    step_exit: 'Exit {code}',
    step_rejected: 'Rejected',
    step_interrupted: 'Interrupted',
    md_formatted: 'Formatted',
    md_plain: 'Text',
    process_ended: 'Ended',
    hook_failures_title: 'Each failure: {count}',
    hook_trigger: 'Set off by',
    hook_command: 'Command',
    block_media: 'Media & results',
    media_count: 'Images: {count}',
    media_pasted: 'Pasted by you',
    media_read: 'Read: {name}',
    media_screenshot: 'Browser screenshot',
    media_files: 'Written files',
    git_uncommitted: 'Uncommitted: {count}',
    git_tip_shared: 'Counts the whole working directory, not only this session',
    git_session_none: 'None of these changes comes from this session.',
    git_session_outside: 'Edited outside this repository: {count}',
    git_unpushed: 'Not pushed: {count}',
    git_local_only: 'Only local: {count}',
    git_merged: 'Merged',
    git_gone: 'Deleted on origin',
    git_tip_branch: 'Branch: {branch}',
    git_tip_files: 'Changed: {changed} · new: {untracked}',
    git_tip_unmerged: 'Commits not in {branch}: {count}',
    git_tip_squashed: 'Its changes are in {branch} (squash merge)',
    git_tip_fetched: 'Origin as of the last fetch, {age} ago',
    git_tip_never_fetched: 'Never fetched - origin unknown',
    block_session_processes: 'All processes of this session',
    block_process_info: 'Invocation',
    process_command_line: 'Command line',
    process_command_clipped: '(shortened)',
    process_executable: 'Program',
    process_cwd: 'Working directory',
    process_started: 'Started',
    process_threads: 'Threads',
    process_ended_measured: 'Ended - the figures are the last ones measured.',
    process_ended_unmeasured: 'Ended before it was measured.',
    fact_pid: 'PID',
    fact_parent_process: 'Parent process',
    session_id_label: 'Session ID',
    model_history_label: 'Models',
    cli_history_label: 'Claude Code versions',
    pr_label: 'Pull requests',
    hook_errors_label: 'Hook errors',
    key_ctrl: 'Ctrl',
};

// One filter bucket per status band. The list sections (logic.LIST_SECTIONS)
// open and close them in groups; a bucket's tip explains its status, and a
// section's tooltip is the tips of the buckets it holds.
const FILTER_DEFS = [
    { key: 'needs', tip: 'filter_needs_tip' },
    { key: 'errored', tip: 'filter_errored_tip' },
    { key: 'interrupted', tip: 'filter_interrupted_tip' },
    { key: 'new', tip: 'filter_new_tip' },
    { key: 'idle', tip: 'filter_idle_tip' },
    { key: 'working', tip: 'filter_working_tip' },
    { key: 'background', tip: 'filter_background_tip' },
    { key: 'quiet', tip: 'filter_quiet_tip' },
    // Off by default: opening "Older" triggers the on-demand scan of past
    // sessions. The key stays `history` because it is part of the persisted
    // filter selection (and of is_history / get_history).
    { key: 'history', tip: 'filter_history_tip', offByDefault: true },
    // Off by default too: the past ones among them come with the same scan.
    { key: 'archived', tip: 'filter_archived_tip', offByDefault: true },
];

// The status buckets the chips can select - the valid, persistable filter keys.
const FILTER_KEYS = new Set(FILTER_DEFS.map((def) => def.key));

// The chips active on a first launch: every chip except the ones that opt out
// (history), so the potentially large history scan only runs once the user asks
// for it. Derived in logic.js so the "never a fallback to all chips" rule is
// covered by a test.
const DEFAULT_FILTER_KEYS = logic.defaultFilterKeys(FILTER_DEFS);

function apiBridge() {
    return (window.pywebview && window.pywebview.api) ? window.pywebview.api : null;
}

function mockMode() {
    return !!window.__MOCK_BOOTSTRAP__;
}

// A browser preview (no pywebview bridge) renders from mock data. That data
// lives in dev-mock.js, a sibling deliberately never bundled (see the spec), so
// the packaged app - always served over http with the bridge present - has no
// code path that reads fabricated session data. The preview is requested only
// from a file:// page or an explicit ?mock query, never in the packaged app.
function devPreviewRequested() {
    try {
        return location.protocol === 'file:' || new URLSearchParams(location.search).has('mock');
    } catch (e) {
        return false;
    }
}

let devMockLoading = false;

function loadDevMock(done) {
    if (devMockLoading) {
        return;
    }
    devMockLoading = true;
    const script = document.createElement('script');
    script.src = 'dev-mock.js';
    // A missing file (e.g. the packaged app, where it is never shipped) simply
    // leaves the loading skeleton up - never an error the user has to see.
    script.onload = done;
    script.onerror = done;
    document.head.appendChild(script);
}

async function callBootstrap() {
    const bridge = apiBridge();
    if (bridge) {
        return bridge.get_bootstrap();
    }
    return window.__MOCK_BOOTSTRAP__ || { labels: {}, poll_interval: 5 };
}

/* The session ids the overview must keep listing however long ago they ended:
   pinned sessions and the members of a Claude Desktop group (declared by the
   features that own them). */
function keptSessionIds() {
    return Array.from(new Set([...state.pins.keys(), ...(state.desktopGroups.starred || []), ...state.desktopGroups.members.keys()]));
}

async function callSnapshot() {
    const bridge = apiBridge();
    if (bridge) {
        // Every subagent with its tools only while the graph shows them.
        return bridge.get_snapshot(state.group === 'graph' && !state.compact, keptSessionIds());
    }
    return window.__MOCK_SNAPSHOT__ || { generated_at: '', sessions: [] };
}

/* The HTML-safety primitives. They live in logic.js (pure, so the Node test
   suite covers them) and are aliased here because the markup builders across
   the controller use them densely: `esc` for a value in text position, `attr`
   for a whole attribute - `attr` owns the quoting, so a call site cannot pick a
   quoting style that escaping does not cover. Every interpolated value in the
   controller goes through one of the two, numbers included; the single
   exception is reportUiError above, which escapes inline so it still works when
   logic.js is the thing that failed to load. See the contract in logic.js. */
/* `var`, not `const`: logic.js and the controller scripts load as classic
   scripts sharing one global scope, where logic.js's top-level function
   declarations already created non-configurable `esc`/`attr`/`ansiToHtml`
   globals. A lexical declaration of the same name is a SyntaxError at script
   instantiation - this file would never execute a single statement (empty UI, nothing logged, since the error
   bridge lives in this very file). A `var` redeclaration of a function-backed
   global is permitted; tests/js/global-scope.test.js guards this. */
var esc = logic.esc;
var attr = logic.attr;
var ansiToHtml = logic.ansiToHtml;
var fmt = logic.fmt;

// Local calendar date as YYYY-MM-DD, used to pick the active price schedule.
function todayIso() {
    const now = new Date();
    const month = String(now.getMonth() + 1).padStart(2, '0');
    const day = String(now.getDate()).padStart(2, '0');
    return `${now.getFullYear()}-${month}-${day}`;
}
