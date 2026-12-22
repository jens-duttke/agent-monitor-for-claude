'use strict';

/* Agent Monitor for Claude - browser preview data (dev only).

   core.js loads this file only when the UI is opened directly in a browser
   (a file:// page, or ?mock), where there is no pywebview bridge to supply real
   data. It is deliberately NOT listed in the PyInstaller spec, so it never ships
   in the packaged app: the shipped binary, always served over http with the
   bridge present, has no code path that reads fabricated session data.

   Everything below is INVENTED showcase content for screenshots and UI
   iteration - the project paths, session titles and process names are fictional
   and never describe a real session.

   Two deliberate non-duplications keep this from drifting: there are no labels
   here (the full English set lives in core.js DEFAULT_LABELS), and the pricing
   block is only a small snapshot needed to demo the cost line - it does not
   mirror the whole shipped pricing.json, and a stale figure only nudges a demo
   dollar amount, never correctness. */

// The only bootstrap fields the UI reads beyond labels: poll cadence, the
// default-effort badge, and the price schedules (date-keyed, exactly like
// pricing.json - resolvePrices picks the latest date on or before today).
window.__MOCK_BOOTSTRAP__ = {
    poll_interval: 5,
    default_effort: 'xhigh',
    pricing: {
        '1970-01-01': {
            'opus-4-8': { input: 5, output: 25, cache_read: 0.50, cache_write_5m: 6.25, cache_write_1h: 10 },
            'sonnet-5': { input: 2, output: 10, cache_read: 0.20, cache_write_5m: 2.50, cache_write_1h: 4 },
            'haiku-4-5': { input: 1, output: 5, cache_read: 0.10, cache_write_5m: 1.25, cache_write_1h: 2 },
            'fable-5': { input: 10, output: 50, cache_read: 1, cache_write_5m: 12.50, cache_write_1h: 20 },
            web_search: { per_request: 0.01 },
        },
    },
};

// What get_settings describes, so the settings dialog opens in the preview; a
// save there only changes this copy. The path is invented.
window.__MOCK_SETTINGS__ = {
    specs: [
        { key: 'language', kind: 'language', group: 'general', minimum: null, maximum: null, unit: '', applies: 'reload' },
        { key: 'update_check', kind: 'bool', group: 'general', minimum: null, maximum: null, unit: '', applies: 'now' },
        { key: 'poll_interval', kind: 'int', group: 'refresh', minimum: 1, maximum: 3600, unit: 'seconds', applies: 'now' },
        { key: 'ended_max_age', kind: 'int', group: 'sessions', minimum: 0, maximum: null, unit: 'seconds', applies: 'now' },
        { key: 'include_completed', kind: 'bool', group: 'sessions', minimum: null, maximum: null, unit: '', applies: 'now' },
        { key: 'subagent_recent_seconds', kind: 'int', group: 'sessions', minimum: 1, maximum: null, unit: 'seconds', applies: 'now' },
        { key: 'list_context', kind: 'bool', group: 'sessions', minimum: null, maximum: null, unit: '', applies: 'now' },
        { key: 'wsl', kind: 'bool', group: 'wsl', minimum: null, maximum: null, unit: '', applies: 'now' },
        { key: 'window_width', kind: 'int', group: 'window', minimum: 480, maximum: 10000, unit: 'pixels', applies: 'restart' },
        { key: 'window_height', kind: 'int', group: 'window', minimum: 360, maximum: 10000, unit: 'pixels', applies: 'restart' },
    ],
    values: {
        poll_interval: 5, ended_max_age: 7200, include_completed: false, subagent_recent_seconds: 900, list_context: false,
        window_width: 1180, window_height: 760, language: '', wsl: true, update_check: false,
    },
    defaults: {
        poll_interval: 5, ended_max_age: 3600, include_completed: false, subagent_recent_seconds: 900, list_context: false,
        window_width: 1180, window_height: 760, language: '', wsl: true, update_check: false,
    },
    errors: [],
    path: 'C:\\Users\\demo\\AppData\\Roaming\\AgentMonitorForClaude\\agent-monitor-settings.json',
    exists: true,
    source: 'config',
    legacy_path: '',
    languages: [{ code: 'de', name: 'Deutsch' }, { code: 'en', name: 'English' }, { code: 'fr', name: 'Français' }, { code: 'ja', name: '日本語' }],
    window_size: [1180, 760],
};

// What get_update_status reports with the update check off: the version only.
window.__MOCK_UPDATE__ = { enabled: false, current: '1.0.0' };

// Raw session records - the exact shape the Python backend provides. All
// derivation (status, labels, grouping, sorting, cost) happens in logic.js.
function rawSession(overrides) {
    return Object.assign({
        pid: 0, session_id: '', cwd: 'D:\\Projects\\helios-renderer', short_name: '', kind: 'interactive',
        entrypoint: null, native_status: null, waiting_for: null, alive: true,
        child_count: 0, host: null, via_cli: false,
        has_transcript: true, has_activity: true, last_entry_kind: 'assistant', last_stop_reason: 'end_turn',
        pending_tool: false, last_tool_name: null, permission_mode: null,
        auto_denials_consecutive: 0, auto_denials_total: 0, job_id: null, remote_control: false,
        api_error_kind: null, api_error_status: null, api_error_detail: null, api_refusal_category: null, api_refusal_explanation: null,
        model_id: null, usage: {}, usage_by_model: {}, model_timeline: [], title: null,
        // Every session runs the current CLI unless it says otherwise; the two
        // that do are what makes the conditional version column appear at all.
        cli_version: '2.1.228', cli_timeline: [{ time: '2026-07-11T09:25:21Z', version: '2.1.228' }],
        process_version: '2.1.228', installed_version: '2.1.228',
        subagents_running: 0, subagents_done: 0, subagents_labels: [], workflows: [], age_seconds: 0,
        // Session details: a shared branch is named once in the panel header, so
        // only a panel with one session elsewhere shows the per-row badge.
        git_branch: 'main', effort: 'xhigh', speed: 'standard', context_tokens: 182000, context_window: 1000000,
        budget_used: null, budget_total: null, queued: 0, plan_step: null, plan_total: 0, hook_errors: [],
        artifact_count: null, pr_links: [], files_edited: 3, compactions: 0, background_tasks: [], mentions: [],
    }, overrides);
}

// A single-model session: the per-model cost split is just the overall usage
// under that one model id. Spread into a rawSession() call so usage is written
// once and both the breakdown (usage) and the cost (usage_by_model) stay in sync.
function priced(modelId, usage) {
    return { model_id: modelId, usage: usage, usage_by_model: { [modelId]: usage } };
}

// A single-model session that ran subagents: the totals are the main
// conversation plus every agent, summed here so the breakdown, the cost and
// the cost tooltip's parts all agree.
function pricedWithParts(modelId, main, agentsByType, skills, webSearches) {
    const perModel = (usage) => ({ [modelId]: usage });
    const total = {};
    for (const usage of [main, ...Object.values(agentsByType)]) {
        for (const [key, value] of Object.entries(usage)) {
            total[key] = (total[key] || 0) + value;
        }
    }
    const agents = {};
    for (const [agentType, usage] of Object.entries(agentsByType)) {
        agents[agentType] = perModel(usage);
    }
    const skillParts = {};
    for (const [skill, usage] of Object.entries(skills)) {
        skillParts[skill] = perModel(usage);
    }
    return {
        model_id: modelId, usage: total, usage_by_model: perModel(total),
        usage_parts: { main: perModel(main), agents: agents, skills: skillParts, web_searches: webSearches },
    };
}

