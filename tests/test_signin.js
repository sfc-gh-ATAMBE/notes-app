// Actual app DOM/coordinator; offline transport and deterministic timers only.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { JSDOM } = require('jsdom');
const root = path.join(__dirname, '..');
const html = fs.readFileSync(path.join(root, 'mn/static/index.html'), 'utf8').replace(/<script[^>]*><\/script>/g, '');
const source = ['editor.js', 'workspace.js', 'app.js'].map(file => fs.readFileSync(path.join(root, 'mn/static', file), 'utf8')).join('\n');
const flush = async () => { for (let count = 0; count < 150; count++) await Promise.resolve(); };
const reply = value => ({ ok: true, json: async () => structuredClone(value) });
const deferred = () => { let resolve, reject; const promise = new Promise((yes, no) => { resolve = yes; reject = no; }); return { promise, resolve, reject }; };
const openApps = new Set();
const deadline = setTimeout(() => { for (const app of openApps) app.close(); console.error('Auth suite deadline exceeded'); process.exit(1); }, 20000);
function shared() {
  return { storage: new Map(), tabs: [], channels: new Set(), locked: false, messages: 0,
    locks: { async request(name, options, callback) {
      if (this.owner.locked) return callback(null);
      this.owner.locked = true;
      try { return await callback({ name }); } finally { this.owner.locked = false; }
    } } };
}
function setup({ hash = '#/', locks = true, hidden = false, group = shared(), sessionMark = false, status = 'idle', failStatus = false } = {}) {
  group.locks.owner = group;
  const dom = new JSDOM(html, { url: 'http://127.0.0.1:8787/' + hash, runScripts: 'outside-only', pretendToBeVisual: true });
  const win = dom.window, doc = win.document, timers = new Map(); let next = 0, visibility = hidden ? 'hidden' : 'visible';
  Object.defineProperty(doc, 'visibilityState', { get: () => visibility });
  if (locks) Object.defineProperty(win.navigator, 'locks', { value: group.locks });
  Object.defineProperty(win, 'localStorage', { value: {
    getItem: key => group.storage.get(key) || null,
    setItem(key, value) {
      group.storage.set(key, String(value));
      for (const tab of group.tabs) if (tab.win !== win) tab.win.dispatchEvent(new tab.win.StorageEvent('storage', { key, newValue: String(value) }));
    }, removeItem: key => group.storage.delete(key)
  } });
  if (sessionMark) win.sessionStorage.setItem('meeting-notes:snowflake-auto', '1');
  win.BroadcastChannel = class {
    constructor(name) { this.name = name; this.win = win; group.channels.add(this); }
    postMessage(data) { group.messages++; for (const channel of group.channels) if (channel.win !== win) channel.onmessage?.({ data }); }
    close() { group.channels.delete(this); }
  };
  win.setTimeout = (fn, delay) => { const id = ++next; timers.set(id, { fn, delay }); return id; };
  win.clearTimeout = id => timers.delete(id);
  win.structuredClone = structuredClone; win.CSS = { escape: value => value };
  win.alert = message => { throw new Error(message); };
  const control = { states: { snowflake: { status }, calendar: { status: 'signed_in' }, slack: { status: 'signed_in' }, drive: { status: 'signed_in' } }, posts: [], reads: 0, failStatus, statusFlight: null, postFlight: null, failPost: false };
  win.fetch = async (url, options = {}) => {
    if (url === '/api/signin/status') {
      control.reads++;
      if (control.statusFlight) return control.statusFlight.promise;
      if (control.failStatus) throw new Error('Private diagnostics');
      return reply(control.states);
    }
    if (url === '/api/snowflake/signin' || url.startsWith('/api/signin/')) {
      assert.equal(options.method, 'POST'); control.posts.push(url);
      if (control.postFlight) return control.postFlight.promise;
      if (control.failPost) throw new Error('Private diagnostics');
      const service = url === '/api/snowflake/signin' ? 'snowflake' : url.split('/').pop();
      control.states[service] = { status: 'signing_in' }; return reply(control.states[service]);
    }
    if (url === '/api/workstreams') return reply([]);
    if (url === '/api/todos') return reply({ items: [], suggested: [], version: 0, slack_poll: { status: 'needs_signin' } });
    if (url === '/api/state') return reply({ upcoming: [], meetings: [], recording: null, recorder: {} });
    if (url === '/api/calendar/insights') return reply({ status: 'ready', conflicts: [], notices: [] });
    throw new Error('Unexpected endpoint ' + url);
  };
  const tab = { win, doc, control }; group.tabs.push(tab);
  win.eval(source);
  const app = { ...tab, group, timers, async fire(delay) {
    const entry = [...timers.entries()].find(([, timer]) => timer.delay === delay);
    assert.ok(entry, 'timer ' + delay); timers.delete(entry[0]); entry[1].fn(); await flush();
  }, async visible(value) { visibility = value ? 'visible' : 'hidden'; doc.dispatchEvent(new win.Event('visibilitychange')); await flush(); },
  async navigate(hash) { win.history.replaceState(null, '', hash); win.dispatchEvent(new win.HashChangeEvent('hashchange')); await flush(); },
  close() { for (const channel of group.channels) if (channel.win === win) channel.close(); openApps.delete(app); timers.clear(); group.tabs.splice(group.tabs.indexOf(tab), 1); dom.window.close(); },
  button() { return doc.querySelector('.home-snow-signin'); },
  text() { return doc.querySelector('.snowflake-status')?.textContent || ''; } };
  openApps.add(app); return app;
}
(async () => {
  let app = setup(); await flush();
  assert.deepEqual(app.control.posts, ['/api/snowflake/signin']);
  assert.match(app.text(), /signing in/); assert.equal(app.button().disabled, true);
  assert.equal(app.doc.querySelector('.snow-signin').disabled, true, 'TODO shares busy coordinator');
  app.win.eval("startSignin('snowflake'); startSignin('drive')"); await flush();
  assert.equal(app.control.posts.length, 1, 'same-app explicit entry points deduplicate');
  app.control.states.snowflake.status = 'error'; await app.fire(1500);
  assert.match(app.button().textContent, /Retry/); assert.equal(app.button().disabled, false);
  await app.fire(15000); assert.equal(app.control.posts.length, 1, 'error polling never retries POST');
  app.button().click(); await flush(); assert.equal(app.control.posts.length, 2);
  app.control.states.snowflake.status = 'signed_in'; await app.fire(1500);
  assert.match(app.text(), /signed in/); assert.equal(app.button().hidden, true);
  app.control.states.drive.status = 'idle'; app.win.eval('refreshSignin()'); await flush();
  assert.equal(app.control.posts.length, 2, 'no automatic other provider login');
  const icon = app.doc.querySelector('.signin-icon'); icon.click();
  const drive = [...app.doc.querySelectorAll('.signin-services button')].find(button => button.textContent.startsWith('Drive'));
  drive.click(); await flush(); assert.equal(app.control.posts.at(-1), '/api/signin/drive');
  app.doc.querySelector('.signin-dismiss').click(); assert.equal(app.doc.querySelector('#signinPanel').hidden, true);
  icon.click(); icon.dispatchEvent(new app.win.KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
  assert.equal(app.doc.querySelector('#signinPanel').hidden, true); assert.equal(app.doc.activeElement, icon);
  await app.navigate('#/tasks'); const reads = app.control.reads;
  assert.equal(app.doc.querySelector('#homeSignin'), null);
  assert.equal([...app.timers.values()].filter(timer => [1500, 15000].includes(timer.delay)).length, 2, 'task refresh and shared TODO auth status each retain one timer');
  await app.fire(1500); assert.ok(app.control.reads > reads, 'TODO keeps provider status reconciled off Home'); app.close();

  app = setup({ locks: false }); await flush();
  assert.equal(app.control.posts.length, 0, 'no Web Locks means explicit-only, not a localStorage race');
  assert.match(app.text(), /signed out/); app.button().click(); await flush();
  assert.equal(app.control.posts.length, 1); app.close();
  for (const options of [{ hidden: true }, { hash: '#/tasks' }, { sessionMark: true }, { status: 'error' }, { status: 'signing_in' }, { failStatus: true }]) {
    app = setup(options); await flush(); assert.equal(app.control.posts.length, 0, JSON.stringify(options));
    if (options.hidden) { await app.visible(true); assert.equal(app.control.posts.length, 1, 'first visible known-idle Home attempts once'); }
    app.close();
  }
  app = setup({ hidden: true }); await flush();
  app.control.states.snowflake.status = 'signed_in'; await app.visible(true); assert.equal(app.control.posts.length, 0);
  await app.visible(false); app.control.states.snowflake.status = 'idle'; await app.visible(true);
  assert.match(app.text(), /signed out/); assert.equal(app.control.posts.length, 0, 'hidden expiry reconciles but does not reset session attempt mark'); app.close();

  const group = shared(); const first = setup({ group }), second = setup({ group }); await flush();
  assert.equal(first.control.posts.length + second.control.posts.length, 1, 'two concurrent Home tabs produce one POST');
  assert.ok(group.messages); assert.equal(group.storage.has('meeting-notes:snowflake-attempt'), true);
  first.close(); second.close();
  group.storage.set('meeting-notes:snowflake-attempt', String(Date.now()));
  app = setup({ group }); await flush(); assert.equal(app.control.posts.length, 0, 'new tab respects shared cooldown');
  app.win.localStorage.setItem('meeting-notes:snowflake-attempt', String(Date.now() - 180000));
  app.win.eval('refreshSignin()'); await flush(); assert.equal(app.control.posts.length, 0, 'cooldown expiry cannot form an automatic loop'); app.close();

  app = setup({ locks: false }); await flush();
  // Old GET success and error are equally unable to overwrite newer POST state.
  for (const failure of [false, true]) {
    app.control.states.snowflake.status = 'idle'; app.win.eval('refreshSignin()'); await flush();
    const old = deferred(); app.control.statusFlight = old;
    app.win.eval('refreshSignin()'); await flush(); app.control.statusFlight = null;
    app.button().click(); await flush(); assert.match(app.text(), /signing in/);
    if (failure) old.reject(new Error('old failure')); else old.resolve(reply({ snowflake: { status: 'idle' } }));
    await flush(); assert.match(app.text(), /signing in/);
  }
  app.close();

  app = setup({ locks: false }); await flush(); app.control.failPost = true;
  app.button().click(); await flush();
  assert.match(app.text(), /may still/); assert.match(app.button().textContent, /Check/);
  assert.doesNotMatch(app.doc.querySelector('#homeSignin').textContent, /Private/);
  app.control.failPost = false; app.button().click(); await flush();
  assert.equal(app.control.posts.length, 1, 'check after network failure is GET-only');
  app.button().click(); await flush(); assert.equal(app.control.posts.length, 2, 'verified idle permits explicit retry'); app.close();

  app = setup({ locks: false }); await flush(); const stalled = deferred(); app.control.postFlight = stalled;
  app.button().click(); await flush(); await app.fire(10000);
  assert.match(app.text(), /may still/); assert.equal(app.button().disabled, false);
  app.control.postFlight = null; app.control.states.snowflake.status = 'signing_in';
  app.button().click(); await flush(); assert.equal(app.control.posts.length, 1, 'timeout cannot re-POST');
  app.control.states.snowflake.status = 'signed_in'; await app.visible(false); await app.visible(true);
  stalled.reject(new Error('late POST error')); await flush();
  assert.match(app.text(), /signed in/); assert.equal(app.button().hidden, true, 'late timeout failure does not replace reconciled success'); app.close();

  app = setup({ locks: false }); await flush(); const stalledGet = deferred(); app.control.statusFlight = stalledGet;
  app.win.eval('refreshSignin()'); await flush(); await app.fire(10000);
  assert.match(app.button().textContent, /Check/); assert.equal(app.control.posts.length, 0);
  app.control.statusFlight = null; app.control.states.snowflake.status = 'signed_in';
  await app.visible(false); await app.visible(true); stalledGet.resolve(reply({ snowflake: { status: 'idle' } })); await flush();
  assert.match(app.text(), /signed in/); app.close();
  app = setup({ hidden: true }); await flush();
  app.doc.querySelector('.signin-pause').click(); await app.visible(true);
  assert.equal(app.control.posts.length, 0, 'disable automatic attempt is respected');
  app.button().click(); await flush(); assert.equal(app.control.posts.length, 1, 'explicit action remains available'); app.close();

  app = setup({ hidden: true }); await flush();
  const navigationGet = deferred(); app.control.statusFlight = navigationGet;
  await app.visible(true); await app.navigate('#/tasks');
  app.control.statusFlight = null; navigationGet.resolve(reply(app.control.states)); await flush();
  assert.equal(app.control.posts.length, 0, 'status arriving after leaving Home never auto-signs in');
  await app.navigate('#/'); await flush(); assert.equal(app.control.posts.length, 1);
  await app.navigate('#/tasks'); app.control.states.snowflake.status = 'idle'; await app.navigate('#/');
  assert.equal(app.control.posts.length, 1, 'navigation cannot reset automatic attempt'); app.close();

  app = setup({ locks: false }); await flush();
  const unknown = deferred(); app.control.postFlight = unknown; app.button().click(); await flush();
  unknown.resolve(reply({ status: 'unexpected' })); await flush();
  assert.match(app.button().textContent, /Check/); app.win.eval("startSignin('snowflake')"); await flush();
  assert.equal(app.control.posts.length, 1, 'even direct coordinator retry first checks unknown POST outcome'); app.close();

  app = setup({ sessionMark: true }); await flush();
  app.group.locks.request = async () => { throw new Error('lock denied'); };
  app.button().click(); await flush(); assert.match(app.text(), /coordination unavailable/);
  assert.equal(app.control.posts.length, 0); assert.match(app.button().textContent, /Check/); app.close();

  const updates = shared(); const observer = setup({ group: updates, locks: false, sessionMark: true }); await flush();
  observer.control.states.snowflake.status = 'signed_in';
  const broadcaster = [...updates.channels].find(channel => channel.win === observer.win && channel.name === 'meeting-notes-signin');
  broadcaster.onmessage({ data: { type: 'status' } }); await flush(); assert.match(observer.text(), /signed in/);
  observer.control.states.snowflake.status = 'error';
  observer.win.dispatchEvent(new observer.win.StorageEvent('storage', { key: 'meeting-notes:snowflake-attempt', newValue: String(Date.now()) }));
  await flush(); assert.match(observer.button().textContent, /Retry/); assert.equal(observer.control.posts.length, 0); observer.close();
  console.log('PASS Home visible idle once, explicit-only fallback, TODO/provider dedup, cross-tab locks/cooldown/session/events, hidden expiry/refocus, stale GET success/error, bounded GET/POST failure/timeout without retry loops');
})().catch(error => { console.error(error); process.exitCode = 1; }).finally(() => {
  clearTimeout(deadline); for (const app of openApps) app.close();
});
