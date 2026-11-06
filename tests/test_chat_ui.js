// Step 2 offline shell and target-race tests. No listener, provider or live DB.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { JSDOM } = require('jsdom');
const root = path.join(__dirname, '..');
const source = fs.readFileSync(path.join(root, 'mn/static/chat.js'), 'utf8');
const html = fs.readFileSync(path.join(root, 'mn/static/index.html'), 'utf8').replace(/<script[^>]*><\/script>/g, '');
const tick = async () => { for (let index = 0; index < 100; index++) await Promise.resolve(); };
const deferred = () => { let resolve; const promise = new Promise(value => { resolve = value; }); return { promise, resolve }; };
let cases = 0;
async function test(name, action) { await action(); cases++; console.log('ok', name); }
function fixture() {
  const dom = new JSDOM(html, { url: 'http://127.0.0.1:8787/#/', runScripts: 'outside-only', pretendToBeVisual: true });
  const win = dom.window, doc = win.document, shell = doc.getElementById('chatSidebar');
  shell.remove(); win.eval(source); doc.body.append(shell);
  const calls = [], timers = [], messages = [], turns = new Map();
  let latest = null, next = 1, signed = 0, confirm = true, intercept = null;
  const conversations = [{ id: 'c1', archived: false, created_at: 1 }];
  async function request(url, options = {}) {
    calls.push({ url, ...options });
    if (intercept) { const value = intercept(url, options); if (value !== undefined) return value; }
    if (url === '/api/chat/default') return conversations.at(-1);
    if (url === '/api/chat/conversations' && !options.method) return conversations;
    if (url === '/api/chat/conversations') { conversations.at(-1).archived = true; const value = { id: 'c' + (conversations.length + 1), archived: false, created_at: 2 }; conversations.push(value); latest = null; return value; }
    if (url.includes('/messages')) return { messages: messages.filter(item => !url.includes('before=') || item.sequence < Number(url.split('before=')[1])), next_before: 1, has_more: false };
    if (url.endsWith('/latest-turn')) return latest;
    if (url.includes('/context')) return options.method ? {} : { events: [], has_more: false, next_after: 0 };
    if (url.endsWith('/turns')) {
      const value = { id: 't' + next++, state: 'queued', target: options.body.target };
      turns.set(value.id, value); latest = value;
      messages.push({ sequence: messages.length + 1, text: options.body.message, role: 'user', target: value.target }); return value;
    }
    const id = url.split('/')[4];
    if (url.includes('/events')) return { events: [{ sequence: 1, kind: 'queued', payload: {} }].filter(item => item.sequence > Number(url.split('after=')[1])), has_more: false, next_after: 1 };
    if (url.endsWith('/cancel')) { turns.get(id).state = 'cancelled'; return turns.get(id); }
    if (url.endsWith('/retry-session')) { turns.get(id).state = 'queued'; return turns.get(id); }
    if (url.startsWith('/api/chat/turns/')) return turns.get(id);
    throw new Error('Unexpected endpoint ' + url);
  }
  const ui = win.MNChatFactory({ document: doc, request, storage: win.localStorage, confirm: () => confirm,
    auth: async () => { signed++; }, delay: fn => { timers.push(fn); return timers.length; }, cancelDelay: () => {} });
  const metadata = ref => ({ ref, revision: 3, content_hash: 'a'.repeat(64), title: ref });
  const target = ref => ({ ref, title: ref, metadata: async () => metadata(ref), prepare: async () => ({ ...metadata(ref), editor_generation: 8, selection: '' }) });
  return { dom, win, doc, ui, calls, messages, turns, timers, target, metadata,
    setIntercept: value => { intercept = value; }, setConfirm: value => { confirm = value; }, get signed() { return signed; } };
}
(async () => {
  await test('persistent sibling, composer and scroll survive navigation', async () => {
    const f = fixture(); await f.ui.start(); await f.ui.navigate(f.target('page:A'));
    const composer = f.doc.getElementById('chatComposer'), history = f.doc.getElementById('chatHistory');
    composer.value = 'retained draft'; composer.dispatchEvent(new f.win.Event('input')); history.scrollTop = 31;
    f.doc.getElementById('view').replaceChildren(f.doc.createElement('h2'));
    await f.ui.navigate(f.target('page:B'));
    assert.equal(composer.value, 'retained draft'); assert.equal(history.scrollTop, 31);
    assert.equal(f.doc.getElementById('chatSidebar').parentElement, f.doc.body);
    f.ui.open(); f.ui.close(); assert.equal(composer.value, 'retained draft'); f.dom.window.close();
  });
  await test('A/B metadata request races cannot restore stale A', async () => {
    const f = fixture(); await f.ui.start(); const wait = deferred();
    const a = f.target('page:A'); a.metadata = () => wait.promise;
    const flight = f.ui.navigate(a); await f.ui.navigate(f.target('page:B')); wait.resolve(f.metadata('page:A')); await flight;
    assert.equal(f.ui.state.target.ref, 'page:B'); assert.match(f.doc.getElementById('chatContext').textContent, /page:B/);
    assert.equal(f.calls.filter(call => call.options?.target?.ref === 'page:A').length, 0); f.dom.window.close();
  });
  await test('pending save plus navigation rejects send and retains input', async () => {
    const f = fixture(); await f.ui.start(); const wait = deferred(), a = f.target('page:A'); a.prepare = () => wait.promise;
    await f.ui.navigate(a); f.doc.getElementById('chatComposer').value = 'question';
    const flight = f.ui.submit(); await f.ui.navigate(f.target('page:B')); wait.resolve({ ...f.metadata('page:A'), editor_generation: 2 }); await flight;
    assert.equal(f.calls.filter(call => call.url.endsWith('/turns')).length, 0);
    assert.equal(f.doc.getElementById('chatComposer').value, 'question'); f.dom.window.close();
  });
  await test('save error blocks submission without overwriting editor or composer', async () => {
    const f = fixture(); await f.ui.start(); const a = f.target('page:A'); a.prepare = async () => { throw new Error('Save failed'); };
    await f.ui.navigate(a); f.doc.getElementById('chatComposer').value = 'still here'; await f.ui.submit();
    assert.match(f.doc.getElementById('chatStatus').textContent, /Save failed/); assert.equal(f.messages.length, 0);
    assert.equal(f.doc.getElementById('chatComposer').value, 'still here'); f.dom.window.close();
  });
  await test('running A turn remains A after B; newer composer typing preserved', async () => {
    const f = fixture(); await f.ui.start(); await f.ui.navigate(f.target('page:A')); const wait = deferred();
    f.setIntercept((url, opts) => url.endsWith('/turns') ? wait.promise.then(() => { const value = { id: 'ta', state: 'running', target: opts.body.target }; f.turns.set('ta', value); return value; }) : undefined);
    const composer = f.doc.getElementById('chatComposer'); composer.value = 'sent A'; const flight = f.ui.submit(); await tick();
    composer.value = 'new typing'; composer.dispatchEvent(new f.win.Event('input')); await f.ui.navigate(f.target('page:B')); wait.resolve(); await flight;
    assert.equal(f.ui.state.turn.target.ref, 'page:A'); assert.match(f.doc.getElementById('chatStatus').textContent, /target page:A/);
    assert.equal(composer.value, 'new typing'); assert.equal(f.calls.find(call => call.url.endsWith('/turns')).body.target.editor_generation, 8);
    f.doc.getElementById('chatCancel').click(); await tick(); assert.equal(f.ui.state.turn.state, 'cancelled'); f.dom.window.close();
  });
  await test('lost send response explicit retry retains identical pinned request', async () => {
    const f = fixture(); await f.ui.start(); await f.ui.navigate(f.target('page:A'));
    f.doc.getElementById('chatComposer').value = 'retry me'; let attempts = 0;
    f.setIntercept(url => { if (url.endsWith('/turns') && ++attempts === 1) throw new Error('connection lost'); });
    await f.ui.submit(); const pending = structuredClone(f.ui.state.pending); assert.ok(pending);
    await f.ui.navigate(f.target('page:B')); await f.ui.submit(true);
    const sends = f.calls.filter(call => call.url.endsWith('/turns')); assert.equal(JSON.stringify(sends[1].body), JSON.stringify(pending));
    assert.equal(f.ui.state.turn.target.ref, 'page:A'); f.dom.window.close();
  });
  await test('session required is durable, foreground signin never auto retries', async () => {
    const f = fixture(); await f.ui.start(); await f.ui.navigate(f.target('page:A')); f.doc.getElementById('chatComposer').value = 'question'; await f.ui.submit();
    f.ui.state.turn.state = 'session_required'; await f.ui.poll();
    assert.equal(f.doc.getElementById('chatRetrySession').hidden, false); assert.equal(f.signed, 0);
    f.doc.getElementById('chatSignin').click(); await tick(); assert.equal(f.signed, 1);
    assert.equal(f.calls.filter(call => call.url.endsWith('/retry-session')).length, 0);
    f.doc.getElementById('chatRetrySession').click(); await tick(); assert.equal(f.ui.state.turn.state, 'queued'); f.dom.window.close();
  });
  await test('pagination merges losslessly, preserves scroll anchor and safe DOM', async () => {
    const f = fixture(); f.setIntercept(url => url.includes('/messages') ? { messages: url.includes('before=') ? [{ sequence: 1, text: '<img src=x onerror=alert(1)>', role: 'assistant', target: null }] : [{ sequence: 2, text: 'latest', role: 'user', target: null }], next_before: url.includes('before=') ? 1 : 2, has_more: !url.includes('before=') } : undefined);
    await f.ui.start(); const box = f.doc.getElementById('chatHistory'); box.scrollTop = 17;
    await f.ui.loadMessages(true); assert.equal(box.children.length, 2); assert.equal(box.scrollTop, 17);
    assert.equal(box.querySelector('img'), null); assert.match(box.textContent, /<img/); f.dom.window.close();
  });
  await test('new conversation confirmation archives, archived history read only', async () => {
    const f = fixture(); await f.ui.start(); f.setConfirm(false); f.doc.getElementById('chatNew').click(); await tick(); assert.equal(f.ui.state.conversation, 'c1');
    f.setConfirm(true); f.doc.getElementById('chatNew').click(); await tick(); assert.equal(f.ui.state.conversation, 'c2');
    assert.equal(f.calls.some(call => call.method === 'DELETE'), false);
    await f.ui.selectConversation({ id: 'c1', archived: true }); assert.equal(f.doc.getElementById('chatComposer').disabled, true); f.dom.window.close();
  });
  await test('late running poll cannot undo acknowledged cancellation', async () => {
    const f = fixture(); await f.ui.start(); await f.ui.navigate(f.target('page:A'));
    f.doc.getElementById('chatComposer').value = 'question'; await f.ui.submit();
    const wait = deferred(); let held = false;
    f.setIntercept(url => { if (url === '/api/chat/turns/t1' && !held) { held = true; return wait.promise; } });
    const flight = f.ui.poll(); await tick(); f.doc.getElementById('chatCancel').click(); await tick();
    wait.resolve({ id: 't1', state: 'running', target: f.target('page:A') }); await flight;
    assert.equal(f.ui.state.turn.state, 'cancelled'); f.dom.window.close();
  });
  await test('only route success changes active chip; pending blocks submission', async () => {
    const f = fixture(); await f.ui.start(); await f.ui.navigate(f.target('page:A'));
    f.win.dispatchEvent(new f.win.CustomEvent('mn:route-pending')); assert.equal(f.ui.state.ready, false); assert.equal(f.ui.state.target.ref, 'page:A');
    f.win.dispatchEvent(new f.win.CustomEvent('mn:route-success', { detail: { target: f.target('page:B') } })); await tick(); assert.equal(f.ui.state.target.ref, 'page:B'); f.dom.window.close();
  });
  console.log(cases + ' chat UI tests passed');
})().catch(error => { console.error(error); process.exit(1); });