window.__MOCK_SNAPSHOT__ = {
    generated_at: new Date().toISOString(),
    sessions: [
        // --- Helios - real-time spectral path tracer (GPU renderer) ---
        rawSession({
            session_id: 'h1a', short_name: 'helios-renderer-b0', pid: 24880, entrypoint: 'claude-vscode', host: 'VS Code',
            // Reachable from claude.ai through Remote Control - the pointer badge.
            remote_control: true,
            title: 'Add spectral upsampling to the BRDF sampler', context_tokens: 620000, permission_mode: 'default',
            last_stop_reason: 'tool_use', pending_tool: true, last_tool_name: 'AskUserQuestion',
            current_tool: { tool: 'AskUserQuestion', text: '', detail: '', questions: [
                { text: 'Which upsampling basis should the sampler use?', options: ['Jakob-Hanika sigmoid', 'Smits RGB', 'Measured spectra'] },
            ] },
            current_tool_age_seconds: 38,
            cache_ttl_seconds: 3600, cache_expires_in_seconds: 3562,
            work_intervals: [[7200, 6100], [5400, 3900], [1800, 38]],
            lines_added: 412, lines_removed: 96, files_edited: 9,
            // A pull request Claude Code linked; without an address it is listed
            // in the tooltip rather than linked.
            pr_links: [{ repository: 'helios/renderer', number: 482, url: null }],
            age_seconds: 38,
            ...priced('claude-opus-4-8[1m]', {
                input_tokens: 96400, output_tokens: 18200, cache_read_input_tokens: 58300000,
                cache_creation_input_tokens: 2100000, cache_creation_5m_input_tokens: 1400000, cache_creation_1h_input_tokens: 500000,
            }),
        }),
        // Auto mode that stopped trusting its classifier: three blocked calls in a
        // row put it on hold, so Claude Code prompts again and the call it is
        // sitting on goes unanswered. Nothing about that reaches the transcript,
        // which is why the row reads "Waiting for you" off the standstill and the
        // paused badge next to the mode chip says why.
        rawSession({
            session_id: 'h2p', short_name: 'helios-shader-cache', pid: 27140, entrypoint: 'claude-vscode', host: 'VS Code',
            title: 'Warm the pipeline cache on first frame', context_tokens: 410000, permission_mode: 'auto',
            last_stop_reason: 'tool_use', pending_tool: true, last_tool_name: 'Bash',
            current_tool: { tool: 'Bash', text: 'cmake --build build --target shader-cache --parallel 16', detail: 'Rebuild the shader cache', questions: [] },
            current_tool_age_seconds: 3100,
            auto_denials_consecutive: 3, auto_denials_total: 7,
            age_seconds: 3100,
            // Waiting long enough that its one-hour cache is about to expire.
            cache_ttl_seconds: 3600, cache_expires_in_seconds: 500,
            ...priced('claude-opus-4-8[1m]', {
                input_tokens: 21700, output_tokens: 4300, cache_read_input_tokens: 12600000,
                cache_creation_input_tokens: 480000, cache_creation_5m_input_tokens: 310000, cache_creation_1h_input_tokens: 170000,
            }),
        }),
        rawSession({
            session_id: 'h2b', short_name: 'helios-renderer-7e', pid: 13360, entrypoint: 'claude-vscode', host: 'VS Code',
            title: 'Port the ReSTIR denoiser to compute shaders', permission_mode: 'acceptEdits',
            last_entry_kind: 'tool_result', last_stop_reason: 'tool_use',
            child_count: 2,
            // The build feeds the viewer it started: a tree of two in the graph.
            child_processes: [{ pid: 21804, parent: 0, name: 'cmake.exe' }, { pid: 22190, parent: 21804, name: 'helios-viewer.exe' }],
            // A context close to full warns on the row; the rest sits in the title's tooltip.
            context_tokens: 871000, files_edited: 14, compactions: 2,
            // The second session on ticket HEL-214: the branch's tooltip adds both up.
            git_branch: 'fix/HEL-214-hot-reload-race',
            age_seconds: 6,
            ...priced('claude-opus-4-8[1m]', {
                input_tokens: 41800, output_tokens: 9600, cache_read_input_tokens: 33500000,
                cache_creation_input_tokens: 1400000, cache_creation_5m_input_tokens: 950000, cache_creation_1h_input_tokens: 450000,
            }),
        }),
        rawSession({
            session_id: 'h3c', short_name: 'helios-renderer-c1', pid: 30512, entrypoint: 'claude-vscode', host: 'VS Code',
            title: 'Hunt down the shader hot-reload race', permission_mode: 'auto',
            subagents_running: 4, subagents_done: 6,
            subagents_labels: [
                'Bisect the frame where the GPU fence deadlocks',
                'Reproduce descriptor-set corruption under vsync',
                'Diff SPIR-V output across a hot reload',
                'Audit the pipeline-cache invalidation path',
            ],
            child_count: 1,
            // On a branch of its own, so the Helios rows name theirs; mid-plan in
            // Claude Desktop's progress list, with a prompt queued behind the turn.
            git_branch: 'fix/HEL-214-hot-reload-race', plan_step: 3, plan_total: 7, queued: 1,
            plan_items: [
                { text: 'Reproduce the race with a forced hot reload', status: 'completed' },
                { text: 'Capture a GPU trace around the fence wait', status: 'completed' },
                { text: 'Bisect the frame where the fence deadlocks', status: 'in_progress' },
                { text: 'Compare SPIR-V before and after the reload', status: 'pending' },
                { text: 'Fix the pipeline-cache invalidation', status: 'pending' },
                { text: 'Add a regression test for the reload path', status: 'pending' },
                { text: 'Write up the root cause', status: 'pending' },
            ],
            // Its turn waits on a subagent call: unanswered, so pending, as the
            // transcript parser reports a running call.
            last_stop_reason: 'tool_use', pending_tool: true, last_tool_name: 'Agent',
            current_tool: { tool: 'Agent', text: 'Explore', detail: 'Bisect the frame where the GPU fence deadlocks', questions: [] },
            current_tool_age_seconds: 312, turn_open_seconds: 1500,
            work_intervals: [[14400, 12000], [9000, 7600], [5200, 4400]],
            child_processes: [{ pid: 18664, parent: 0, name: 'helios-tests.exe' }],
            // Its own tools, and each subagent's: drawn under their caller when the
            // session or the agent is selected in the graph.
            tools: [
                { name: 'Bash', calls: 42, age_seconds: 20, failed: 3 }, { name: 'Read', calls: 31, age_seconds: 60, failed: 0 },
                { name: 'Edit', calls: 12, age_seconds: 140, failed: 1 }, { name: 'mcp__github__get_issue', calls: 3, age_seconds: 900, failed: 0 },
            ],
            agents: [
                { id: 'e1', type: 'Explore', description: 'Bisect the frame where the GPU fence deadlocks', running: true, age_seconds: 3,
                    started_seconds: 420, tool_calls: 18, launch: 'background', effort: 'high',
                    usage_by_model: { 'claude-sonnet-5': { input_tokens: 9000, output_tokens: 4100, cache_read_input_tokens: 2100000 } },
                    tools: [{ name: 'Bash', calls: 11, age_seconds: 3, failed: 1 }, { name: 'Grep', calls: 7, age_seconds: 40, failed: 0 }] },
                { id: 'e2', type: 'Explore', description: 'Reproduce descriptor-set corruption under vsync', running: true, age_seconds: 9,
                    started_seconds: 400, tool_calls: 6, launch: 'background',
                    usage_by_model: { 'claude-sonnet-5': { input_tokens: 4000, output_tokens: 1900, cache_read_input_tokens: 800000 } },
                    tools: [{ name: 'Bash', calls: 6, age_seconds: 9, failed: 0 }] },
                { id: 'e3', type: 'general-purpose', description: 'Diff SPIR-V output across a hot reload', running: true, age_seconds: 1, parent_id: 'e1',
                    started_seconds: 120, tool_calls: 4, launch: 'foreground',
                    tools: [{ name: 'Read', calls: 4, age_seconds: 1, failed: 0 }] },
                { id: 'w1', type: 'auditor', description: 'Audit the pipeline-cache invalidation path', running: true, age_seconds: 4, workflow: 'wf-cache',
                    started_seconds: 300, tool_calls: 9 },
                { id: 'w2', type: 'auditor', description: 'Audit descriptor pool reuse', running: false, age_seconds: 220, workflow: 'wf-cache',
                    started_seconds: 600, tool_calls: 14 },
                { id: 'p1', type: 'Plan', description: 'Outline the fix', running: false, age_seconds: 900, started_seconds: 1100, tool_calls: 5,
                    launch: 'foreground', skill: '',
                    usage_by_model: { 'claude-opus-4-8[1m]': { input_tokens: 2000, output_tokens: 3400, cache_read_input_tokens: 500000 } },
                    tools: [{ name: 'Read', calls: 5, age_seconds: 950, failed: 0 }] },
                // Background agents that ended: one reported its result, one was
                // stopped before it had one, one never reported back.
                { id: 'b1', type: 'general-purpose', description: 'Profile the shader compile queue', running: false, age_seconds: 1500,
                    started_seconds: 2400, tool_calls: 22, launch: 'background' },
                { id: 'b2', type: 'general-purpose', description: 'Try a lock-free pipeline cache', running: false, age_seconds: 2600,
                    started_seconds: 3100, tool_calls: 9, launch: 'background' },
                { id: 'b3', type: 'Explore', description: 'Survey the driver release notes', running: false, age_seconds: 5400,
                    started_seconds: 6000, tool_calls: 4, launch: 'background' },
            ],
            // Hand-backs and messages: drawn as marks on each agent's edge, and as
            // one edge per pair of sessions with an arrowhead at each receiver.
            messages: [
                { direction: 'received', peer: 'p1', label: 'Plan', handback: true, age_seconds: 880 },
                { direction: 'received', peer: 'b1', handback: true, outcome: 'completed', age_seconds: 1490 },
                { direction: 'received', peer: 'b2', handback: true, outcome: 'killed', age_seconds: 2590 },
                { direction: 'sent', peer: 'e2', age_seconds: 30 },
                { direction: 'received', peer: 'helios-shader-audit', age_seconds: 600 },
                { direction: 'sent', peer: 'helios-shader-audit', age_seconds: 20 },
            ],
            age_seconds: 12,
            // Most of its spend went to its subagents, mostly under one skill, and
            // a few web searches - the cost's tooltip breaks that down.
            ...pricedWithParts('claude-opus-4-8[1m]', {
                input_tokens: 62100, output_tokens: 14900, cache_read_input_tokens: 41200000,
                cache_creation_input_tokens: 1800000, cache_creation_5m_input_tokens: 1200000, cache_creation_1h_input_tokens: 600000,
            }, {
                'general-purpose': {
                    input_tokens: 31000, output_tokens: 22000, cache_read_input_tokens: 64000000,
                    cache_creation_input_tokens: 2600000, cache_creation_5m_input_tokens: 0, cache_creation_1h_input_tokens: 2600000,
                },
                Explore: {
                    input_tokens: 8000, output_tokens: 3100, cache_read_input_tokens: 9000000,
                    cache_creation_input_tokens: 400000, cache_creation_5m_input_tokens: 0, cache_creation_1h_input_tokens: 400000,
                },
            }, {
                'debug-gpu': {
                    input_tokens: 51000, output_tokens: 31000, cache_read_input_tokens: 92000000,
                    cache_creation_input_tokens: 3600000, cache_creation_5m_input_tokens: 600000, cache_creation_1h_input_tokens: 3000000,
                },
            }, 14),
        }),

        // A background workflow. Its badge shows the run's total agent count (12),
        // read from the workflow journal - stable across the fan-out phases where
        // no single agent is momentarily running, so the row no longer flickers
        // between "Background" and "Idle". The turn itself ended (end_turn), yet
        // the still-active workflow keeps it reading as "Background".
        rawSession({
            session_id: 'h3f', short_name: 'helios-shader-audit', pid: 30980, entrypoint: 'claude-vscode', host: 'VS Code',
            title: 'Deep-research the shader hot-reload regression', context_tokens: 270000, permission_mode: 'auto',
            subagents_running: 6,
            subagents_labels: [
                'workflow-subagent', 'workflow-subagent', 'workflow-subagent',
                'workflow-subagent', 'workflow-subagent', 'workflow-subagent',
            ],
            workflows: [{ run_id: 'wf_a63b7dde', total: 12, done: 4, active: true }],
            // Running under a dollar budget that is nearly spent.
            budget_used: 41, budget_total: 50,
            age_seconds: 34,
            ...priced('claude-opus-4-8[1m]', {
                input_tokens: 38000, output_tokens: 8200, cache_read_input_tokens: 28000000,
                cache_creation_input_tokens: 1100000, cache_creation_5m_input_tokens: 700000, cache_creation_1h_input_tokens: 400000,
            }),
        }),

        // A background session: started with `claude --bg`, it runs under the
        // agent daemon with no terminal and no window, so it shows "Background"
        // instead of a CLI marker and its row is not a click-to-focus target.
        // Its handle is the attach command in the row menu. Unlike a VS Code
        // session it does report a native status, which is what "idle" is here.
        rawSession({
            session_id: 'h5b', short_name: 'helios-nightly-bake', pid: 44120,
            kind: 'bg', entrypoint: 'cli', job_id: '95dc95aa', native_status: 'idle',
            title: 'Bake the irradiance probes overnight', permission_mode: 'bypassPermissions',
            last_entry_kind: 'assistant', last_stop_reason: 'end_turn',
            age_seconds: 1870,
            ...priced('claude-haiku-4-5', {
                input_tokens: 9800, output_tokens: 2600, cache_read_input_tokens: 4100000,
                cache_creation_input_tokens: 220000, cache_creation_5m_input_tokens: 220000,
            }),
        }),

        // A session that switched models mid-run - shows the model column's "(+)".
        rawSession({
            session_id: 'h4d', short_name: 'helios-renderer-2f', pid: 21030, entrypoint: 'claude-vscode', host: 'VS Code',
            title: 'Retune the importance sampler across models', permission_mode: 'default',
            last_entry_kind: 'assistant', last_stop_reason: 'end_turn', age_seconds: 3080,
            // Its one-hour cache is in its last minutes: the entry's bar turns amber.
            cache_ttl_seconds: 3600, cache_expires_in_seconds: 520,
            last_reply: '## Importance sampler retuned\n\nThe variance dropped on every scene but the glossy one:\n\n'
                + '| Scene | Before | After |\n|---|--:|--:|\n| Cornell box | 0.041 | 0.034 |\n| Sponza | 0.052 | 0.046 |\n'
                + '| Glossy spheres | 0.090 | 0.088 |\n\n- The **MIS weights** now use the power heuristic\n'
                + '- `--spp 64` stays the default\n\n```glsl\nfloat w = pdfA * pdfA / (pdfA * pdfA + pdfB * pdfB);\n```\n\n'
                + 'Shall I start on the glossy pass next?',
            work_intervals: [[6900, 6000], [5500, 3080]],
            lines_added: 64, lines_removed: 52, files_edited: 3,
            model_id: 'claude-opus-4-8[1m]', effort: 'max', speed: 'fast',
            usage: {
                input_tokens: 3600, output_tokens: 244000, cache_read_input_tokens: 512000000,
                cache_creation_input_tokens: 24000000, cache_creation_5m_input_tokens: 9000000, cache_creation_1h_input_tokens: 15000000,
            },
            usage_by_model: {
                'claude-opus-4-8[1m]': { input_tokens: 2000, output_tokens: 180000, cache_read_input_tokens: 380000000, cache_creation_input_tokens: 15000000, cache_creation_5m_input_tokens: 6000000, cache_creation_1h_input_tokens: 9000000 },
                'claude-fable-5': { input_tokens: 1400, output_tokens: 58000, cache_read_input_tokens: 120000000, cache_creation_input_tokens: 8000000, cache_creation_5m_input_tokens: 2800000, cache_creation_1h_input_tokens: 5200000 },
                'claude-sonnet-5': { input_tokens: 200, output_tokens: 6000, cache_read_input_tokens: 12000000, cache_creation_input_tokens: 1000000, cache_creation_5m_input_tokens: 200000, cache_creation_1h_input_tokens: 800000 },
            },
            model_timeline: [
                { time: '2026-07-11T09:25:21Z', model: 'claude-opus-4-8[1m]' },
                { time: '2026-07-11T11:08:48Z', model: 'claude-fable-5' },
                { time: '2026-07-11T14:58:11Z', model: 'claude-sonnet-5' },
                { time: '2026-07-11T16:30:42Z', model: 'claude-opus-4-8[1m]' },
            ],
            // A session long enough to have outlived two CLI updates: its own
            // "+N" badge dates each version, next to the model's, and names
            // where each run was written from (started in a terminal, carried
            // on in VS Code).
            cli_version: '2.1.228',
            cli_timeline: [
                { time: '2026-07-11T09:25:21Z', version: '2.1.224', entrypoint: 'cli' },
                { time: '2026-07-11T13:41:02Z', version: '2.1.226', entrypoint: 'claude-vscode' },
                { time: '2026-07-11T17:12:35Z', version: '2.1.228', entrypoint: 'claude-vscode' },
            ],
        }),

        // A turn the user stopped: its own yellow "Interrupted" status. The two
        // subagents it was running die with the interrupt, so their badge is
        // suppressed (never shown next to an interrupted session).
        rawSession({
            session_id: 'h5e', short_name: 'helios-renderer-9a', pid: 26744, entrypoint: 'claude-vscode', host: 'VS Code',
            title: 'Refactor the BVH builder for wide nodes', context_tokens: 830000, permission_mode: 'default',
            last_entry_kind: 'user_interrupt', last_stop_reason: null,
            subagents_running: 2, subagents_labels: ['Benchmark the 8-wide traversal kernel', 'Port the SAH split to SoA'],
            age_seconds: 320,
            cache_ttl_seconds: 3600, cache_expires_in_seconds: 3280,
            ...priced('claude-opus-4-8[1m]', {
                input_tokens: 28800, output_tokens: 6400, cache_read_input_tokens: 19600000,
                cache_creation_input_tokens: 720000, cache_creation_5m_input_tokens: 520000, cache_creation_1h_input_tokens: 200000,
            }),
        }),

        // A turn that stopped when the account hit its usage/session limit: its
        // own orange "Usage limit reached" status. Nothing is running and the
        // model cannot continue until the limit resets, so it is never mistaken
        // for a still-"Working" session. The last real model is still shown.
        rawSession({
            session_id: 'h6f', short_name: 'helios-renderer-d4', pid: 28190, entrypoint: 'claude-vscode', host: 'VS Code',
            title: 'Vectorize the tone-mapping pass', context_tokens: 350000, permission_mode: 'default',
            last_entry_kind: 'api_error', last_stop_reason: 'stop_sequence', api_error_kind: 'rate_limit', api_error_status: 429,
            api_error_detail: "You've hit your session limit - resets 11:30pm (Europe/Berlin)",
            age_seconds: 5400,
            cache_ttl_seconds: 3600, cache_expires_in_seconds: -1800,
            ...priced('claude-opus-4-8[1m]', {
                input_tokens: 52300, output_tokens: 11800, cache_read_input_tokens: 34700000,
                cache_creation_input_tokens: 1300000, cache_creation_5m_input_tokens: 900000, cache_creation_1h_input_tokens: 400000,
            }),
        }),

        // --- Aurora - collaborative CRDT engine (real-time presence) ---
        rawSession({
            session_id: 'a1d', short_name: 'aurora-realtime-34', pid: 18204, cwd: 'D:\\Projects\\aurora-realtime',
            entrypoint: 'claude-vscode', host: 'VS Code',
            title: 'Redesign the presence protocol as binary frames', context_tokens: 95000, permission_mode: 'plan',
            last_stop_reason: 'tool_use', pending_tool: true, last_tool_name: 'ExitPlanMode',
            artifact_count: 3,
            age_seconds: 22,
            ...priced('claude-opus-4-8[1m]', {
                input_tokens: 12300, output_tokens: 3400, cache_read_input_tokens: 8900000,
                cache_creation_input_tokens: 640000, cache_creation_5m_input_tokens: 640000, cache_creation_1h_input_tokens: 0,
            }),
        }),
        rawSession({
            session_id: 'a2e', short_name: 'aurora-realtime-9f', pid: 22976, cwd: 'D:\\Projects\\aurora-realtime',
            worktree_cwd: 'D:\\Projects\\aurora-realtime\\.claude\\worktrees\\cursor-drift', worktree_branch: 'wt/cursor-drift',
            entrypoint: 'cli', host: 'Windows Terminal', via_cli: true,
            title: 'Fix cursor drift on high-latency connections',
            last_entry_kind: 'assistant', last_stop_reason: 'end_turn',
            age_seconds: 4300,
            // Idle past its one-hour cache: the entry says what the next prompt
            // pays to write the context again.
            context_tokens: 640000, cache_ttl_seconds: 3600, cache_expires_in_seconds: -700,
            ...priced('claude-sonnet-5', {
                input_tokens: 28700, output_tokens: 6100, cache_read_input_tokens: 19400000,
                cache_creation_input_tokens: 820000, cache_creation_5m_input_tokens: 300000, cache_creation_1h_input_tokens: 520000,
            }),
        }),
        rawSession({
            session_id: 'a3f', short_name: 'aurora-realtime-4f', pid: 27640, cwd: 'D:\\Projects\\aurora-realtime',
            entrypoint: 'claude-vscode', host: 'VS Code',
            has_transcript: false, has_activity: false, last_entry_kind: null, last_stop_reason: null, age_seconds: 15,
        }),

        // --- Nimbus - distributed edge API gateway ---
        rawSession({
            session_id: 'n1g', short_name: 'nimbus-gateway-1c', pid: 15188, cwd: 'D:\\Projects\\nimbus-gateway',
            entrypoint: 'cli', host: 'PowerShell', via_cli: true,
            title: 'Implement adaptive token-bucket rate limiting', permission_mode: 'default',
            native_status: 'busy', last_entry_kind: 'assistant', last_stop_reason: 'tool_use',
            pending_tool: true, last_tool_name: 'Bash',
            child_count: 1, child_processes: [{ pid: 15342, parent: 0, name: 'node.exe', age_seconds: 46 }],
            // A hook that keeps failing without blocking - worth a look at its configuration.
            hook_errors: [
                { hook: 'PostToolUse:Bash', exit_code: 7, count: 12, message: 'eslint: 3 problems (2 errors, 1 warning)' },
                { hook: 'UserPromptSubmit', exit_code: 7, count: 2, message: 'ticket key missing in branch name' },
            ],
            current_tool: { tool: 'Bash', text: 'npm test -- --runInBand', detail: 'Run the gateway tests', questions: [] },
            current_tool_age_seconds: 47, turn_open_seconds: 380,
            work_intervals: [[3000, 2400], [2000, 1500]],
            lines_added: 188, lines_removed: 41, files_edited: 6,
            age_seconds: 4,
            ...priced('claude-sonnet-5', {
                input_tokens: 21500, output_tokens: 4300, cache_read_input_tokens: 14100000,
                cache_creation_input_tokens: 560000, cache_creation_5m_input_tokens: 560000, cache_creation_1h_input_tokens: 0,
            }),
        }),
        rawSession({
            session_id: 'n2h', short_name: 'nimbus-gateway-8a', pid: 20132, cwd: 'D:\\Projects\\nimbus-gateway',
            entrypoint: 'cli', host: 'Windows Terminal', via_cli: true,
            title: 'Wire mTLS between edge nodes', context_tokens: 240000, permission_mode: 'default',
            last_entry_kind: 'user_text', last_stop_reason: 'end_turn',
            native_status: 'waiting', waiting_for: 'permission prompt',
            age_seconds: 11,
            // Open since before the last CLI update, so it is still running the
            // older version while everything else has moved on - the case the
            // version column exists for. No "+N" badge: it never switched, it
            // stayed - which is what the update badge points out instead.
            cli_version: '2.1.223', process_version: '2.1.223',
            cli_timeline: [{ time: '2026-07-11T08:12:44Z', version: '2.1.223' }],
            ...priced('claude-opus-4-8[1m]', {
                input_tokens: 9800, output_tokens: 1900, cache_read_input_tokens: 4200000,
                cache_creation_input_tokens: 310000, cache_creation_5m_input_tokens: 310000, cache_creation_1h_input_tokens: 0,
            }),
        }),

        // --- Cipher - zero-knowledge secrets vault ---
        rawSession({
            session_id: 'c1i', short_name: 'cipher-vault-2d', pid: 12704, cwd: 'D:\\Projects\\cipher-vault',
            entrypoint: 'cli', host: 'Windows Terminal', via_cli: true,
            title: 'Constant-time comparison audit', alive: false,
            last_entry_kind: 'assistant', last_stop_reason: 'end_turn',
            age_seconds: 10800,
            ...priced('claude-haiku-4-5-20251001', {
                input_tokens: 34600, output_tokens: 7800, cache_read_input_tokens: 22700000,
                cache_creation_input_tokens: 900000, cache_creation_5m_input_tokens: 400000, cache_creation_1h_input_tokens: 500000,
            }),
        }),
        rawSession({
            session_id: 'c2j', short_name: 'cipher-vault-a5', pid: 29456, cwd: 'D:\\Projects\\cipher-vault',
            entrypoint: 'claude-vscode', host: 'VS Code',
            title: 'Sweep Argon2id memory-hardness parameters', permission_mode: 'acceptEdits',
            // Its turn is over; two commands it left running bring it back, and its answer links another session.
            child_count: 2, mentions: ['n1g'],
            background_tasks: [
                { label: 'Sweep progress', age_seconds: 610, expires_in_seconds: 1190 },
                { label: 'Wait for 16 GB of free memory, then run the 4 GiB sweep', age_seconds: 340, expires_in_seconds: null },
            ],
            age_seconds: 27,
            ...priced('claude-fable-5', {
                input_tokens: 17200, output_tokens: 3600, cache_read_input_tokens: 11500000,
                cache_creation_input_tokens: 480000, cache_creation_5m_input_tokens: 480000, cache_creation_1h_input_tokens: 0,
            }),
        }),

        // --- Orbital Sim - N-body orbital mechanics sim (running inside WSL) ---
        // A WSL session: its process lives inside the Ubuntu distribution, not on
        // Windows, so the host column names the distro instead of a detected
        // terminal - shows as "Ubuntu (WSL) › CLI" with a tooltip explaining that
        // its files are read over \\wsl.localhost and nothing is ever executed
        // inside the distribution.
        rawSession({
            session_id: '6f2b9a3c-1d4e-4a8f-9c2b-7e1f5a0d3b6c', short_name: 'orbital-sim-4c', pid: 4242,
            cwd: '/home/dev/projects/orbital-sim', origin: 'wsl:Ubuntu', origin_label: 'Ubuntu',
            entrypoint: 'cli', via_cli: true,
            title: 'Parallelize the N-body force solver across cores', permission_mode: 'default',
            last_entry_kind: 'assistant', last_stop_reason: 'end_turn',
            age_seconds: 96,
            // Still warm: the entry counts down the time its cache has left.
            cache_ttl_seconds: 3600, cache_expires_in_seconds: 3504,
            ...priced('claude-sonnet-5', {
                input_tokens: 14200, output_tokens: 3100, cache_read_input_tokens: 9800000,
                cache_creation_input_tokens: 420000, cache_creation_5m_input_tokens: 420000, cache_creation_1h_input_tokens: 0,
            }),
        }),
    ],
};

