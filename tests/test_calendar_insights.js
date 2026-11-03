// Test the actual renderer without a browser, network, or live calendar.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const source = fs.readFileSync(path.join(__dirname, '../mn/static/app.js'), 'utf8');
const context = vm.createContext({});
const between = (start, end) => source.slice(source.indexOf(start), source.indexOf(end, source.indexOf(start)));
vm.runInContext(between('const esc =', '// Bright primary') + '\n' + between('function calendarInsightsHtml(', '// Tabs:'), context);
const render = data => vm.runInContext(`calendarInsightsHtml(${JSON.stringify(data)})`, context);
const base = {day: '2026-10-28', status: 'ready', freshness: {fetched_at: 1793199600}, conflicts: [], notices: []};
assert.equal(render(base), '');
assert.match(render(null), /unavailable/);
assert.match(render({...base, status: 'stale'}), /not an all-clear/);
assert.match(render({...base, status: 'unavailable'}), /waiting for a successful refresh/);
const event = {title: '<img src=x onerror="bad()">', start_ts: 1793199600, end_ts: 1793203200};
const populated = {...base, conflicts: [{kind: 'potential', events: [event, event]}],
  notices: [{kind: 'Office', evidence: ['<script>bad()</script>'], source: {...event, all_day: true}}]};
const html = render(populated);
assert.match(html, /Potential conflict/);
assert.match(html, /all day/);
assert.match(html, /Source:/);
assert.match(html, /&lt;img/);
assert.match(html, /&lt;script/);
assert.doesNotMatch(html, /<img|<script/);
assert.match(html, /aria-labelledby="calendarInsightHeading"/);
assert.match(render({...populated, conflicts: [{kind: 'definite', events: [event, event]}]}), /<strong>Overlap/);
assert.match(source, /class="home-grid"/);
assert.match(source, /\$\('#homeTasks'\)\.append\(todo\.el\)/);
assert.match(source, /\$\("#calendarInsights"\)\.innerHTML = full/);
assert.match(source, /boundedRequest\('\/api\/calendar\/insights'\)/);
console.log('PASS insights escaping, accessible card, evidence/times, stale state and isolated TODO placement');

