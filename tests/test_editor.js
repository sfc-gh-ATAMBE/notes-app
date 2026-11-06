// Offline tests exercise the real bundled editor and client UI; no running server or network.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { JSDOM } = require('jsdom');
const root = path.join(__dirname, '..');
const dom = new JSDOM('<main id="view"></main>', { url: 'http://127.0.0.1:8787/', runScripts: 'outside-only', pretendToBeVisual: true });
const window = dom.window;
window.structuredClone = structuredClone;
window.confirm = () => true;
window.eval(fs.readFileSync(path.join(root, 'mn/static/editor.js'), 'utf8'));
const { DraftSession, mount, safeUrl, render } = window.MNEditor;
const body = text => ({ type: 'doc', content: [{ type: 'paragraph', content: text ? [{ type: 'text', text }] : [] }] });
const storage = () => { const data = new Map(); return { getItem: key => data.get(key) || null, setItem: (key, value) => data.set(key, value), removeItem: key => data.delete(key), data }; };

(async () => {
  const summaryDoc = window.MNEditor.fromMarkdown('## Decision\n\n**Keep this**\n\n- First\n- Second');
  assert.equal(summaryDoc.content[0].type, 'heading');
  assert.match(window.MNEditor.toMarkdown(summaryDoc), /## Decision/);
  assert.match(window.MNEditor.toMarkdown(summaryDoc), /\*\*Keep this\*\*/);
  let store = storage();
  const initial = { title: 'Note', body: body('Start'), revision: 3 };
  let session = new DraftSession({ key: 'page:a', document: initial, storage: store, save: async () => { throw new Error('offline'); } });
  session.edit({ body: body('Draft') });
  assert.equal(await session.save(), false); assert.equal(session.error, 'offline'); assert.ok(store.data.size);
  session.dispose();
  session = new DraftSession({ key: 'page:a', document: initial, storage: store, save: async (sent, revision) => ({ ...sent, revision: revision + 1 }) });
  assert.equal(session.document.body.content[0].content[0].text, 'Draft'); assert.ok(session.dirty); assert.ok(session.recovered);
  assert.equal(await session.save(), true); assert.equal(store.data.size, 0); assert.equal(session.remote.revision, 4);
  session.dispose();

  store = storage(); let finish;
  session = new DraftSession({ key: 'inflight', document: initial, storage: store, save: sent => new Promise(resolve => { finish = () => resolve({ ...sent, revision: 4 }); }) });
  session.edit({ title: 'First' }); const pending = session.save(); session.edit({ title: 'Second' });
  finish(); await pending; assert.ok(session.dirty); assert.equal(session.document.title, 'Second'); assert.ok(store.data.size); session.dispose();

  store = storage(); const latest = { ...initial, title: 'Remote', revision: 4 };
  session = new DraftSession({ key: 'conflict', document: initial, storage: store, save: async () => { throw Object.assign(new Error('Conflict'), { status: 409, data: { document: latest } }); } });
  session.edit({ title: 'Local', deliverable: true }); await session.save(); assert.equal(session.conflict.revision, 4); assert.ok(store.data.size);
  session.send = async (sent, revision) => { assert.equal(revision, 4); return { ...sent, revision: 5 }; };
  await session.keepDraft(); assert.equal(session.document.deliverable, true); assert.equal(session.document.title, 'Local'); assert.equal(store.data.size, 0); session.dispose();

  session = new DraftSession({ key: 'reload', document: initial, storage: store, save: async () => initial });
  session.edit({ title: 'Lost local' }); session.conflict = latest; session.reload(); assert.equal(session.document.title, 'Remote'); assert.equal(store.data.size, 0); session.dispose();
  store.setItem('rich-draft:stale', JSON.stringify({ document: initial, baseRevision: 3 }));
  session = new DraftSession({ key: 'stale', document: latest, storage: store, save: async () => latest });
  assert.equal(session.conflict.revision, 4); assert.equal(await session.save(), false); assert.ok(store.data.size); session.dispose();

  // Late success/409/error from a disposed session cannot erase or replace a reopened draft.
  for (const outcome of ['success', '409', 'error']) {
    for (const newerDuringSave of [false, true]) {
      store = storage(); let settle;
      const old = new DraftSession({ key: 'reopened', document: initial, storage: store,
        save: sent => new Promise((resolve, reject) => { settle = () => outcome === 'success'
          ? resolve({ ...sent, revision: 4 })
          : reject(Object.assign(new Error(outcome), outcome === '409' ? { status: 409, data: { document: latest } } : {})); }) });
      old.edit({ title: 'Old sent' }); const flight = old.save();
      if (newerDuringSave) old.edit({ title: 'Old unsent' });
      old.dispose();
      const reopened = new DraftSession({ key: 'reopened', document: initial, storage: store, autosave: false,
        save: async sent => ({ ...sent, revision: 5 }) });
      reopened.edit({ title: 'New session draft' });
      const retained = store.getItem('rich-draft:reopened');
      settle(); await flight;
      assert.equal(store.getItem('rich-draft:reopened'), retained, outcome + ' leaves newer owner/generation untouched');
      old.dispose(); assert.equal(store.getItem('rich-draft:reopened'), retained);
      reopened.dispose();
    }
  }
  // Storage writes from another tab also supersede this session's last retained value.
  store = storage(); let settleOtherTab;
  const otherTab = new DraftSession({ key: 'other-tab', document: initial, storage: store,
    save: sent => new Promise(resolve => { settleOtherTab = () => resolve({ ...sent, revision: 4 }); }) });
  otherTab.edit({ title: 'This tab' }); const otherTabFlight = otherTab.save(); otherTab.dispose();
  const externalDraft = JSON.stringify({ document: { ...initial, title: 'Other tab' }, baseRevision: 3, owner: 'external', generation: 7 });
  store.setItem('rich-draft:other-tab', externalDraft); settleOtherTab(); await otherTabFlight;
  assert.equal(store.getItem('rich-draft:other-tab'), externalDraft);
  // Explicit-save sessions participate in pending/navigation without implicit writes.
  store = storage(); let settleExplicit, explicitWrites = 0;
  const explicit = new DraftSession({ key: 'explicit', document: initial, storage: store, autosave: false,
    save: sent => { explicitWrites++; return new Promise(resolve => { settleExplicit = () => resolve({ ...sent, revision: 4 }); }); } });
  const untrack = window.MNEditor.track(explicit);
  explicit.edit({ title: 'Reviewed' }); assert.equal(window.MNEditor.pending(), true);
  await window.MNEditor.flush(); await window.MNEditor.finishAll(); assert.equal(explicitWrites, 0);
  const explicitFlight = explicit.save(); explicit.edit({ title: 'Not reviewed yet' }); settleExplicit(); await explicitFlight;
  await new Promise(resolve => window.setTimeout(resolve, 1000));
  assert.equal(explicitWrites, 1); assert.ok(explicit.dirty); assert.equal(explicit.timer, undefined);
  assert.ok(store.getItem('rich-draft:explicit')); untrack(); assert.equal(window.MNEditor.pending(), false);

  // Completion is distinct from autosave, including finish while a save is in flight.
  let completions = [], acknowledged;
  const completion = new DraftSession({ key: 'completion', document: initial, storage: storage(),
    save: sent => new Promise(resolve => { acknowledged = () => resolve({ ...sent, revision: 4 }); }),
    onFinish: value => { completions.push(value.revision); } });
  completion.edit({ title: 'Finished note' });
  const saving = completion.save(); assert.equal(completions.length, 0);
  const finishing = completion.finish(); acknowledged(); await saving; await finishing;
  assert.deepEqual(completions, [4]); completion.dispose();
  const finishedElement = window.document.createElement('div'); window.document.body.append(finishedElement);
  let finishCount = 0;
  const finishedEditor = mount(finishedElement, { key: 'finish-ui', document: initial, storage: storage(),
    save: async (sent, revision) => ({ ...sent, revision: revision + 1 }), onFinish: () => { finishCount++; } });
  finishedEditor.session.edit({ title: 'Autosaved' }); await finishedEditor.session.save(); assert.equal(finishCount, 0);
  const doneButton = [...finishedElement.querySelectorAll('button')].find(button => button.textContent === 'Done editing');
  assert.equal(doneButton, undefined);
  const shortcut = new window.KeyboardEvent('keydown', { key: 's', metaKey: true, bubbles: true, cancelable: true });
  finishedEditor.editor.view.dom.dispatchEvent(shortcut); assert.ok(shortcut.defaultPrevented);
  for (let count = 0; count < 20; count++) await Promise.resolve();
  assert.equal(finishCount, 1);
  const saveButton = [...finishedElement.querySelectorAll('button')].find(button => button.textContent === 'Save');
  assert.equal(saveButton.disabled, false); saveButton.click();
  for (let count = 0; count < 20; count++) await Promise.resolve();
  assert.equal(finishCount, 1);
  finishedEditor.session.edit({ title: 'Finish next revision' }); saveButton.click();
  for (let count = 0; count < 20; count++) await Promise.resolve();
  assert.equal(finishCount, 2); finishedEditor.destroy();

  for (const url of ['javascript:alert(1)', 'data:text/html,x', 'https://user@host/', 'https://host/\n']) assert.equal(safeUrl(url), false);
  const unsafe = body('<img src=x onerror=alert(1)>'); unsafe.content[0].content[0].marks = [{ type: 'link', attrs: { href: 'javascript:alert(1)' } }];
  const rendered = render(unsafe); assert.equal(rendered.querySelector('img'), null); assert.equal(rendered.querySelector('a'), null);
  assert.match(rendered.textContent, /<img/);

  const element = window.document.createElement('div'); window.document.body.append(element);
  const controller = mount(element, { key: 'real-editor', document: initial, storage: storage(), searchRefs: async () => [], save: async (sent, revision) => ({ ...sent, revision: revision + 1 }) });
  assert.ok(element.querySelector('.ProseMirror')); assert.equal(element.querySelectorAll('.rt-bar button').length, 14); // + Image, Image text
  assert.equal(element.querySelectorAll('.rt-bar .rt-icon').length, 11);
  for (const button of element.querySelectorAll('.rt-bar .rt-icon')) {
    assert.ok(button.querySelector('svg[aria-hidden="true"]')); assert.ok(button.getAttribute('aria-label'));
  }
  const internalLink = element.querySelector('.rt-bar [aria-label="Insert internal link"]');
  assert.equal(internalLink.className, 'rt-text'); assert.equal(internalLink.textContent, 'Internal link');
  assert.equal(internalLink.disabled, false);
  internalLink.click(); assert.equal(internalLink.disabled, true);
  element.querySelector('[aria-label="Internal link picker"] button').click();
  assert.equal(internalLink.disabled, false); assert.equal(window.document.activeElement, internalLink);
  const editor = controller.editor;
  editor.commands.setContent({ type: 'doc', content: [{ type: 'paragraph', content: [{ type: 'text', text: 'Formatted', marks: [{ type: 'bold' }, { type: 'italic' }, { type: 'underline' }, { type: 'link', attrs: { href: 'https://example.org' } }] }] }] });
  assert.ok(editor.getJSON().content[0].content[0].marks.some(mark => mark.type === 'underline'));
  await controller.session.save(); assert.equal(element.querySelector('.editor-status').textContent, 'Saved');
  const before = editor.getJSON(); editor.commands.setMeta('closeHistory', true);
  await new Promise(resolve => setTimeout(resolve, 550));
  editor.commands.insertContent(' More'); assert.notDeepEqual(editor.getJSON(), before);
  assert.ok(editor.commands.undo()); assert.equal(JSON.stringify(editor.getJSON()), JSON.stringify(before));
  const paste = new window.Event('paste', { bubbles: true, cancelable: true });
  paste.clipboardData = { getData: type => type === 'text/plain' ? '<script>untrusted</script>' : '<img onerror=alert(1)>' };
  editor.view.dom.dispatchEvent(paste); assert.ok(paste.defaultPrevented); assert.equal(element.querySelector('script'), null); assert.match(editor.getText(), /<script>untrusted/);
  controller.destroy(); assert.ok(window.MNEditor.pending() === false);

  // Actual workspace + app run with an in-memory server, covering routing and replace-all behavior.
  const html = fs.readFileSync(path.join(root, 'mn/static/index.html'), 'utf8').replace(/<script[^>]*><\/script>/g, '');
  const ui = new JSDOM(html, { url: 'http://127.0.0.1:8787/#/w/atlas', runScripts: 'outside-only', pretendToBeVisual: true });
  const client = ui.window; client.structuredClone = structuredClone; client.alert = error => { throw new Error(error); }; client.confirm = () => true;
  client.CSS = { escape: value => value };
  let savedItems, pageFinishes = 0;
  const streams = [{ id: 'atlas', name: 'Atlas', parent_id: null, archived: false, revision: 0, status: 'Not started', explanation: '', summary: '' },
    { id: 'other', name: 'Other', parent_id: null, archived: false, revision: 0, status: 'Not started', explanation: '', summary: '' }];
  const tasks = [{ id: 'task-one', title: 'In branch', body: '', workstream_id: 'atlas', done: false },
    { id: 'task-two', title: 'Outside branch', body: '', workstream_id: 'other', done: false }];
  let page = { id: 'page-one', title: 'Page', workstream_id: 'atlas', body: body('Hello'), pinned: false, deliverable: false, updated_at: 1700000000, pin_order: 0, revision: 0 };
  client.fetch = async (url, options = {}) => {
    let value;
    if (url === '/api/knowledge') value = { nodes: [], edges: [], workstreams: streams };
    else if (url === '/api/workstreams') value = streams;
    else if (url === '/api/note-pages/page-one/finish') { pageFinishes++; value = { queued: true }; }
    else if (url === '/api/workstreams/atlas') value = { workstream: streams[0], descendant_ids: ['atlas'], pages: [{ ...page, workstream_name: 'Atlas' }], meetings: [], notes: [] };
    else if (url === '/api/todos') {
      if (options.method === 'PUT') { savedItems = JSON.parse(options.body).items; value = { version: 1 }; }
      else value = { items: tasks, suggested: [], version: 0 };
    } else if (url === '/api/note-pages/page-one') {
      if (options.method === 'PUT') { const sent = JSON.parse(options.body); assert.equal(sent.base_revision, page.revision); page = { ...page, ...sent.fields, revision: page.revision + 1, updated_at: 1700001000 }; }
      value = page;
    } else throw new Error('Unexpected endpoint ' + url);
    return { ok: true, json: async () => structuredClone(value) };
  };
  client.eval(['editor.js', 'workspace.js', 'knowledge.js', 'app.js'].map(file => fs.readFileSync(path.join(root, 'mn/static', file), 'utf8')).join('\n'));
  const flush = async () => { for (let i = 0; i < 30; i++) await Promise.resolve(); };
  await flush();
  assert.ok(client.document.querySelector('.workstream-tree'));
  assert.equal(client.document.querySelectorAll('.todo-item').length, 1);
  const taskTitle = client.document.querySelector('.todo-item .tt');
  taskTitle.value = 'Edited'; taskTitle.dispatchEvent(new client.Event('input', { bubbles: true }));
  client.document.querySelector('.todo-save').click();
  await flush();
  assert.equal(savedItems.length, 2); assert.equal(savedItems[1].id, 'task-two');
  client.location.hash = '#/p/page-one'; await new Promise(resolve => client.setTimeout(resolve, 10)); await flush();
  assert.ok(client.document.querySelector('#pageEditor .ProseMirror'));
  assert.match(client.document.querySelector('#pageUpdated').textContent, /Last updated/);
  assert.equal(client.document.querySelector('#pageUpdated').textContent, client.lastUpdatedLabel(page.updated_at));
  const title = client.document.querySelector('#pageTitle'); title.value = 'Renamed'; title.dispatchEvent(new client.Event('input'));
  await client.MNEditor.flush(); assert.equal(page.title, 'Renamed');
  assert.equal(client.document.querySelector('#pageUpdated').textContent, client.lastUpdatedLabel(1700001000));
  const deliverable = client.document.querySelector('#pageDeliverable'); deliverable.checked = true; deliverable.dispatchEvent(new client.Event('change'));
  await client.MNEditor.flush(); assert.equal(page.deliverable, true); assert.equal(page.pinned, false);
  const pin = client.document.querySelector('#pagePinned'); pin.checked = true; pin.dispatchEvent(new client.Event('change'));
  await client.MNEditor.flush(); assert.ok(page.pinned);
  const metadataShortcut = new client.KeyboardEvent('keydown', { key: 's', metaKey: true, bubbles: true, cancelable: true });
  title.dispatchEvent(metadataShortcut); await flush(); assert.equal(pageFinishes, 1);
  // Recover classification in a retained page draft, including conflict reload.
  client.MNEditor.detach();
  client.localStorage.setItem('rich-draft:page:page-one', JSON.stringify({ baseRevision: page.revision,
    document: { ...page, deliverable: false } }));
  await client.notePage('page-one');
  assert.equal(client.document.querySelector('#pageDeliverable').checked, false);
  await client.MNEditor.flush(); assert.equal(page.deliverable, false); assert.equal(page.pinned, true);
  client.MNEditor.detach();
  client.localStorage.setItem('rich-draft:page:page-one', JSON.stringify({ baseRevision: page.revision - 1,
    document: { ...page, deliverable: true } }));
  await client.notePage('page-one');
  assert.equal(client.document.querySelector('#pageDeliverable').checked, true);
  assert.match(client.document.querySelector('#pageEditor .editor-status').textContent, /Conflict/);
  [...client.document.querySelectorAll('#pageEditor button')].find(button => button.textContent === 'Reload server (discard draft)').click();
  assert.equal(client.document.querySelector('#pageDeliverable').checked, false);
  client.close(); window.close();
  console.log('PASS real local editor, safe paste/render, undo, autosave/draft/conflict/recovery, workspace routing and full TODO saves');
})().catch(error => { console.error(error); window.close(); process.exitCode = 1; });