// --- process panel preview (get_process_stats / get_tasks / read_task_output) ---
//
// The panel polls these once a second while it is open. Values here are INVENTED
// and driven off the wall clock so the browser preview feels live (Date.now and
// Math.random are fine in a browser preview, unlike workflow scripts); a thunk is
// called on each poll. Keyed exactly like the real bridge: process stats by pid,
// tasks by session id, output by task id.
const __secs = () => Math.floor(Date.now() / 1000);
const __wiggle = (base, spread) => Math.max(0, base + (Math.random() - 0.5) * spread);
const __ramp = (span) => __secs() % span;

window.__MOCK_PROC_STATS__ = {
    // helios-renderer-7e: a CMake build feeding a live viewer.
    13360: () => ([
        { pid: 21804, name: 'cmake.exe', cpu: __wiggle(38, 22), rss: 214 * 1024 * 1024, uptime: 6 + __ramp(600), gpu: 0, io: __wiggle(6e6, 4e6) },
        { pid: 22190, name: 'helios-viewer.exe', cpu: __wiggle(12, 8), rss: 486 * 1024 * 1024, uptime: 6 + __ramp(600), gpu: __wiggle(31, 12), io: 0 },
    ]),
    // helios-renderer-c1: a single long-running test binary.
    30512: () => ([
        { pid: 18664, name: 'helios-tests.exe', cpu: __wiggle(64, 20), rss: 158 * 1024 * 1024, uptime: 12 + __ramp(600), gpu: __wiggle(6, 3), io: __wiggle(2e6, 1e6) },
    ]),
    // cipher-vault: an Argon2 sweep running under WSL - the Windows-side relays
    // read as idle, and the real load shows up as the shared WSL2-VM row.
    29456: () => ([
        { pid: 27200, name: 'wsl.exe', cpu: 0, rss: 13 * 1024 * 1024, uptime: 27 + __ramp(600) },
        { pid: 27210, name: 'bash.exe', cpu: 0, rss: 8 * 1024 * 1024, uptime: 27 + __ramp(600) },
        { pid: 9000, name: 'vmmemWSL', cpu: __wiggle(180, 40), rss: 7.3 * 1024 * 1024 * 1024, uptime: null, kind: 'wsl_vm' },
    ]),
};

