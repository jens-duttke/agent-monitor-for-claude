'use strict';

/* The resource figures as logic.js derives and draws them: the processor scaled
   to the machine, the curves' history, the load order, the formatting, the
   markup (escaped) and which session an orphaned process tree came from. */

const assert = require('node:assert');
const test = require('node:test');

const logic = require('../../agent_monitor_for_claude/ui/logic.js');

test('machineCpu: percent of one core becomes percent of the machine, capped and unknown kept', () => {
    assert.strictEqual(logic.machineCpu(800, 32), 25);
    assert.strictEqual(logic.machineCpu(5000, 32), 100);
    assert.strictEqual(logic.machineCpu(50, 0), 50);
    assert.strictEqual(logic.machineCpu(null, 32), null);
    assert.strictEqual(logic.machineCpu(Number.NaN, 32), null);
});

test('usageBySession: each session filed by origin and pid, a malformed entry skipped', () => {
    const report = {
        cores: 4,
        sessions: [
            { origin: 'local', pid: 10, cpu: 200, memory: 5, io: null, gpu: 3, gpu_memory: 7, processes: 2 },
            { origin: 'wsl:Ubuntu', pid: 10, cpu: null, memory: 9, processes: 1 },
            { origin: 'local', pid: 'x' },
            null,
        ],
    };

    const figures = logic.usageBySession(report);

    assert.deepStrictEqual([...figures.keys()], ['local#10', 'wsl:Ubuntu#10']);
    assert.deepStrictEqual(figures.get('local#10'), { cpu: 50, memory: 5, gpu: 3, gpuMemory: 7, io: null, processes: 2 });
    assert.strictEqual(figures.get('wsl:Ubuntu#10').cpu, null);
    assert.strictEqual(logic.usageBySession(null).size, 0);
    assert.strictEqual(logic.usageKey(undefined, '7'), 'local#7');
});

test('appendUsageHistory: a reading is appended, the oldest dropped, an unreported key gone', () => {
    let history = new Map();
    history = logic.appendUsageHistory(history, new Map([['a', { cpu: 1 }], ['b', { cpu: 5 }]]), 3);
    history = logic.appendUsageHistory(history, new Map([['a', { cpu: 2 }]]), 3);
    history = logic.appendUsageHistory(history, new Map([['a', { cpu: null }]]), 3);
    history = logic.appendUsageHistory(history, new Map([['a', { cpu: 4 }]]), 3);

    assert.deepStrictEqual(history.get('a'), { cpu: [2, null, 4] });
    assert.strictEqual(history.has('b'), false);
});

test('formatting: percent, sizes and rates, unknown as a dash', () => {
    assert.strictEqual(logic.formatUsagePercent(5.25), '5.3%');
    assert.strictEqual(logic.formatUsagePercent(37.6), '38%');
    assert.strictEqual(logic.formatUsagePercent(0.01), '<0.1%');
    assert.strictEqual(logic.formatUsagePercent(0), '0.0%');
    assert.strictEqual(logic.formatUsagePercent(null), '-');
    assert.strictEqual(logic.formatByteSize(1536), '1.5 KB');
    assert.strictEqual(logic.formatByteSize(3 * 1024 ** 3), '3.0 GB');
    assert.strictEqual(logic.formatByteSize(undefined), '…');
    assert.strictEqual(logic.formatByteRate(2.5 * 1024 * 1024), '2.5 MB/s');
    assert.strictEqual(logic.formatByteRate(0.2), '0 B/s');
    assert.strictEqual(logic.formatByteRate(null), '-');
});

test('heatLevel and usageScale: six steps of heat, a scale with headroom over a floor', () => {
    assert.deepStrictEqual([0, 0.02, 0.05, 0.3, 0.7, 1, 2, null].map(logic.heatLevel), [0, 0, 1, 2, 4, 5, 5, 0]);
    assert.strictEqual(logic.usageScale([1, 2], 100), 100);
    assert.ok(Math.abs(logic.usageScale([null, 100], 0, 1) - 115) < 1e-9);
    assert.strictEqual(logic.usageScale([], 0, 64), 64);
});

