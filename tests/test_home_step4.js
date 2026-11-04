// Actual app, synthetic transport only. Layout metrics are supplied in JSDOM.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { JSDOM } = require('jsdom');
const root = path.join(__dirname, '../mn/static');
const html = fs.readFileSync(path.join(root, 'index.html'), 'utf8').replace(/<script[^>]*><\/script>/g, '');
const dom = new JSDOM(html, { url: 'http://127.0.0.1:8787/#/', runScripts: 'outside-only', pretendToBeVisual: true });
const win = dom.window, doc = win.document;
win.structuredClone = structuredClone; win.CSS = { escape: value => value }; win.alert = error => { throw new Error(error); };
let disconnects = 0;
win.ResizeObserver = class { observe() {} disconnect() { disconnects++; } };
win.BroadcastChannel = class { postMessage() {} close() {} };
const tasks = Array.from({ length: 18 }, (_, index) => ({ id: 't' + index, title: 'Task ' + index, body: '', done: index === 16, snoozed_until: index === 17 ? Date.now() / 1000 + 600 : null, status: 'active' }));
let version = 0, hidden = false, writes = [];
const event = { title: 'Synthetic invite', uid: 'series', start_ts: Date.now() / 1000 + 300, end_ts: Date.now() / 1000 + 600,
  occurrence_key: 'a'.repeat(64), occurrence_version: 'b'.repeat(64), dismissible: true, response_state: 'unknown' };
win.fetch = async (url, options = {}) => {
  let data;
  if (url === '/api/todos') {
    if (options.method === 'PUT') { const body = JSON.parse(options.body); writes.push(body); assert.equal(body.items.length, 18); version++; }
    data = { items: tasks, suggested: [], version, slack_poll: {} };
  } else if (url === '/api/state') data = { upcoming: hidden ? [] : [event], hidden_upcoming: hidden ? [event] : [], meetings: [], recording: false };
  else if (url === '/api/workstreams') data = [{ id: 'other', name: 'Other' }];
  else if (url === '/api/calendar/insights') data = { status: 'ready', freshness: { fetched_at: Date.now() / 1000 }, conflicts: [], notices: [] };
  else if (url === '/api/signin/status') data = { snowflake: { status: 'signed_in' } };
  else if (url.endsWith('/hide')) { hidden = true; data = { hidden }; }
  else if (url.endsWith('/restore')) { hidden = false; data = { hidden }; }
  else throw new Error('Unexpected request: ' + url);
  return { ok: true, status: 200, json: async () => structuredClone(data) };
};
win.eval(['editor.js', 'workspace.js', 'app.js'].map(file => fs.readFileSync(path.join(root, file), 'utf8')).join('\n'));
const flush = async () => { for (let index = 0; index < 150; index++) await Promise.resolve(); };
(async () => {
  await flush(); await win.eval('loadStreams()'); win.eval('todoRenderKeepFocus()');
  assert.equal(doc.querySelectorAll('.items > .todo-item').length, 16, 'Home exposes every open unsnoozed task');
  const box = doc.querySelector('.items');
  Object.defineProperties(box, { scrollHeight: { configurable: true, value: 1500 }, clientHeight: { configurable: true, value: 400 } });
  box.dispatchEvent(new win.Event('scroll'));
  assert.ok(doc.querySelector('.todo').classList.contains('todo-more-below'));
  box.scrollTop = 1100; box.dispatchEvent(new win.Event('scroll'));
  assert.equal(doc.querySelector('.todo').classList.contains('todo-more-below'), false);
  box.scrollTop = 350;
  const title = doc.querySelector('[data-id=t8] .tt'); title.focus(); title.setSelectionRange(2, 4);
  tasks[0].title = 'Remote'; version++;
  await win.eval('todoRefresh()');
  assert.equal(doc.activeElement, title, 'unchanged focused input remains mounted');
  assert.equal(title.selectionStart, 2); assert.equal(title.selectionEnd, 4); assert.equal(box.scrollTop, 350);
  const complete = doc.querySelector('[data-id=t9] .chk'); complete.focus();
  tasks[1].title = 'Another remote'; version++; await win.eval('todoRefresh()');
  assert.equal(doc.activeElement, complete, 'non-text keyboard focus retained');
  title.value = 'Local change'; title.dispatchEvent(new win.Event('input', { bubbles: true }));
  await win.eval('todoAwaitSaved()'); assert.equal(writes.length, 1); assert.equal(writes[0].items[16].done, true);
  assert.match(doc.querySelector('#homeUpcoming').textContent, /RSVP unknown/);
  doc.querySelector('[data-hide]').click(); await flush();
  assert.equal(doc.querySelectorAll('.upcoming-card').length, 0); assert.match(doc.querySelector('#homeUpcoming').textContent, /Hidden locally \(1\)/);
  doc.querySelector('[data-restore]').click(); await flush(); assert.equal(doc.querySelectorAll('.upcoming-card').length, 1);
  event.dismissible = false; event.response_state = 'accepted'; await win.eval('home()');
  assert.equal(doc.querySelector('[data-hide]'), null); assert.match(doc.querySelector('#homeUpcoming').textContent, /Accepted/);
  const before = disconnects; win.location.hash = '#/upcoming'; await new Promise(resolve => win.setTimeout(resolve, 30)); await flush();
  assert.ok(disconnects > before); assert.equal(box.tabIndex, -1); // detached panel no observer
  console.log('PASS all Home tasks; conditional fade; mounted input/keyboard focus and scroll refresh; full-array saves; local hide/Undo/accepted labels; observer cleanup');
  win.close();
})().catch(error => { console.error(error); win.close(); process.exitCode = 1; });