// --- resource usage preview (get_resource_usage) ---
//
// INVENTED figures for the Load grouping, the detail's figures and the list's
// load notes, jittered per poll like the process panel above. Processor figures
// are percent of one core, as the bridge reports them; `cores` scales them.
const __MB = 1024 * 1024;
const __GB = 1024 * __MB;
const __sessionLoad = (pid, cpu, memory, io, gpu, processes, origin) => ({
    origin: origin || 'local', pid: pid, cpu: __wiggle(cpu, cpu * 0.4), memory: memory, io: __wiggle(io, io * 0.6),
    gpu: gpu === null ? null : __wiggle(gpu, gpu * 0.5), gpu_memory: gpu ? 640 * __MB : 0, processes: processes,
});
window.__MOCK_RESOURCE_USAGE__ = {
    report: () => ({
        cores: 32,
        io_kind: 'io',
        gpu: true,
        system: {
            cpu: __wiggle(1480, 260), memory_used: 71 * __GB, memory_total: 126 * __GB, gpu: __wiggle(34, 14), disk: __wiggle(38 * __MB, 30 * __MB),
            network: [
                { name: 'Ethernet', rx: 0, tx: 0 },
                { name: 'WLAN', rx: __wiggle(1.6 * __MB, 1.2 * __MB), tx: __wiggle(220 * 1024, 160 * 1024) },
            ],
        },
        sessions: [
            __sessionLoad(13360, 420, 2.9 * __GB, 18 * __MB, 31, 9),
            __sessionLoad(30512, 205, 1.2 * __GB, 2.4 * __MB, 6, 4),
            __sessionLoad(29456, 4, 310 * __MB, 12 * 1024, 0, 3),
            __sessionLoad(24880, 3, 280 * __MB, 4 * 1024, 0, 2),
            __sessionLoad(27140, 38, 460 * __MB, 900 * 1024, 0, 5),
            __sessionLoad(30980, 12, 390 * __MB, 60 * 1024, 0, 3),
            __sessionLoad(21030, 1, 240 * __MB, 0, 0, 2),
            __sessionLoad(26744, 1, 255 * __MB, 0, 0, 2),
            __sessionLoad(28190, 0.5, 230 * __MB, 0, 0, 2),
            __sessionLoad(18204, 2, 270 * __MB, 0, 0, 2),
            __sessionLoad(22976, 9, 340 * __MB, 120 * 1024, 0, 3),
            __sessionLoad(27640, 1, 250 * __MB, 0, 0, 2),
            __sessionLoad(15188, 64, 610 * __MB, 1.1 * __MB, 0, 4),
            __sessionLoad(20132, 1, 220 * __MB, 0, 0, 2),
            __sessionLoad(12704, 0.5, 210 * __MB, 0, 0, 2),
            __sessionLoad(4242, 140, 1.4 * __GB, 0, null, 6, 'wsl:Ubuntu'),
        ],
        others: {
            cpu: __wiggle(380, 90), memory: 38 * __GB, io: __wiggle(9 * __MB, 6 * __MB), gpu: __wiggle(12, 6), gpu_memory: 3 * __GB, processes: 512,
            orphans: [
                {
                    pid: 26424, name: 'bash.exe', cwd: 'D:\\Projects\\helios-renderer', command: 'bash.exe scripts/gate.sh --all',
                    cpu: __wiggle(1150, 200), memory: 9.4 * __GB, io: __wiggle(12 * __MB, 6 * __MB), gpu: 0, gpu_memory: 0, processes: 18,
                },
                {
                    pid: 41052, name: 'tail.exe', cwd: 'D:\\Projects\\aurora-realtime',
                    command: 'tail.exe -f C:/Temp/claude/aurora-realtime/a2e/tasks/b7q2.output',
                    cpu: 0, memory: 3 * __MB, io: 0, gpu: 0, gpu_memory: 0, processes: 1,
                },
            ],
            top: [
                { pid: 6912, name: 'antivirus.exe', cpu: __wiggle(110, 40), memory: 700 * __MB, io: 1.4 * __MB, gpu: 0 },
                { pid: 2808, name: 'dwm.exe', cpu: __wiggle(30, 10), memory: 280 * __MB, io: 0, gpu: __wiggle(8, 4) },
                { pid: 4, name: 'system', cpu: __wiggle(50, 20), memory: 20 * 1024, io: 0, gpu: 0 },
            ],
        },
    }),
};

