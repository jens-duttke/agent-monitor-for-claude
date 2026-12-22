'use strict';

/* The details' activity block as detail.js writes it, in the shared vm context
   the browser loads the scripts into (see global-scope.test.js). */

const assert = require('node:assert');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const UI_DIR = path.join(__dirname, '..', '..', 'agent_monitor_for_claude', 'ui');

function controller() {
    const source = fs.readFileSync(path.join(UI_DIR, 'boot-scripts.js'), 'utf8');
    const names = [...source.match(/var scripts = \[([^\]]*)\]/)[1].matchAll(/'([\w.-]+\.js)'/g)].map((match) => match[1]);
    const context = vm.createContext({ window: { addEventListener: () => {} }, setTimeout, clearTimeout });
    for (const name of names) {
        vm.runInContext(fs.readFileSync(path.join(UI_DIR, name), 'utf8'), context, { filename: name });
    }
    vm.runInContext("state.labels.agent_running = 'Running';", context);

    return (code) => vm.runInContext(code, context);
}

const UNANSWERED = "[{ kind: 'tool', tool: 'Bash', input: { command: 'make' }, result: null, at: 1, result_at: null, is_error: false }]";

test('an unanswered call is flagged running only while its agent or session runs', () => {
    const run = controller();
    assert.ok(run(`activityMarkup(${UNANSWERED}, true)`).includes('>Running<'));
    // A finished agent or a stopped session: the call will never be answered.
    assert.ok(!run(`activityMarkup(${UNANSWERED}, false)`).includes('>Running<'));
});

test('the background block lists each command, with the time a monitor has left', () => {
    const run = controller();
    run("state.labels.background_left = '{time} left';");
    const html = run(`backgroundBodyMarkup({ background_tasks: [
        { label: '<b>Gates</b>', age_seconds: 60, expires_in_seconds: 1200 }, { label: 'Wait', age_seconds: 5, expires_in_seconds: null }] })`);
    assert.ok(html.includes('&lt;b&gt;Gates') && !html.includes('<b>'));
    assert.strictEqual(html.split(' left<').length, 2);
    assert.strictEqual(html.split('class="tick"').length, 3);
    assert.strictEqual(run('backgroundBodyMarkup({ background_tasks: [] })'), '');
});

test('a mentioned session is a link with its status; an unknown one is left out', () => {
    const run = controller();
    run("state.sessionsByKey = new Map([['k', { session_id: 'b', name: 'Cinema', status_label: 'Working' }]]);");
    const html = run("mentionsMarkup({ mentions: ['gone', 'b'] })");
    assert.match(html, /data-session="b">Cinema<\/button> \(Working\)$/);
    assert.strictEqual(run('mentionsMarkup({})'), '');
});
