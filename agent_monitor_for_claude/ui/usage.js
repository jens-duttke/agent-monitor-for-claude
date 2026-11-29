'use strict';

/* --- resource usage: the load view, the detail's figures, the list's notes ---

   Asks the bridge every USAGE_POLL_MS what each live session's process tree
   costs the machine (get_resource_usage) and keeps a short history of every
   figure for the curves. The Load grouping shows the machine's own figures
   over the orphaned process trees, the sessions and the busiest other
   processes, each part sorted by the column its head was last clicked to; the
   detail shows the selected session's figures, the graph and the list a short
   load note. The figures arrive as numbers
   only, and every one is drawn through logic.js. */
const USAGE_POLL_MS = 2000;

// The keys the curves of the machine and of everything outside the sessions are filed under.
const USAGE_SYSTEM_KEY = 'system';
const USAGE_OTHERS_KEY = 'others';

let usageTimer = null;

// Self-scheduling, so a slow reading never overlaps the next.
async function usageLoop() {
    clearTimeout(usageTimer);
    try {
        await refreshUsage();
    } catch (e) {
        reportUiError(e);
    }
    usageTimer = setTimeout(usageLoop, USAGE_POLL_MS);
}

async function refreshUsage() {
    const report = await callResourceUsage();
    if (!report || typeof report !== 'object') {
        return;
    }
    applyUsageReport(report);
    if (state.last) {
        render(state.last);
    }
}

// Keep the report, its figures per session and one more point of every curve.
function applyUsageReport(report) {
    state.usage = report;
    state.usageSessions = logic.usageBySession(report);
    const figures = new Map();
    for (const [key, values] of state.usageSessions) {
        figures.set(key, { cpu: values.cpu, memory: values.memory, gpu: values.gpu, io: values.io });
    }
    const system = report.system || {};
    figures.set(USAGE_SYSTEM_KEY, {
        cpu: logic.machineCpu(system.cpu, report.cores), memory: system.memory_used, gpu: system.gpu, io: system.disk,
    });
    for (const adapter of Array.isArray(system.network) ? system.network : []) {
        if (adapter && typeof adapter.name === 'string') {
            figures.set('net#' + adapter.name, { rx: adapter.rx, tx: adapter.tx });
        }
    }
    const others = report.others && typeof report.others === 'object' ? report.others : null;
    if (others) {
        const values = logic.usageFigures(others, report.cores);
        figures.set(USAGE_OTHERS_KEY, { cpu: values.cpu, memory: values.memory, gpu: values.gpu, io: values.io });
        for (const orphan of Array.isArray(others.orphans) ? others.orphans : []) {
            const orphanValues = logic.usageFigures(orphan, report.cores);
            if (orphanValues && Number.isInteger(orphan.pid)) {
                figures.set(orphanKey(orphan), { cpu: orphanValues.cpu, memory: orphanValues.memory, gpu: orphanValues.gpu, io: orphanValues.io });
            }
        }
    }
    state.usageHistory = logic.appendUsageHistory(state.usageHistory, figures);
}

function orphanKey(orphan) {
    return 'orphan#' + orphan.pid + '#' + (orphan.name || '');
}

async function callResourceUsage() {
    const bridge = apiBridge();
    if (bridge && typeof bridge.get_resource_usage === 'function') {
        return bridge.get_resource_usage();
    }
    return resolveMock(window.__MOCK_RESOURCE_USAGE__, 'report');
}

// The selected-or-listed session's current figures, or null before a reading has them.
function sessionUsage(session) {
    if (!session || session.is_history) {
        return null;
    }
    return state.usageSessions.get(logic.usageKey(session.origin, session.pid)) || null;
}

function sessionUsageSeries(session) {
    return state.usageHistory.get(logic.usageKey(session.origin, session.pid)) || {};
}

// The live sessions in `sort`'s order: the load table's column and direction,
// or by default busiest first by their recent processor share (the graph's).
function sessionsByLoad(sessions, sort = logic.DEFAULT_LOAD_SORT) {
    return logic.sortLoadRows(sessions,
        (session, column) => logic.loadSortValue(column, session.name, sessionUsageSeries(session), sessionUsage(session)), rowKey, sort);
}