// Claude Desktop's groups (get_desktop_groups): one group of three sessions, and
// three archived sessions - one still running (it keeps its place, marked), one
// that ended and one past session, which both go to "Archived".
window.__MOCK_DESKTOP_GROUPS__ = {
    groups: [{ id: 'grp-active', name: 'Actief', order: 0, collapsed: false }],
    members: { h1a: 'grp-active', h2p: 'grp-active', h3c: 'grp-active' },
    archived: ['h4d', 'c1i', 'bbbbbbbb-1111-2222-3333-444444444444'],
    starred: ['6f2b9a3c-1d4e-4a8f-9c2b-7e1f5a0d3b6c'],
    // h2p was started from h1a, h3c forked from it.
    lineage: [{ session: 'h2p', parent: 'h1a', kind: 'started' }, { session: 'h3c', parent: 'h1a', kind: 'forked' }],
};

// Where each directory's work stands in git, keyed by the directory (get_git_overview).
window.__MOCK_GIT_OVERVIEW__ = {
    'D:\\Projects\\helios-renderer': {
        branch: 'feat/restir-denoiser', detached: false, upstream: 'origin/feat/restir-denoiser', upstream_gone: false, ahead: 2, behind: 0,
        on_remote: true, default_branch: 'main', unmerged: 9, changes_in_default: null, changed: 4, untracked: 1,
        fetched_at: Date.now() / 1000 - 1500,
    },
    'D:\\Projects\\aurora-realtime\\.claude\\worktrees\\cursor-drift': {
        branch: 'wt/cursor-drift', detached: false, upstream: 'origin/wt/cursor-drift', upstream_gone: true, ahead: null, behind: 0,
        on_remote: false, default_branch: 'main', unmerged: 3, changes_in_default: true, changed: 0, untracked: 0,
        fetched_at: Date.now() / 1000 - 600,
    },
    'D:\\Projects\\nimbus-gateway': {
        branch: 'spike/mtls', detached: false, upstream: '', upstream_gone: false, ahead: null, behind: 0,
        on_remote: false, default_branch: 'main', unmerged: 5, changes_in_default: null, changed: 0, untracked: 0,
        fetched_at: Date.now() / 1000 - 7200,
    },
    'D:\\Projects\\cipher-vault': {
        branch: 'main', detached: false, upstream: 'origin/main', upstream_gone: false, ahead: 0, behind: 3,
        on_remote: true, default_branch: 'main', unmerged: null, changes_in_default: null, changed: 0, untracked: 0,
        fetched_at: Date.now() / 1000 - 300,
    },
};

