// Actual routes, coordinator and Tiptap; transport is entirely offline.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { JSDOM } = require('jsdom');
const root = path.join(__dirname, '..');
const html = fs.readFileSync(path.join(root, 'mn/static/index.html'), 'utf8').replace(/<script[^>]*><\/script>/g, '');
const source = ['editor.js', 'workspace.js', 'app.js'].map(file => fs.readFileSync(path.join(root, 'mn/static', file), 'utf8')).join('\n');
const flush = async () => { for (let count = 0; count < 180; count++) await Promise.resolve(); };
const reply = value => ({ ok: true, json: async () => structuredClone(value) });
const deferred = () => { let resolve, reject; const promise = new Promise((yes, no) => { resolve = yes; reject = no; }); return { promise, resolve, reject }; };
const body = text => ({ type: 'doc', content: [{ type: 'paragraph', content: text ? [{ type: 'text', text }] : [] }] });
const dom = new JSDOM(html, { url: 'http://127.0.0.1:8787/#/m/edited', runScripts: 'outside-only', pretendToBeVisual: true });
const win = dom.window, doc = win.document, timers = new Map(), intervals = new Map();
let next = 0, visibility = 'visible', active = 'elsewhere', stateFlight = null, mutationFlight = null, failState = false, stateReads = 0, saves = [], clockNow = 1793664000000;
win.Date.now = () => clockNow;
const saved = { body: body('Original'), revision: 0 };
const tasks = [{ id: 'one', title: 'One', body: '', done: false }, { id: 'two', title: 'Two', body: '', done: true }];
win.structuredClone = structuredClone; win.CSS = { escape: value => value };
win.alert = message => { throw new Error(message); };
Object.defineProperty(doc, 'visibilityState', { get: () => visibility });
win.setTimeout = (fn, delay) => { const id = ++next; timers.set(id, { fn, delay }); return id; };
win.clearTimeout = id => timers.delete(id);
win.setInterval = (fn, delay) => { const id = ++next; intervals.set(id, { fn, delay }); return id; }; win.clearInterval = id => intervals.delete(id);
win.fetch = async (url, options = {}) => {
  if (url === '/api/state') { stateReads++; if (stateFlight) return stateFlight.promise; if (failState) throw new Error('offline'); return reply({ upcoming: [], meetings: [], recording: active, recorder: { meeting_id: active, silent_s: 65 } }); }
  if (/\/meetings\/[^/]+\/(start|stop)$/.test(url) || url === '/api/meetings') { if (mutationFlight) return mutationFlight.promise; active = url.endsWith('/stop') ? null : 'edited'; return reply({ ok: true }); }
  if (url === '/api/workstreams') return reply([{ id: 'other', name: 'Other', parent_id: null, archived: false }]);
  if (url === '/api/todos') return reply({ items: tasks, suggested: [], version: 0, slack_poll: { status: 'disconnected' } });
  if (url === '/api/signin/status') return reply({ snowflake: { status: 'signed_in' } });
  if (url === '/api/calendar/insights') return reply({ status: 'ready', conflicts: [], notices: [] });
  if (url.startsWith('/api/search?')) return reply([]);
  if (url === '/api/meetings/edited') return reply({ meeting: { id: 'edited', title: 'Edited meeting', status: active === 'edited' ? 'recording' : 'done', rec_started_at: 1793663990, attendees: '', workstream_id: 'other' }, document: saved, my_names: [], summaries: {}, segments: [], recording: active === 'edited', recorder: { meeting_id: active, silent_s: 65 } });
  if (url === '/api/meetings/edited/document' && options.method === 'PUT') { const sent = JSON.parse(options.body); saves.push(sent); Object.assign(saved, { body: sent.body, revision: saved.revision + 1 }); return reply(saved); }
  if (url === '/api/meetings/edited/document/finish') return reply({ ok: true });
  if (url.startsWith('/api/context-refs/')) return reply({ items: [], incoming: [], outgoing: [] });
  throw new Error('Unexpected endpoint ' + url);
};
const deadline = setTimeout(() => { dom.window.close(); console.error('Recording suite deadline exceeded'); process.exit(1); }, 20000);
const indicator = recording => {
  assert.equal(doc.title, recording ? 'Recording - Meeting Notes' : 'Meeting Notes');
  assert.equal(doc.querySelector('#appFavicon').getAttribute('href'), recording ? '/static/recording.svg' : '/static/notes.svg');
  assert.equal(doc.querySelector('#recBadge').classList.contains('hidden'), !recording);
};
const fire = async delay => { const entry = [...timers.entries()].find(([, timer]) => timer.delay === delay); assert.ok(entry, 'timer ' + delay); timers.delete(entry[0]); entry[1].fn(); await flush(); };
const visible = async value => { visibility = value ? 'visible' : 'hidden'; doc.dispatchEvent(new win.Event('visibilitychange')); await flush(); };
const navigate = async hash => { win.history.replaceState(null, '', hash); win.dispatchEvent(new win.HashChangeEvent('hashchange')); await flush(); };
(async () => {
  win.eval(source + '\nwindow.testState = { workspaceUI, todo, recordingTab };'); await flush(); indicator(true);
  const controller = win.testState.workspaceUI.meetingDocument, editor = controller.editor, element = doc.querySelector('#note');
  editor.commands.insertContent('Draft '); await flush();
  const draft = JSON.stringify(editor.getJSON()), selection = editor.state.selection;
  const undoDepth = editor.can().undo();
  active = null; await fire(5000); indicator(false);
  assert.equal(doc.querySelector('#note'), element); assert.equal(win.testState.workspaceUI.meetingDocument, controller);
  assert.equal(JSON.stringify(editor.getJSON()), draft); assert.equal(editor.state.selection, selection); assert.equal(editor.can().undo(), undoDepth);
  assert.equal(controller.session.dirty, true); assert.ok(win.localStorage.getItem('rich-draft:meeting-document:edited'));
  active = 'edited'; await fire(5000); indicator(true); assert.equal(win.testState.workspaceUI.meetingTiming.recording, true);
  failState = true; await fire(5000); indicator(true); failState = false;
  const timeoutFlight = deferred(); stateFlight = timeoutFlight; await fire(5000); await fire(10000); indicator(true);
  stateFlight = null; timeoutFlight.resolve(reply({ recording: null })); await flush(); indicator(true);
  for (const failed of [false, true]) {
    const old = deferred(); stateFlight = old; await fire(5000); stateFlight = null;
    const mutation = deferred(); mutationFlight = mutation;
    const before = stateReads; const post = win.eval("api('/api/meetings/edited/stop', { method: 'POST' })"); await flush();
    active = null; mutationFlight = null; mutation.resolve(reply({ ok: true })); await post; await flush();
    assert.ok(stateReads > before, 'mutation completion initiates an actual fresh GET'); indicator(false);
    if (failed) old.reject(new Error('stale error')); else old.resolve(reply({ recording: 'edited' })); await flush(); indicator(false);
  }
  // A hanging mutation cannot leave the poller permanently paused.
  const hungMutation = deferred(); mutationFlight = hungMutation;
  const uncertainPost = win.eval("api('/api/meetings/edited/start', { method: 'POST' })");
  const rejectedPost = assert.rejects(uncertainPost, /status unavailable/); await flush();
  mutationFlight = null; active = 'edited'; await fire(10000); await rejectedPost; await flush(); indicator(true);
  hungMutation.resolve(reply({ ok: true })); await flush(); indicator(true);
  const pendingState = deferred(); stateFlight = pendingState;
  const beforeFlight = stateReads; await fire(5000); win.eval('pollRecording(); pollRecording()'); await flush();
  assert.equal(stateReads, beforeFlight + 1, 'overlapping global consumers share one request');
  stateFlight = null; pendingState.resolve(reply({ recording: active })); await flush();
  await win.eval("api('/api/meetings', { method: 'POST', body: { title: 'Offline synthetic' } })"); await flush(); indicator(true);
  await visible(false); const hiddenReads = stateReads; win.eval('pollRecording()'); await flush(); assert.equal(stateReads, hiddenReads);
  active = 'elsewhere'; await visible(true); indicator(true); assert.equal(doc.querySelector('#note'), element);
  assert.equal(JSON.stringify(editor.getJSON()), draft); await controller.session.save(); await flush();
  assert.equal(saves.length, 1); assert.equal(saves[0].base_revision, 0); assert.equal(JSON.stringify(saves[0].body), draft);
  assert.equal(doc.querySelector('#note'), element); editor.commands.undo(); assert.notEqual(JSON.stringify(editor.getJSON()), draft); editor.commands.redo(); assert.equal(JSON.stringify(editor.getJSON()), draft);
  await controller.session.save();
  for (const route of ['#/tasks', '#/upcoming', '#/search/test', '#/', '#/m/edited']) { await navigate(route); indicator(true); }
  assert.equal(win.testState.todo.items.length, 2, 'global polling retains the full authoritative task array');
  // Mount the real recording route and run its actual clock/silence reconciliation callback.
  active = 'edited'; await navigate('#/m/edited');
  const liveController = win.testState.workspaceUI.meetingDocument, liveEditor = liveController.editor;
  const liveElement = doc.querySelector('#note'), clock = doc.querySelector('#clock'), stop = doc.querySelector('#stop');
  assert.ok(clock && stop, 'mounted recording has clock and stop UI');
  assert.match(clock.textContent, /00:10/);
  const tick = [...intervals.values()].find(interval => interval.delay === 1000);
  assert.ok(tick, 'recording clock interval is enabled');
  clockNow += 5000; tick.fn(); await flush();
  assert.match(clock.textContent, /00:15/); assert.match(doc.querySelector('#silence').textContent, /1 min/);
  liveEditor.commands.insertContent('Live draft '); await flush();
  const liveDraft = JSON.stringify(liveEditor.getJSON()), liveSelection = liveEditor.state.selection;
  active = null; clockNow += 5000; tick.fn(); await flush(); indicator(false);
  assert.equal(doc.querySelector('#note'), liveElement); assert.equal(doc.querySelector('#clock'), clock);
  assert.equal(win.testState.workspaceUI.meetingTiming.recording, false);
  assert.equal(JSON.stringify(liveEditor.getJSON()), liveDraft); assert.equal(liveEditor.state.selection, liveSelection);
  assert.equal(doc.querySelector('#stop'), stop, 'reconciliation does not replace dirty notes');
  stop.click(); await flush();
  assert.equal(doc.querySelector('#clock'), null); assert.equal(doc.querySelector('#stop'), null);
  assert.equal(doc.querySelector('#note'), liveElement); assert.equal(win.testState.workspaceUI.meetingDocument, liveController);
  assert.equal(JSON.stringify(liveEditor.getJSON()), liveDraft);
  await liveController.session.save(); await flush();
  assert.equal(JSON.stringify(saves.at(-1).body), liveDraft);
  // Once clean, an external synthetic stop reconciles the mounted controls without capture.
  active = 'edited'; await win.eval("meeting('edited')"); await flush();
  const cleanClock = doc.querySelector('#clock'); assert.ok(cleanClock);
  active = null; clockNow += 5000;
  for (const interval of [...intervals.values()].filter(interval => interval.delay === 1000)) interval.fn();
  await flush();
  assert.equal(doc.querySelector('#clock'), null); assert.equal(doc.querySelector('#stop'), null);
  assert.equal(doc.querySelector('#note'), liveElement);
  const oldHidden = deferred(); stateFlight = oldHidden; await fire(5000); stateFlight = null;
  await visible(false); active = null; await visible(true); indicator(false);
  oldHidden.resolve(reply({ recording: 'edited' })); await flush(); indicator(false);
  console.log('PASS global recording on routes, independent nonoverlapping polling, hidden/resume, stale success/error/timeout, mutation fresh GET, last-known-on-error, Tiptap identity/selection/undo/draft/save and full task array');
})().catch(error => { console.error(error); process.exitCode = 1; }).finally(() => { clearTimeout(deadline); timers.clear(); intervals.clear(); dom.window.close(); });