// A click on a column head of the load table: sort by it, or turn its direction
// around. Remembered across starts (amc-load-sort).
function setLoadSort(column) {
    state.loadSort = logic.nextLoadSort(state.loadSort, column);
    try {
        localStorage.setItem('amc-load-sort', JSON.stringify(state.loadSort));
    } catch (e) { /* storage unavailable */ }
    if (state.last) {
        render(state.last);
    }
}

// The stored order of the load table, or the default (CPU, busiest first).
function storedLoadSort() {
    try {
        return logic.loadSortState(JSON.parse(localStorage.getItem('amc-load-sort') || 'null'));
    } catch (e) {
        return logic.DEFAULT_LOAD_SORT;
    }
}

/* --- the Load grouping --- */

// The machine's figures as a row of tiles over the load table.
function usageSystemMarkup() {
    const labels = state.labels;
    const report = state.usage;
    if (!report) {
        return '<div class="usage-system usage-waiting">' + esc(labels.load_waiting || '') + '</div>';
    }
    const system = report.system || {};
    const series = state.usageHistory.get(USAGE_SYSTEM_KEY) || {};
    const cpu = logic.machineCpu(system.cpu, report.cores);
    const tiles = [
        logic.usageTileMarkup({
            label: labels.load_cpu, value: logic.formatUsagePercent(cpu), series: series.cpu, max: 100, tone: 'cpu',
            sub: fmt(labels.load_cores, { count: report.cores }),
        }),
        logic.usageTileMarkup({
            label: labels.load_memory, value: logic.formatByteSize(system.memory_used),
            series: series.memory, max: logic.usageScale(series.memory, system.memory_total), tone: 'memory',
            sub: system.memory_total ? fmt(labels.load_memory_of, {
                total: logic.formatByteSize(system.memory_total), percent: Math.round((system.memory_used || 0) / system.memory_total * 100),
            }) : '',
        }),
    ];
    if (report.gpu || typeof system.gpu === 'number') {
        tiles.push(logic.usageTileMarkup({ label: labels.load_gpu, value: logic.formatUsagePercent(system.gpu), series: series.gpu, max: 100, tone: 'gpu' }));
    }
    tiles.push(logic.usageTileMarkup({
        label: labels.load_disk, value: logic.formatByteRate(system.disk), series: series.io,
        max: logic.usageScale(series.io, 0, 1024 * 1024), tone: 'io',
    }));
    for (const adapter of Array.isArray(system.network) ? system.network : []) {
        const net = state.usageHistory.get('net#' + adapter.name) || {};
        // An adapter that has carried nothing in the whole curve is left out.
        if (!(net.rx || []).some((value) => value > 0) && !(net.tx || []).some((value) => value > 0)) {
            continue;
        }
        const both = (net.rx || []).map((value, index) => (value === null ? null : value + ((net.tx || [])[index] || 0)));
        tiles.push(logic.usageTileMarkup({
            label: adapter.name, value: logic.formatByteRate((adapter.rx || 0) + (adapter.tx || 0)), series: both,
            max: logic.usageScale(both, 0, 64 * 1024), tone: 'net',
            sub: fmt(labels.load_network_split, { received: logic.formatByteRate(adapter.rx), sent: logic.formatByteRate(adapter.tx) }),
        }));
    }
    return '<div class="usage-system">' + tiles.join('') + '</div>';
}