// How a selected process was started, keyed by its pid (get_process_details).
window.__MOCK_PROCESS_DETAILS__ = {
    21804: {
        pid: 21804, command_line: ['C:\\Program Files\\CMake\\bin\\cmake.exe', '--build', 'build', '--target', 'helios-viewer', '--parallel', '16'],
        command_line_clipped: false, executable: 'C:\\Program Files\\CMake\\bin\\cmake.exe', cwd: 'D:\\Projects\\helios-renderer',
        started_at: Date.now() / 1000 - 368, threads: 6,
    },
    22190: {
        pid: 22190, command_line: ['D:\\Projects\\helios-renderer\\build\\bin\\helios-viewer.exe', '--scene', 'scenes/sponza dense.json', '--hot-reload'],
        command_line_clipped: false, executable: 'D:\\Projects\\helios-renderer\\build\\bin\\helios-viewer.exe',
        cwd: 'D:\\Projects\\helios-renderer', started_at: Date.now() / 1000 - 366, threads: 23,
    },
};

window.__MOCK_TASKS__ = {
    h2b: [
        { id: 'a7f3k9', size: 4200, age: 1, label: 'Build spectral upsampling in the background' },
    ],
    h3c: [
        { id: 'r1n8xq', size: 91800, age: 2, label: 'Run the ReSTIR frame regression suite', tests: { runner: 'pytest', passed: 182, failed: 3, skipped: 1 } },
        { id: 'w2k5vt', size: 640, age: 420, label: 'Warm up the shader cache' },
    ],
    c2j: [
        { id: 'b3n1lm', size: 12600, age: 0, label: 'Sweep Argon2id memory-hardness parameters' },
    ],
};

window.__MOCK_TASK_OUTPUT__ = {
    a7f3k9: () => [
        '-- 3rdparty/ --',
        '[  8%] Building CXX object src/spectral/upsample.cpp.o',
        '[ 12%] Building CXX object src/spectral/brdf.cpp.o',
        '[ 17%] Building CXX object src/restir/reservoir.cpp.o',
        '[ ' + (20 + __ramp(40)) + '%] Building CXX object src/restir/denoise.cpp.o',
    ].join('\n'),
    r1n8xq: () => [
        // ANSI SGR codes so the preview shows the console's colorization.
        '\x1b[1m== native edge264 MT (-kb) ==\x1b[0m',
        '\x1b[32mPASS\x1b[0m  \x1b[33mUNSUPPORTED\x1b[0m  \x1b[31mFAIL\x1b[0m',
        'seq  frame  0  Yhash=ad56e60a1ea1a6c2  \x1b[32mOK\x1b[0m',
        'seq  frame  1  Yhash=b5bc2ac56f81ef12  \x1b[32mOK\x1b[0m',
        '  [prefix_base] MVCRP_2: ' + (120 + __ramp(130)) + '/250 frames…',
    ].join('\n'),
    w2k5vt: 'setup complete.\nwaiting for input…\n',
    b3n1lm: () => [
        'argon2id  m=262144  t=3  p=4',
        'hash: 41.2 ms  (target < 50 ms)',
        'sweep ' + (14 + __ramp(18)) + '/32 parameter sets done',
    ].join('\n'),
};

// Sessions whose row menu should offer "Show scratchpad in file manager" - a
// non-empty path is all the check needs (showing it is a no-op without a bridge).
window.__MOCK_SCRATCHPADS__ = {
    h2b: 'D:\\Projects\\helios-renderer\\.scratch',
    h3c: 'D:\\Projects\\helios-renderer\\.scratch',
    c2j: 'D:\\Projects\\cipher-vault\\.scratch',
};

// Same for "Show transcript in file manager": the sessions that already wrote a
// transcript. A couple of rows deliberately have one without a scratchpad, so
// the preview shows the menu in both shapes.
window.__MOCK_TRANSCRIPTS__ = {
    h2b: 'C:\\Users\\dev\\.claude\\projects\\D--Projects-helios-renderer\\h2b.jsonl',
    h3c: 'C:\\Users\\dev\\.claude\\projects\\D--Projects-helios-renderer\\h3c.jsonl',
    a1d: 'C:\\Users\\dev\\.claude\\projects\\D--Projects-aurora-realtime\\a1d.jsonl',
    c2j: 'C:\\Users\\dev\\.claude\\projects\\D--Projects-cipher-vault\\c2j.jsonl',
    'aaaaaaaa-1111-2222-3333-444444444444': 'C:\\Users\\dev\\.claude\\projects\\D--Projects-helios-renderer\\aaaaaaaa-1111-2222-3333-444444444444.jsonl',
};

// Past, non-live sessions - the on-demand history listing (get_history). All are
// dead (alive:false, is_history:true), and like history.py's records they carry
// their cost but none of the fields only a live session's full scan or registry
// record supplies. filters.js loads these only when the Older filter is enabled.
// Their ages deliberately straddle the filter's window options (hours to a month),
// so switching the range in the preview visibly changes the listing - and the
// default 24 h window is never empty.
function historySession(overrides) {
    return rawSession(Object.assign({
        alive: false, is_history: true, pid: null, host: null, entrypoint: null,
        last_entry_kind: null, last_stop_reason: null, permission_mode: null,
        usage: {}, usage_by_model: {}, process_age_seconds: null,
        process_version: null, installed_version: null, effort: null, speed: null,
        context_tokens: null, context_window: null, files_edited: 0, compactions: 0,
        // A history record is read from its tail only, so the version it ended on
        // is known but its upgrade history is not - matching history.py.
        cli_timeline: [],
    }, overrides));
}

window.__MOCK_HISTORY__ = [
    historySession({
        session_id: 'aaaaaaaa-1111-2222-3333-444444444444', short_name: 'aaaaaaaa',
        cwd: 'D:\\Projects\\helios-renderer', title: 'Prototype the wavefront path-tracing loop',
        ...priced('claude-opus-4-8[1m]', { input_tokens: 42000, output_tokens: 61000, cache_read_input_tokens: 3800000, cache_creation_input_tokens: 240000 }),
        age_seconds: 9000,
    }),
    historySession({
        session_id: 'bbbbbbbb-1111-2222-3333-444444444444', short_name: 'bbbbbbbb',
        cwd: 'D:\\Projects\\helios-renderer', title: 'First pass at the material system',
        ...priced('claude-sonnet-5', { input_tokens: 18000, output_tokens: 22000, cache_read_input_tokens: 900000, cache_creation_input_tokens: 85000 }),
        age_seconds: 172800,
    }),
    historySession({
        session_id: 'cccccccc-1111-2222-3333-444444444444', short_name: 'cccccccc',
        cwd: 'D:\\Projects\\atlas-cli', title: 'Scaffold the argument parser',
        model_id: 'claude-haiku-4-5', age_seconds: 1209600,
        // Two weeks old, so it ran on a CLI several releases back - the case the
        // version column is actually worth its width for.
        cli_version: '2.1.207',
    }),
    historySession({
        session_id: 'dddddddd-1111-2222-3333-444444444444', short_name: 'dddddddd',
        cwd: 'D:\\Projects\\atlas-cli', title: null, age_seconds: 2592000,
    }),
];

// --- uncommitted changes preview (get_git_status), by session id ---
window.__MOCK_GIT__ = {
    h1a: {
        branch: 'feature/spectral-upsampling', upstream: 'origin/feature/spectral-upsampling', ahead: 2, behind: 0,
        changed: 5, untracked: 1, added: 318, removed: 74, edited_total: 9, edited_uncommitted: 5,
        files: [
            { path: 'src/brdf/sampler.cpp', status: 'M', added: 182, removed: 40, edited: true },
            { path: 'src/brdf/sampler.h', status: 'M', added: 12, removed: 3, edited: true },
            { path: 'src/spectral/upsample.cpp', status: '??', added: null, removed: null, edited: true },
            { path: 'src/spectral/tables.inc', status: 'M', added: 96, removed: 22, edited: true },
            { path: 'tests/brdf_test.cpp', status: 'M', added: 28, removed: 9, edited: true },
            { path: 'CMakeLists.txt', status: 'M', added: 0, removed: 0, edited: false },
        ],
    },
    h4d: {
        branch: 'main', upstream: 'origin/main', ahead: 0, behind: 3,
        changed: 0, untracked: 0, added: 0, removed: 0, edited_total: 3, edited_uncommitted: 0, files: [],
    },
};

