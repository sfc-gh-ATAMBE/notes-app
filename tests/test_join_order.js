// Execute the actual join helpers/router offline, with controlled rendering and paint frames.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const source = fs.readFileSync(path.join(__dirname, '../mn/static/app.js'), 'utf8');
const between = (start, end) => source.slice(source.indexOf(start), source.indexOf(end, source.indexOf(start)));
const helpers = between('// Two animation frames', 'const segHtml');
const router = between('function route()', 'window.addEventListener("hashchange"');
const flush = async () => { for (let count = 0; count < 8; count++) await Promise.resolve(); };

function harness() {
  const events = [], frames = [], errors = [];
  let renderResolve, renderReject;
  const note = {isConnected: true, focus: () => events.push('focus')};
  const context = vm.createContext({
    timer: 1, signin: { timer: null }, todo: {}, liveES: null, view: {dataset: {}}, workspaceUI: {epoch: 0}, disposeEditors: () => {}, disposeTaskWorkspace: () => {},
    MNEditor: { finishAll: async () => true, internalRef: () => null },
    location: {hash: '#/upcoming'}, document: {visibilityState: 'visible'},
    currentNote: note, requestAnimationFrame: callback => frames.push(callback),
    clearTimeout: () => events.push('clear-refresh'),
    $: () => context.currentNote,
    history: {
      pushState: (_state, _title, hash) => { context.location.hash = hash; events.push('navigate'); },
      replaceState: (_state, _title, hash) => { context.location.hash = hash; events.push('remove-token'); },
    },
    meeting: () => { events.push('render'); return new Promise((resolve, reject) => { renderResolve = resolve; renderReject = reject; }); },
    api: async (url, options) => {
      if (url.endsWith('/start')) {
        events.push('start');
        if (context.failStart) throw new Error('capture failed');
        if (context.startGate) await context.startGate;
        return {ok: true, join_token: options.body.join ? 'nonce' : undefined};
      }
      events.push('join'); assert.ok(url.endsWith('/notes-ready'));
      assert.equal(options.body.join_token, 'nonce');
      if (context.failJoin) throw new Error('launch failed');
      return {joined: true};
    },
    alertErr: err => errors.push(err.message), home: async () => {}, search: async () => {},
  });
  vm.runInContext(helpers + router, context);
  return {context, events, frames, errors, note,
    rendered: async () => { await flush(); renderResolve(); await flush(); },
    failedRender: async () => { await flush(); renderReject(new Error('render failed')); await flush(); },
    paint: async () => { assert.equal(frames.length, 1); frames.shift()(); await flush(); },
    call: expression => vm.runInContext(expression, context)};
}

(async () => {
  // Upcoming entry: navigation and render finish, then both paint frames, then focus and dispatch.
  let test = harness();
  let result = test.call('openNotes("mid", "nonce")');
  await flush();
  assert.deepEqual(test.events, ['navigate', 'clear-refresh', 'render']);
  await test.rendered();
  assert.ok(!test.events.includes('join'));
  await test.paint(); assert.ok(!test.events.includes('join'));
  await test.paint(); await result;
  assert.deepEqual(test.events.slice(-2), ['focus', 'join']);

  // Existing meeting entry waits for start and re-render before dispatching.
  test = harness(); result = test.call('startNotes("mid", true)');
  await flush(); assert.deepEqual(test.events, ['start', 'navigate', 'clear-refresh', 'render']);
  await test.rendered(); await test.paint(); await test.paint(); await result;
  assert.equal(test.events.at(-1), 'join');

  // Start failure and leaving while start is in flight must not force navigation or join.
  test = harness(); test.context.failStart = true;
  await assert.rejects(test.call('startNotes("mid", true)'), /capture failed/);
  assert.deepEqual(test.events, ['start']);
  test = harness();
  let finishStart;
  test.context.startGate = new Promise(resolve => { finishStart = resolve; });
  result = test.call('startNotes("mid", true)');
  const navigationRejected = assert.rejects(result, /navigation changed/);
  test.context.location.hash = '#/todos'; finishStart(); await navigationRejected;
  assert.deepEqual(test.events, ['start']);

  // Calendar popup token is removed before rendering and never resent on a route refresh.
  test = harness(); test.context.location.hash = '#/m/mid?join=nonce';
  test.call('route()');
  assert.equal(test.context.location.hash, '#/m/mid');
  assert.ok(test.events.indexOf('remove-token') < test.events.indexOf('render'));
  await test.rendered(); await test.paint(); await test.paint();
  assert.equal(test.events.filter(event => event === 'join').length, 1);
  test.call('route()'); await test.rendered();
  assert.equal(test.frames.length, 0);
  assert.equal(test.events.filter(event => event === 'join').length, 1);

  // Failed render, failed readiness (including navigation away), or launch rejection never retries.
  test = harness(); result = test.call('openNotes("mid", "nonce")');
  const rejection = assert.rejects(result, /render failed/);
  await test.failedRender(); await rejection;
  assert.ok(!test.events.includes('join'));
  for (const change of ['navigation', 'disconnected', 'replaced', 'hidden', 'missing']) {
    test = harness(); result = test.call('openNotes("mid", "nonce")');
    const rejected = assert.rejects(result, /no longer ready/);
    await test.rendered();
    if (change === 'navigation') test.context.location.hash = '#/todos';
    if (change === 'disconnected') test.note.isConnected = false;
    if (change === 'replaced') test.context.currentNote = {isConnected: true};
    if (change === 'hidden') test.context.document.visibilityState = 'hidden';
    if (change === 'missing') test.context.currentNote = null;
    await test.paint(); await test.paint(); await rejected;
    assert.ok(!test.events.includes('join'), change);
  }
  test = harness(); test.context.failJoin = true;
  result = test.call('openNotes("mid", "nonce")');
  const launchRejected = assert.rejects(result, /launch failed/);
  await test.rendered(); await test.paint(); await test.paint(); await launchRejected;
  assert.equal(test.events.filter(event => event === 'join').length, 1);
  assert.equal(test.context.location.hash, '#/m/mid');

  // Take notes keeps the recording/render path without a readiness POST or paint wait.
  test = harness(); result = test.call('startNotes("mid", false)');
  await flush(); await test.rendered(); await result;
  assert.equal(test.frames.length, 0); assert.ok(!test.events.includes('join'));

  // Verify the helpers are wired into both real UI entry points, not just tested in isolation.
  assert.match(between('view.querySelectorAll("button[data-ev]")', 'function alertErr'), /await openNotes\(result.id, result.join_token\)/);
  assert.match(between('const act =', 'if \(m.cal_uid\)'), /await startNotes\(mid, join\)/);
  assert.match(source, /if \(location.hash !== notesHash\) throw new Error/);
  console.log('PASS notes render/paint/focus before join, both in-app entries, popup one-shot route, failures and Take notes');
})().catch(error => { console.error(error); process.exitCode = 1; });