// The load table: the sessions in `ordered`, then the orphaned trees and the
// other processes. `sessions` are all listed sessions (an orphan's origin is
// looked up among them).
function renderLoadTable(container, ordered, sessions) {
    const labels = state.labels;
    if (!(container.firstElementChild && container.firstElementChild.classList.contains('load-table'))) {
        container.innerHTML = '<div class="load-table"><div class="load-head"></div><div class="load-rows"></div></div>';
    }
    const table = container.firstElementChild;
    const io = state.usage && state.usage.io_kind === 'disk' ? labels.load_col_disk : labels.load_col_io;
    setMarkup(table.querySelector('.load-head'), logic.loadHeadMarkup({
        name: labels.load_col_session, cpu: labels.load_cpu, memory: labels.load_memory, gpu: labels.load_gpu, io: io,
    }, state.loadSort));

    const options = usageCellOptions(ordered);
    const items = [];
    const others = state.usage && state.usage.others;
    const groups = logic.orphanGroups(others && Array.isArray(others.orphans) ? others.orphans : [], sessions, state.usage ? state.usage.cores : 1);
    // What a session left running comes first: it is what no session's own
    // figures show, and what is most often behind a machine gone slow.
    const cores = state.usage ? state.usage.cores : 1;
    // A row outside the sessions sorts by its own figures and, where it has them, its curves.
    const sortOther = (rows) => logic.sortLoadRows(rows, (item, column) => logic.loadSortValue(column,
        item.kind === 'orphan' ? (item.orphan.command || item.orphan.name) : item.process.name,
        state.usageHistory.get(item.key), logic.usageFigures(item.kind === 'orphan' ? item.orphan : item.process, cores)), (item) => item.key, state.loadSort);
    if (groups.left.length > 0) {
        items.push({ kind: 'heading', key: '__orphans', label: labels.load_orphans, tip: labels.load_orphans_tip });
        items.push(...sortOther(groups.left.map((entry) => ({ kind: 'orphan', key: orphanKey(entry.orphan), orphan: entry.orphan, origin: entry.origin }))));
        items.push({ kind: 'heading', key: '__sessions', label: labels.load_col_session });
    }
    for (const session of ordered) {
        items.push({ kind: 'session', key: rowKey(session), session: session });
    }
    if (others) {
        items.push({ kind: 'heading', key: '__others', label: labels.load_others, tip: labels.load_others_tip });
        items.push({ kind: 'others', key: '__others_total', others: others });
        const rest = groups.other.map((entry) => ({ kind: 'process', key: orphanKey(entry.orphan), process: entry.orphan, tree: true }));
        for (const process of Array.isArray(others.top) ? others.top : []) {
            if (Number.isInteger(process.pid)) {
                rest.push({ kind: 'process', key: 'process#' + process.pid, process: process });
            }
        }
        items.push(...sortOther(rest));
    }
    reconcile(table.querySelector('.load-rows'), items, (item) => item.key, createLoadRow, (el, item) => updateLoadRow(el, item, options));
}

// What scales the cells' heat and curves: the machine's memory and the busiest row's I/O.
function usageCellOptions(sessions) {
    const report = state.usage || {};
    let ioMax = 0;
    for (const session of sessions) {
        const figures = sessionUsage(session);
        if (figures && figures.io > ioMax) {
            ioMax = figures.io;
        }
    }
    return {
        memoryTotal: report.system ? report.system.memory_total : 0,
        ioMax: ioMax,
        gpu: report.gpu === true,
        gpuMemoryTip: state.labels.load_gpu_memory,
        ioTip: report.io_kind === 'disk' ? '' : state.labels.load_col_io_tip,
    };
}

function createLoadRow(item) {
    const el = document.createElement('div');
    el.dataset.kind = item.kind;
    el.innerHTML = '<div class="load-name"></div><div class="load-cells"></div>';
    return el;
}