// One file's diff (get_git_diff), by path; any other file shows none.
window.__MOCK_GIT_DIFF__ = {
    'src/brdf/sampler.h': {
        path: 'src/brdf/sampler.h', truncated: false,
        diff: 'diff --git a/src/brdf/sampler.h b/src/brdf/sampler.h\nindex 3f2a1c0..8b9d4e2 100644\n'
            + '--- a/src/brdf/sampler.h\n+++ b/src/brdf/sampler.h\n'
            + '@@ -12,9 +12,18 @@ namespace helios::brdf {\n'
            + ' struct SampleResult {\n     Vec3 direction;\n-    float pdf;\n+    float pdf = 0.0f;\n+    Spectrum weight;\n };\n \n'
            + '-SampleResult sample(const Material& m, Vec3 wo, Vec2 u);\n'
            + '+SampleResult sample(const Material& m, Vec3 wo, Vec2 u, const SpectralBasis& basis);\n'
            + '+\n+// Upsamples an RGB albedo into the sampler\'s spectral basis.\n'
            + '+Spectrum upsample(const Rgb& albedo, const SpectralBasis& basis);\n'
            + ' \n } // namespace helios::brdf\n',
    },
};

// What a subagent's details read on a click - its task, its result and its
// steps - and a session's own newest steps, by agent id and session id. The
// times are relative to now, as the real ones would be.
function __mockStep(id, tool, input, result, offsetSeconds, durationSeconds, extra) {
    const at = Date.now() / 1000 - offsetSeconds;
    return Object.assign({
        kind: 'call', id: id, tool: tool, input: input, result: result, error: false, outcome: '', exit_code: null,
        at: at, result_at: result === null ? null : at + durationSeconds,
    }, extra || {});
}

window.__MOCK_AGENT_TEXTS__ = {
    e1: {
        task: '## Bisect the GPU fence deadlock\n\nReproduce the hot-reload race with a forced reload every frame, then '
            + 'bisect between frame **1200** and **1600** until the first frame whose fence never signals.\n\n'
            + '- Use `helios-tests --filter reload`\n- Report the frame number and the last command buffer submitted',
        result: '',
        steps: [
            { kind: 'text', text: 'Starting with a forced reload every frame.', at: Date.now() / 1000 - 420 },
            __mockStep('s1', 'Bash', { command: 'helios-tests --filter reload --frames 1200..1600', description: 'Run the reload suite' },
                'Exit code 1\nFAILED reload_fence (frame 1417): fence 0x2f never signalled', 410, 38.2,
                { error: true, outcome: 'failed', exit_code: 1 }),
            __mockStep('s2', 'Grep', { pattern: 'vkWaitForFences', path: 'src/vk' }, 'src/vk/queue.cpp:212\nsrc/vk/reload.cpp:88', 360, 0.3),
            __mockStep('s3', 'Bash', { command: 'git bisect run helios-tests --filter reload', description: 'Bisect the regression' },
                null, 3, 0),
        ],
    },
    p1: {
        task: 'Outline a fix for the pipeline-cache invalidation race, in at most five steps.',
        result: '1. Take the cache lock before the reload swaps the pipeline layout\n2. Bump the generation counter after the swap\n'
            + '3. Reject cached pipelines from an older generation\n4. Add a regression test that reloads mid-frame\n5. Document the ordering',
        steps: [
            __mockStep('q1', 'Read', { file_path: 'src/vk/pipeline_cache.cpp' }, '// pipeline cache ...', 1100, 0.1),
            __mockStep('q2', 'Read', { file_path: 'src/vk/reload.cpp' }, '// hot reload ...', 1090, 0.1),
            { kind: 'text', text: 'The swap happens outside the lock - that is the race.', at: Date.now() / 1000 - 1000 },
        ],
    },
};

window.__MOCK_SESSION_ACTIVITY__ = {
    h3c: {
        partial: true,
        steps: [
            __mockStep('m1', 'Read', { file_path: 'src/vk/reload.cpp' }, '// hot reload ...', 600, 0.1),
            __mockStep('m2', 'Edit', { file_path: 'src/vk/reload.cpp', old_string: 'swap();', new_string: 'lock(); swap();' },
                'String to replace not found in file.', 140, 0.1, { error: true, outcome: 'failed' }),
            __mockStep('m3', 'Bash', { command: 'cmake --build build --target helios-tests', description: 'Rebuild the tests' },
                '[100%] Built target helios-tests', 60, 41.5),
            __mockStep('m4', 'mcp__github__get_issue', { issue: 214 }, '{"title": "Hot reload deadlocks the GPU fence"}', 900, 0.8),
        ],
    },
};