test('sparklineMarkup: the curve fills from the right and an unknown reading is a gap', () => {
    const markup = logic.sparklineMarkup([10, null, 20, 40], 40, 'cpu', 5);

    assert.match(markup, /^<svg class="spark spark-cpu" viewBox="0 0 100 24"/);
    // Two runs of known readings: [10] and [20, 40], starting one slot in.
    assert.strictEqual((markup.match(/M/g) || []).length, 4);
    assert.match(markup, /d="M25\.0 24L25\.0 18\.3L25\.0 24Z/);
    assert.match(markup, /L100\.0 1\.0/);
    assert.doesNotMatch(logic.sparklineMarkup([], 1, 'cpu'), /<path/);
});

test('usage markup escapes every name and text it is given', () => {
    const hostile = '<img src=x onerror=alert(1)>"\'&';
    const tile = logic.usageTileMarkup({ label: hostile, value: hostile, sub: hostile, series: [1], max: 1, tone: 'cpu' });
    const meta = logic.loadMetaMarkup({ cpu: 50, memory: 1024 }, { list_load: hostile + ' {cpu}', list_load_tip: hostile });
    const cells = logic.loadCellsMarkup({ cpu: 10, memory: 1, gpu: 1, gpuMemory: 9, io: 1 }, {}, { gpuMemoryTip: hostile + ' {size}', gpu: true });

    for (const markup of [tile, meta, cells]) {
        assert.doesNotMatch(markup, /<img/);
        assert.doesNotMatch(markup, /"'&/);
        assert.match(markup, /&lt;img/);
    }
});

test('loadCellsMarkup: four cells, the GPU a dash where the machine reports none', () => {
    const figures = { cpu: 60, memory: 512 * 1024 ** 2, gpu: null, io: 2048 };
    const cells = logic.loadCellsMarkup(figures, { cpu: [60] }, { memoryTotal: 1024 ** 3, ioMax: 4096, gpu: false });

    assert.strictEqual((cells.match(/class="load-cell/g) || []).length, 4);
    assert.match(cells, /load-cell heat-4/);
    assert.match(cells, />60%</);
    assert.match(cells, />512 MB</);
    assert.match(cells, />-</);
    assert.match(cells, />2\.0 KB\/s</);
});

test('loadMetaMarkup and graphLoadText: a list note only past the threshold, a graph line with the GPU once it works', () => {
    const labels = { list_load: 'CPU {cpu} · {memory}', graph_load_cpu: 'CPU {value}', graph_load_gpu: 'GPU {value}' };

    assert.strictEqual(logic.loadMetaMarkup({ cpu: 4.9, memory: 1 }, labels), '');
    assert.strictEqual(logic.loadMetaMarkup(null, labels), '');
    assert.match(logic.loadMetaMarkup({ cpu: 12, memory: 2048 }, labels), />CPU 12% · 2\.0 KB</);
    assert.strictEqual(logic.graphLoadText({ cpu: 3, memory: 1024, gpu: 0.4 }, labels), 'CPU 3.0% · 1.0 KB');
    assert.strictEqual(logic.graphLoadText({ cpu: 3, memory: null, gpu: 40 }, labels), 'CPU 3.0% · GPU 40%');
    assert.strictEqual(logic.graphLoadText({ cpu: null }, labels), '');
});

test('orphanOrigin: a session id in the command wins, else the deepest directory holding the tree', () => {
    const project = { session_id: 'aaaaaaaa-1111', name: 'project', cwd: 'D:\\Work\\app' };
    const worktree = { session_id: 'bbbbbbbb-2222', name: 'feature', cwd: 'D:\\Work\\app', worktree_cwd: 'D:\\Work\\app-worktrees\\feature' };
    const twin = { session_id: 'cccccccc-3333', name: 'twin', cwd: 'd:/work/app/' };
    const ended = { session_id: 'dddddddd-4444', name: 'old', cwd: 'D:\\Work\\app\\sub', is_history: true };
    const sessions = [project, worktree, twin, ended];

    const byId = logic.orphanOrigin({ command: 'tail -f C:/Temp/claude/x/BBBBBBBB-2222/tasks/a.output', cwd: 'C:\\' }, sessions);
    const byWorktree = logic.orphanOrigin({ command: 'bash gate.sh', cwd: 'D:\\Work\\app-worktrees\\feature\\scripts' }, sessions);
    const byProject = logic.orphanOrigin({ command: 'bash run.sh', cwd: 'D:\\Work\\app\\sub' }, sessions);

    assert.deepStrictEqual(byId, { sessions: [worktree], exact: true });
    assert.deepStrictEqual(byWorktree, { sessions: [worktree], exact: false });
    assert.deepStrictEqual(byProject.sessions, [project, worktree, twin]);
    assert.deepStrictEqual(logic.orphanOrigin({ cwd: 'D:\\Work\\application' }, sessions).sessions, []);
    assert.deepStrictEqual(logic.orphanOrigin({ cwd: '/home/dev/app' }, [{ cwd: '/home/dev/App' }]).sessions, []);
    assert.deepStrictEqual(logic.orphanOrigin(null, sessions).sessions, []);
});

test('orphanGroups: what a session left and still costs is listed apart, the rest with the other processes', () => {
    const session = { session_id: 'aaaaaaaa-1111', name: 's', cwd: 'D:\\Work\\app' };
    const orphans = [
        { pid: 1, name: 'bash.exe', cwd: 'H:\\tests', cpu: 400, memory: 1, io: 0 },
        { pid: 2, name: 'node.exe', cwd: 'D:\\Work\\app', cpu: 0, memory: 512 * 1024 ** 2, io: 0 },
        { pid: 3, name: 'sleep.exe', cwd: 'D:\\Work\\app', cpu: 0, memory: 1, io: 0 },
        { pid: 4, name: 'photos.exe', cwd: 'C:\\Windows', cpu: 400, memory: 1, io: 0 },
        { pid: 'x', name: 'bad' },
    ];

    const groups = logic.orphanGroups(orphans, [session], 8);

    assert.deepStrictEqual(groups.left.map((entry) => entry.orphan.pid), [1, 2]);
    assert.deepStrictEqual(groups.other.map((entry) => entry.orphan.pid), [3, 4]);
    assert.strictEqual(groups.left[0].figures.cpu, 50);
    assert.deepStrictEqual(groups.left[1].origin.sessions, [session]);
});

test('graphMarkup: a session box carries its load line and a bar as long as its share', () => {
    const entries = [{ key: 'k', session: { name: 'S', status: 'working', session_id: 's1' }, load: 'CPU 50%', loadRatio: 0.5 }];
    const markup = logic.graphMarkup(logic.graphLayout(logic.graphModel(entries)), {}, { key: null });

    assert.match(markup, /<text class="gnode-sub"[^>]*>CPU 50%<\/text>/);
    assert.match(markup, /<line class="gnode-load heat-3"/);
    const idle = logic.graphMarkup(logic.graphLayout(logic.graphModel([{ key: 'k', session: { name: 'S', status: 'working' } }])), {}, { key: null });
    assert.doesNotMatch(idle, /gnode-load/);
});

test('nextLoadSort: a figure starts busiest first, the name A to Z, a second click turns it around', () => {
    let sort = logic.loadSortState(null);
    assert.deepStrictEqual(sort, { column: 'cpu', descending: true });

    sort = logic.nextLoadSort(sort, 'cpu');
    assert.deepStrictEqual(sort, { column: 'cpu', descending: false });
    sort = logic.nextLoadSort(sort, 'cpu');
    assert.deepStrictEqual(sort, { column: 'cpu', descending: true });
    sort = logic.nextLoadSort(sort, 'memory');
    assert.deepStrictEqual(sort, { column: 'memory', descending: true });
    sort = logic.nextLoadSort(sort, 'name');
    assert.deepStrictEqual(sort, { column: 'name', descending: false });
    sort = logic.nextLoadSort(sort, 'name');
    assert.deepStrictEqual(sort, { column: 'name', descending: true });
    assert.deepStrictEqual(logic.nextLoadSort(sort, 'constructor'), sort);
});

test('loadSortState: a stored order of any other shape is the default', () => {
    assert.deepStrictEqual(logic.loadSortState({ column: 'io', descending: false }), { column: 'io', descending: false });
    for (const raw of [undefined, 'cpu', [], { column: 'pid', descending: true }, { column: 'gpu', descending: 'yes' }]) {
        assert.deepStrictEqual(logic.loadSortState(raw), logic.DEFAULT_LOAD_SORT);
    }
});

test('loadSortValue: a figure is the mean of the latest readings, the memory the current one, the name lowercased', () => {
    const series = { cpu: [90, 10, 20, null, 30, 40, 50], io: [2048, 4096], memory: [1, 2] };
    const figures = { cpu: 50, memory: 700, gpu: null, io: 4096 };

    assert.strictEqual(logic.loadSortValue('cpu', 'x', series, figures), 35);
    assert.strictEqual(logic.loadSortValue('io', 'x', series, figures), 3);
    assert.strictEqual(logic.loadSortValue('memory', 'x', series, figures), 700);
    assert.strictEqual(logic.loadSortValue('gpu', 'x', series, figures), null);
    assert.strictEqual(logic.loadSortValue('cpu', 'x', undefined, figures), 50);
    assert.strictEqual(logic.loadSortValue('name', 'Fix The Bug', series, figures), 'fix the bug');
});

test('sortLoadRows: both directions, unknown last either way, ties by key', () => {
    const rows = [{ key: 'b', v: 5 }, { key: 'a', v: 5 }, { key: 'n', v: null }, { key: 'c', v: 9 }, { key: 'd', v: 1 }];
    const keys = (sort) => logic.sortLoadRows(rows, (row) => row.v, (row) => row.key, sort).map((row) => row.key);

    assert.deepStrictEqual(keys({ column: 'cpu', descending: true }), ['c', 'a', 'b', 'd', 'n']);
    assert.deepStrictEqual(keys({ column: 'cpu', descending: false }), ['d', 'a', 'b', 'c', 'n']);

    const named = [{ key: '1', v: 'beta' }, { key: '2', v: 'Alpha'.toLowerCase() }, { key: '3', v: 'gamma' }];
    const byName = logic.sortLoadRows(named, (row) => row.v, (row) => row.key, { column: 'name', descending: false });
    assert.deepStrictEqual(byName.map((row) => row.v), ['alpha', 'beta', 'gamma']);
});

test('loadHeadMarkup: one button per column, the sorted one marked, the names escaped', () => {
    const markup = logic.loadHeadMarkup({ name: 'Session', cpu: '<b>CPU</b>', memory: 'Memory', gpu: 'GPU', io: 'I/O' }, { column: 'cpu', descending: false });

    assert.strictEqual((markup.match(/<button /g) || []).length, 5);
    assert.match(markup, /data-load-sort="cpu" aria-sort="ascending">/);
    assert.match(markup, /&lt;b&gt;CPU&lt;\/b&gt;<\/span><span class="load-sort-mark" aria-hidden="true">▲/);
    assert.match(markup, /data-load-sort="memory" aria-sort="none">/);
    assert.doesNotMatch(markup, /<b>/);
});

test('orphanOriginMarkup: the name set apart from the template words, both escaped', () => {
    const labels = { load_orphan_from: 'from {name}', load_orphan_maybe: 'probably from {name} <b>' };
    const one = logic.orphanOriginMarkup({ sessions: [{ name: 'Fix <the> bug', project_name: 'app' }], exact: true }, labels);
    const two = logic.orphanOriginMarkup({ sessions: [{ name: 'a', project_name: 'app' }, { name: 'b', project_name: 'app' }], exact: false }, labels);

    assert.strictEqual(one, '<span class="load-from" data-tip="Fix &lt;the&gt; bug">from <span class="load-from-name">Fix &lt;the&gt; bug</span></span>');
    assert.match(two, /^<span class="load-from" data-tip="app">probably from <span class="load-from-name">app<\/span> &lt;b&gt;<\/span>$/);
    assert.strictEqual(logic.orphanOriginMarkup({ sessions: [] }, labels), '');
    assert.strictEqual(logic.orphanOriginMarkup({ sessions: [{ name: '', project_name: '' }] }, labels), '');
    assert.strictEqual(logic.orphanOriginMarkup(null, labels), '');
});