function updateLoadRow(el, item, options) {
    const labels = state.labels;
    const name = el.querySelector('.load-name');
    const cells = el.querySelector('.load-cells');
    if (item.kind === 'heading') {
        setClass(el, 'load-heading');
        setMarkup(name, '<span' + attr('data-tip', item.tip || '') + '>' + esc(item.label || '') + '</span>');
        setMarkup(cells, '');
        return;
    }
    if (item.kind === 'session') {
        const session = item.session;
        const selected = item.key === state.selectedKey;
        setClass(el, 'item load-row status-' + session.status + (selected ? ' selected' : '') + (hasWindow(session) ? '' : ' no-window'));
        el.setAttribute('aria-selected', selected ? 'true' : 'false');
        el.dataset.key = item.key;
        el.dataset.session = session.session_id || '';
        el.dataset.origin = session.origin || 'local';
        if (hasWindow(session)) {
            el.dataset.pid = Number(session.pid);
        } else {
            delete el.dataset.pid;
        }
        const figures = sessionUsage(session);
        const sub = [session.project_name || '', figures ? fmt(labels.load_processes, { count: figures.processes }) : ''].filter(Boolean).join(' · ');
        setMarkup(name, '<span class="load-dot" aria-hidden="true"></span>'
            + '<span class="load-title"' + attr('data-tip', session.status_label || '') + '>' + esc(session.name || '') + '</span>'
            + '<span class="load-sub">' + esc(sub) + '</span>');
        setMarkup(cells, logic.loadCellsMarkup(figures, sessionUsageSeries(session), options));
        return;
    }
    const cores = state.usage ? state.usage.cores : 1;
    if (item.kind === 'orphan') {
        const orphan = item.orphan;
        setClass(el, 'load-row load-orphan');
        const figures = logic.usageFigures(orphan, cores);
        const where = orphan.cwd ? logic.pathTail(orphan.cwd) : '';
        const from = logic.orphanOriginMarkup(item.origin, labels);
        const tip = [orphan.command || orphan.name || '', orphan.cwd ? fmt(labels.load_orphan_cwd, { path: orphan.cwd }) : ''].filter(Boolean).join('\n');
        setMarkup(name, '<span class="load-dot" aria-hidden="true"></span>'
            + '<span class="load-title"' + attr('data-tip', tip) + '>' + esc(orphan.command || orphan.name || '') + '</span>'
            + '<span class="load-sub">' + esc([where, fmt(labels.load_processes, { count: figures.processes }),
                (labels.fact_pid || 'PID') + ' ' + orphan.pid].filter(Boolean).join(' · '))
                + (from ? ' · ' + from : '') + '</span>');
        setMarkup(cells, logic.loadCellsMarkup(figures, state.usageHistory.get(item.key), options));
        return;
    }
    if (item.kind === 'others') {
        setClass(el, 'load-row load-others');
        const figures = logic.usageFigures(item.others, cores);
        setMarkup(name, '<span class="load-dot" aria-hidden="true"></span>'
            + '<span class="load-title">' + esc(labels.load_others_total || '') + '</span>'
            + '<span class="load-sub">' + esc(fmt(labels.load_processes, { count: figures.processes })) + '</span>');
        setMarkup(cells, logic.loadCellsMarkup(figures, state.usageHistory.get(USAGE_OTHERS_KEY), options));
        return;
    }
    setClass(el, 'load-row load-process');
    const process = item.process;
    const figures = logic.usageFigures(process, cores);
    // An orphaned tree listed here counts its whole tree and keeps its curves.
    const sub = [(labels.fact_pid || 'PID') + ' ' + process.pid, item.tree ? fmt(labels.load_processes, { count: figures.processes }) : '']
        .filter(Boolean).join(' · ');
    setMarkup(name, '<span class="load-dot" aria-hidden="true"></span>'
        + '<span class="load-title"' + attr('data-tip', item.tree ? (process.command || '') : '') + '>' + esc(process.name || '') + '</span>'
        + '<span class="load-sub">' + esc(sub) + '</span>');
    setMarkup(cells, logic.loadCellsMarkup(figures, item.tree ? state.usageHistory.get(item.key) : {}, options));
}

/* --- the detail's figures --- */

// The selected session's figures as tiles with their curves; empty without a reading.
function usageBlockMarkup(session) {
    const labels = state.labels;
    const figures = sessionUsage(session);
    if (!figures) {
        return '';
    }
    const report = state.usage || {};
    const series = sessionUsageSeries(session);
    const memoryTotal = report.system ? report.system.memory_total : 0;
    const tiles = [
        logic.usageTileMarkup({ label: labels.load_cpu, value: logic.formatUsagePercent(figures.cpu), series: series.cpu, max: 100, tone: 'cpu' }),
        logic.usageTileMarkup({
            label: labels.load_memory, value: logic.formatByteSize(figures.memory), series: series.memory,
            max: logic.usageScale(series.memory, 0, 64 * 1024 * 1024), tone: 'memory',
            sub: memoryTotal && figures.memory ? fmt(labels.load_memory_share, { percent: (figures.memory / memoryTotal * 100).toFixed(1) }) : '',
        }),
    ];
    if (report.gpu === true) {
        tiles.push(logic.usageTileMarkup({
            label: labels.load_gpu, value: logic.formatUsagePercent(figures.gpu), series: series.gpu, max: 100, tone: 'gpu',
            sub: figures.gpuMemory ? fmt(labels.load_gpu_memory, { size: logic.formatByteSize(figures.gpuMemory) }) : '',
        }));
    }
    tiles.push(logic.usageTileMarkup({
        label: report.io_kind === 'disk' ? labels.load_col_disk : labels.load_col_io, value: logic.formatByteRate(figures.io),
        series: series.io, max: logic.usageScale(series.io, 0, 1024 * 1024), tone: 'io',
    }));
    return '<div class="usage-tiles">' + tiles.join('') + '</div>';
}

function usageBlockNote(session) {
    const figures = sessionUsage(session);
    return figures ? fmt(state.labels.load_processes, { count: figures.processes }) : '';
}