// Invented images for the media block (get_session_media / get_media_image): small gradients, never real screenshots.
window.__MOCK_MEDIA__ = {
    h1a: {
        images: [
            { id: '1200.0', at: Date.now() / 1000 - 240, origin: 'tool', tool: 'mcp__browser__browser_take_screenshot', path: '', media_type: 'image/png', bytes: 3000 },
            { id: '980.0', at: Date.now() / 1000 - 1500, origin: 'tool', tool: 'Read', path: 'D:\\Projects\\helios-renderer\\docs\\brdf-lobes.png', media_type: 'image/png', bytes: 2000 },
            { id: '640.0', at: Date.now() / 1000 - 3600, origin: 'pasted', tool: '', path: '', media_type: 'image/png', bytes: 2500 },
        ],
        files: ['D:\\Projects\\helios-renderer\\src\\brdf\\sampler.cpp', 'C:\\Users\\dev\\AppData\\Local\\Temp\\claude\\scratchpad\\lobe-report.html'],
    },
};
window.__MOCK_MEDIA_IMAGES__ = {
    '1200.0': { media_type: 'image/png', data: 'iVBORw0KGgoAAAANSUhEUgAAAUAAAADICAIAAAAWZq/8AAADXElEQVR42u3TZ06WYRiE0XcRikpTpEhTBKRbsPcuVqxYsez/nxLhW8KTO5OcydnB5Oomz/8BQnWnNn4DoQQM2QH/AkIJGAQM1AS8/hMIJWAQMFAU8C4QqptY3wVCCRiiA177AYQSMAgYKAr4OxBKwCBgoCbg1W9AKAFDcsDjq1+BUAIGAQM1Aa98AUIJGAQMFAX8GQglYBAwUBPw8g4Qqhtb3mnkr5n9X7vKBGyWHfCnRtxm1gu4VWUCNhOwgM1qAl762IjbzA4CblaZgM2yA/7QiNvMegG3qkzAZgIWsFlJwKPn3jfiNrP9tatMwGYCFrBZUcDvGnGbWS/gVpUJ2EzAAjarCXjxbSNuMzsIuFllAjYTsIDNigLebsRtZr2AW1XWnVzcbsRtZvtrV5mAzaIDXnjTiNvMDgJuVpmAzQQsYLOigF834jazXsCtKhOwWXTA868acZvZQcDNKhOwmYAFbFYS8Mj8SyCUgEHAQE3AZ18AoQQMAgaKAn4OhBIwCBioCXhuCwjVnZjbAkIJGLIDfgaEEjBEB3zmKRBKwCBgoCjgJ0AoAYOAgZKAj59+DIQSMAgYKAr4ERBKwCBgoCbg2YdAKAGDgIGigB8Aobrh2QdAqG545j4QSsAgYKAo4HtAKAGDgIGagKfvAqEEDAIGSgIemr4DhBIwCBioCXjqNhBKwCBgoCjgW0AoAYOAgZqAJ28CobrByZtAqL2AbwChBAwCBmoCPnUdCCVgEDBQFPA1IJSAQcBAScADE1eBUAIGAQNFAV8BQgkYBAzUBDx+GQglYMgOeBMIJWBIDrh/fBMI1fWPXQJCCRgEDBQFfBEIJWAQMFAT8OgFIJSAQcBAScDHRs8DoQQMAgZqAj65AYQSMGQHvA6EEjAIGKgJeGQNCCVgSA746MgaEGov4FUglIBBwEBNwCdWgFACBgEDRQEvA6EEDAIGSgI+cnwJCCVgEDBQFPA5IJSAITrg4UUglIBBwEBRwAtAKAFDcsB9wwtAqK5vaB4IJWAQMFAU8FkglIBBwEBNwINzQCgBg4CBkoAPD54BQgkYogMeOA2EEjAIGCgKeBYIJWAQMFATcP8MEErAkBzwof4ZINRewNNAKAGDgIGagI9NAaEEDAIGigKeBEIJGAQMVPgHsIY0JRYHsdAAAAAASUVORK5CYII=' },
    '980.0': { media_type: 'image/png', data: 'iVBORw0KGgoAAAANSUhEUgAAAUAAAADICAIAAAAWZq/8AAAEQ0lEQVR42u3TVdYdBRhE0R7Edff7uyQBggd3twQNHnT+bzCMb1X3rrWHUKf5984JEKr55/YIhBIwJAf89+0RCCVgSA74r9sjEErAEB3wzREI1fx5cwRCCRiSA/7j5gCEEjAIGCgJ+MnNAQjVPLk+AKGa368PQCgBg4CBkoB/uz4AoQQMyQH/erUHQgkYBAyUBPzL1R4IJWBIDvjnqz0QSsAQHfDlHgjV/HS5B0IJGJID/vFyB4QSMAgYKAn48eUOCNU8vtgBoZofLnZAKAGDgIGSgL+/2AGhBAzJAX93vgVCCRgEDJQE/O35FgglYEgO+JvzLRBKwBAd8NkWCNV8fbYFQgkYkgN+dLYBQgkYBAyUBPzwbAOEah6eboBQzVenGyCUgEHAQEnAX55ugFAChuSAvzhZA6EEDAIGSgL+/GQNhBIwJAf82ckaCCVgiA74uAZCNZ8e10AoAUNywJ8cV0AoAYOAgZKAPz6sgFAChuSAPzqsgFACBgEDJQF/eFgBoQQMyQF/sF8CoQQMAgZKAn5/vwRCCRiSA35vvwRCCRiiA94tgVDNu7slEErAkBzwO7sFEErAIGCgJOC3twsglIAhOeC3tgsglIBBwEBJwG9uF0AoAUNywG9s5kAoAUNywK9v5kAoAYOAgZKAX9vMgVAChuSAX13PgVACBgEDJQG/sp4BoQQMyQE/WM+AUM2D1QwIJWBIDvjl1QwIJWBIDvil1QwIJWAQMFAS8IvLaYn/rNWr+lXXCNgEnBzwC8tpCRdv96p+1TUCNgELWMAm4JKAn19OS7h4u1f1q64RsAk4OeDnFtMSLt7uVf2qawRsAhawgE3AJQE/u5iUcPF2r+pXXSNgE3BywPcXkxIu3u5V/aprmvvzSQkXb3nARb/qGgGbgJMDfmY+KeHi7V7Vr7pGwCbg5ICfnk9KuHi7V/WrrhGwCVjAAjYBlwT81GxcwsXbvapfdY2ATcDJAd+bjUu4eLtX9auuEbAJWMACNgGXBHx3Ni7h4u1e1a+6prk7HZdw8ZYHXPSrrmnuTMclXLzdq/pV1wjYBCxgAZuASwK+nY5KuHi7V/WrrhGwCTg54JvpqISLt3tVv+qa5mYyKuHiLQ+46FddI2ATcHLA15NRCRdv96p+1TUCNgEnB3w1GZVw8Xav6lddI2ATsIAFbAIuCfhyPCzh4u1e1a+6RsAm4OSAL8bDEi7e7lX9qmsEbAIWsIBNwCUBn4+HJVy83av6Vdc056NhCRdvecBFv+qa5mw0LOHi7V7Vr7pGwCZgAQvYBFwS8OloAIQSMCQHfDIaAKGak+EACCVgSA74OBwAoQQMyQEfhgMglIBBwEBJwPtBHwglYEgOeDfoA6EEDAIGSgLeDvpAqGbb7wOhmk2/D4QSMAgYKAl43e8BoQQMyQGv+j0gVLPq9YBQAobkgJe9HhBKwJAc8KLXA0IJGAQMVPgfKx8cPmF3dpQAAAAASUVORK5CYII=' },
    '640.0': { media_type: 'image/png', data: 'iVBORw0KGgoAAAANSUhEUgAAAPAAAAFACAIAAAANimYEAAAET0lEQVR42u3SV5LeVACE0X8HBhsMk3POOecZgzPY5P3vA+aFBdyrkkrVOl1nBV3faPqfNxBjNPX3E8QQNIIGQYOgoTTov54ghqBJC/oRYggaQUN/g/7zEWIIGkGDoKGboB8gxmjqjweIIWgEDYIGQYOgGXLQk7/fQwxBI2gQNAgaSoP+7R5iCJq0oO8ghqARNPQ36K93EEPQCBoEDd0EfQsxBE1Y0F9uIYagEfT//jVrYYI2QQvaIoOe+PWmmuutjTVpUtAmaEGboM0EbYIuDfqXm2qut1aCbtCkoC0t6Otqrrd2gq5vUtAmaEGboM06CfrzdTXXWytBN2hS0CZoQVuPg76q5nprJ+j6JgVtYUF/uqrmemsl6AZNCtoELWgTtJmgTdCFQY9/vKzmemtjTZoUtAla0CZoM0GboAVtgw76w2U111srQTdo8jnoi2qut3aCrm9S0CZoQZugzToJ+v1FNddbK0E3aFLQJmhBW4+DPq/memsn6PomBW1hQb87r+Z6ayXoBk0K2gQtaBO0maBN0IK2IQc99vasmuutjTVpUtAmaEGboM36HjT0zWjs5zOIIWjSgj6FGIJG0NDfoH86hRiCRtAgaOgm6BOIIWjCgn5zAjEEjaBB0CBoKAz6x6djiCFoBA2CBkFDadCPxxBD0KQFfQQxBI2gob9BPxxBDEEjaBA0dBP0IcQQNGFB3x9CDEEjaBA0CBoKg/7h7gBiCBpBg6BB0FAa9O0BxBA0aUHvQwxBI2gQNHQS9M0+xBA0goYeB70HMQRNWNDXexBD0AgaBA2ChsKgX1/tQgxBI2gQNAgaBM2gg77chRjPQe9ADEEjaBA0dBL0xQ7EEDSCBkFDN0FvQ4zR6/NtiCFoBA2CBkGDoBly0N+fbUEMQSNoEDQIGkqDPt2CGIImLehNiCFoBA39DfpkE2IIGkGDoKGboDcghqAJC/p4A2IIGkGDoEHQUBj0d0frEEPQCBoEDYKG0qAP1yGGoEkLeg1iCBpBg6Chk6AP1iCGoBE09DjoVYghaMKC3l+FGIJG0CBoEDQUBv1qbwViCBpBg6BB0FAa9O4KxBA0aUEvQwxBI2gQNHQS9M4yxBA0goYeB70EMQRNWNDbSxBD0AgaBA2ChsKgX24tQgxBI2gQNAgaBM2gg95chBiCJi3oBYghaAQN/Q16YwFiCBpBg6Chm6DnIcbo5fo8xBA0ggZBg6BB0Aw56G/X5iCGoBE0CBoEDaVBr85BDEGTFvQsxBA0gob+Br0yCzEEjaBB0NBN0DMQQ9CEBb08AzEEjaBB0CBoKAz6m6VpiCFoBA2CBkFDadCL0xBD0KQFPQUxBI2gQdDQSdALUxBD0Agaehz0JMQQNGFBz09CDEEjaBA0CBoKg34xNwExBI2gQdAgaBA0gw56dgJiPAc9DjEEjaBB0NBJ0DPjEEPQCBp6HPQYxBA0YUFPj0EMQSNoEDQIGgTNgP0HT1dS9yv/zwkAAAAASUVORK5CYII=' },
};

// Each failed hook of a session, whole (get_hook_failures) - invented.
window.__MOCK_HOOK_FAILURES__ = {
    n1g: [
        { at: Date.now() / 1000 - 90, event: 'PostToolUse', hook: 'PostToolUse:Bash', command: 'node .claude/hooks/lint-changed.mjs',
          exit_code: 7, duration_ms: 2150, stderr: 'eslint: 3 problems (2 errors, 1 warning)\n  src/limiter.ts:41:7  error  no-unused-vars', stdout: '',
          tool: 'Bash', tool_text: 'npm test -- --runInBand' },
        { at: Date.now() / 1000 - 1200, event: 'UserPromptSubmit', hook: 'UserPromptSubmit', command: 'node .claude/hooks/require-ticket.mjs',
          exit_code: 7, duration_ms: 80, stderr: 'ticket key missing in branch name', stdout: '', tool: '', tool_text: '' },
    ],
};