// Run the actual Home route with every timeout/interval enabled on a controllable clock.
const { JSDOM } = require('jsdom');
const root = path.join(__dirname, '..');
const shell = fs.readFileSync(path.join(root, 'mn/static/index.html'), 'utf8').replace(/<script[^>]*><\/script>/g, '');
const scripts = ['editor.js', 'workspace.js', 'app.js'].map(file => fs.readFileSync(path.join(root, 'mn/static', file), 'utf8')).join('\n');
const dom = new JSDOM(shell, { url: 'http://127.0.0.1:8787/#/', runScripts: 'outside-only', pretendToBeVisual: true });
const win = dom.window, doc = win.document, scheduled = new Map();
const flush = async () => { for (let count = 0; count < 180; count++) await Promise.resolve(); };
let now = 0, next = 0, stateReads = 0, healthy = false, failState = false, insightHung = false, writes = [];
const reply = value => ({ ok: true, json: async () => structuredClone(value) });
const hung = [];
const tasks = [{ id: 'active', title: 'Original', body: '', done: false }, { id: 'done', title: 'Done', body: '', done: true }, { id: 'later', title: 'Later', body: '', done: false, snoozed_until: 2000000000 }];
win.structuredClone = structuredClone; win.CSS = { escape: value => value };
win.alert = message => { throw new Error(message); };
win.Date.now = () => 1793664000000 + now;
win.setTimeout = (fn, delay = 0) => { const id = ++next; scheduled.set(id, { fn, at: now + delay }); return id; };
win.setInterval = (fn, delay) => { const id = ++next; scheduled.set(id, { fn, at: now + delay, interval: delay }); return id; };
win.clearTimeout = win.clearInterval = id => scheduled.delete(id);
win.fetch = async (url, options = {}) => {
  if (url === '/api/state') {
    stateReads++;
    if (failState) throw new Error('offline');
    if (!healthy) return new Promise(resolve => hung.push(resolve));
    return reply({ upcoming: [{ uid: 'cal', title: 'Recovered meeting', start_ts: 1793667600, end_ts: 1793671200, attendees: '' }], meetings: [], recording: null, recorder: {} });
  }
  if (url === '/api/calendar/insights') { if (insightHung) return new Promise(() => {}); return reply(base); }
  if (url === '/api/workstreams') return reply([{ id: 'other', name: 'Other', parent_id: null, archived: false }]);
  if (url === '/api/todos') {
    if (options.method === 'PUT') { writes.push(JSON.parse(options.body)); return reply({ version: writes.length }); }
    return reply({ items: tasks, suggested: [], version: writes.length, slack_poll: { status: 'disconnected' } });
  }
  if (url === '/api/signin/status') return reply({ snowflake: { status: 'idle' }, calendar: { status: 'signed_in' }, slack: { status: 'signed_in' }, drive: { status: 'signed_in' } });
  if (url.startsWith('/api/search?')) return reply([]);
  throw new Error('Unexpected endpoint ' + url);
};
const advance = async milliseconds => {
  const end = now + milliseconds;
  for (let steps = 0; ; steps++) {
    assert.ok(steps < 100, 'finite, non-spinning timer schedule');
    const entry = [...scheduled.entries()].filter(([, task]) => task.at <= end).sort((a, b) => a[1].at - b[1].at)[0];
    if (!entry) break;
    const [id, task] = entry; now = task.at;
    if (task.interval) task.at += task.interval; else scheduled.delete(id);
    task.fn(); await flush();
  }
  now = end; await flush();
};
const deadline = setTimeout(() => { dom.window.close(); console.error('Home recovery deadline exceeded'); process.exit(1); }, 20000);
(async () => {
  win.eval(scripts + '\nwindow.homeTest = { todo, workspaceUI, refresh: () => homePanel.refresh() };'); await flush();
  const editor = doc.querySelector('.todo-item[data-id="active"] .tt'), auth = doc.querySelector('.home-snow-signin');
  const items = win.homeTest.todo.items, taskElement = win.homeTest.todo.el, title = doc.querySelector('#adhoc');
  assert.ok(editor && auth, 'task editor and sign-in mount before initial state resolves');
  assert.equal(stateReads, 1, 'initial Home and global polling deduplicate');
  editor.focus(); editor.value = 'Edited during outage'; editor.setSelectionRange(6, 6);
  editor.dispatchEvent(new win.Event('input', { bubbles: true })); title.value = 'Keep meeting draft';
  await advance(10000);
  assert.match(doc.querySelector('#homeConnection').textContent, /connection unavailable/);
  assert.equal(doc.querySelector('.todo-item[data-id="active"] .tt'), editor);
  assert.equal(doc.querySelector('.home-snow-signin'), auth);
  assert.equal(doc.activeElement, editor); assert.equal(editor.selectionStart, 6);
  assert.equal(writes.length, 1, 'autosave timer runs during hung state');
  assert.equal(writes[0].items.length, 3, 'autosave preserves done and snoozed tasks');
  assert.equal(writes[0].items[0].title, 'Edited during outage');
  assert.equal(win.homeTest.todo.items, items);
  failState = true; doc.querySelector('#homeRetry').click(); await flush();
  assert.equal(stateReads, 2); assert.equal(doc.querySelector('#homeRetry').disabled, false);
  failState = false; healthy = true;
  await advance(5000); // Actual global poll recovers the Home panel, not just the badge.
  assert.match(doc.querySelector('#homeUpcoming').textContent, /Recovered meeting/);
  assert.equal(doc.querySelector('#homeConnection').textContent, '');
  assert.equal(doc.querySelector('.todo-item[data-id="active"] .tt'), editor);
  assert.equal(doc.querySelector('.home-snow-signin'), auth); assert.equal(auth.disabled, false);
  assert.equal(win.homeTest.todo.el, taskElement); assert.equal(win.homeTest.todo.items, items);
  assert.equal(doc.querySelector('#adhoc'), title); assert.equal(title.value, 'Keep meeting draft');
  assert.equal(doc.activeElement, editor); assert.equal(editor.selectionStart, 6);
  hung.forEach(resolve => resolve(reply({ upcoming: [], meetings: [], recording: null, recorder: {} }))); await flush();
  assert.match(doc.querySelector('#homeUpcoming').textContent, /Recovered meeting/, 'late timed-out response cannot replace recovery');
  const recoveredReads = stateReads;
  await advance(15000);
  assert.ok(stateReads > recoveredReads, 'bounded scheduled refresh continues after recovery');
  assert.equal(doc.querySelector('.todo-item[data-id="active"] .tt'), editor);
  assert.equal(doc.querySelector('.home-snow-signin'), auth); assert.equal(win.homeTest.todo.items, items);
  assert.equal(doc.activeElement, editor); assert.equal(editor.selectionStart, 6);
  // A hung insights response is bounded too; repeated refresh calls have one flight.
  insightHung = true; const before = stateReads;
  win.eval('homeTest.refresh(); homeTest.refresh()'); await flush();
  assert.equal(stateReads, before + 1); await advance(10000);
  assert.match(doc.querySelector('#calendarInsights').textContent, /unavailable/);
  assert.equal(doc.querySelector('.todo-item[data-id="active"] .tt'), editor);
  healthy = false; insightHung = false; win.eval('homeTest.refresh()'); await flush();
  win.history.replaceState(null, '', '#/search/offline'); win.dispatchEvent(new win.HashChangeEvent('hashchange')); await flush();
  const searchContent = doc.querySelector('#view').innerHTML;
  await advance(10000);
  assert.equal(doc.querySelector('#view').innerHTML, searchContent, 'disposed Home failure cannot overwrite next route');
  assert.equal([...scheduled.values()].filter(task => !task.interval && task.at === now + 15000).length, 0, 'disposed Home cannot schedule refresh');
  console.log('PASS actual Home hung initial state, live controllable timers/autosave, local error/retry, global recovery, editor/focus/task/auth preservation, bounded insights, dedup and route disposal');
})().catch(error => { console.error(error); process.exitCode = 1; }).finally(() => { clearTimeout(deadline); scheduled.clear(); dom.window.close(); });
