// Actual DOM + bundled Tiptap; all API responses are synthetic and offline.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { JSDOM } = require('jsdom');
const root = path.join(__dirname, '..');
const html = fs.readFileSync(path.join(root, 'mn/static/index.html'), 'utf8').replace(/<script[^>]*><\/script>/g, '');
const dom = new JSDOM(html, { url: 'http://127.0.0.1:8787/#/w/atlas', runScripts: 'outside-only', pretendToBeVisual: true });
const win = dom.window, doc = win.document;
const RealDate = win.Date;
const fixedNow = new RealDate(2026, 10, 1, 12).getTime();
win.Date = class FixedDate extends RealDate {
  constructor(...args) { super(...(args.length ? args : [fixedNow])); }
  static now() { return fixedNow; }
};
win.structuredClone = structuredClone; win.CSS = { escape: value => value }; win.confirm = () => true;
const errors = []; win.alert = message => errors.push(message); win.prompt = () => 'Meeting title';
const body = text => ({ type: 'doc', content: [{ type: 'paragraph', content: [{ type: 'text', text }] }] });
const streams = [{ id: 'atlas', name: 'Atlas', parent_id: null, archived: false, status: 'Blocked', explanation: 'Legacy explanation', summary: 'Existing summary', revision: 0 },
  { id: 'child', name: 'Child', parent_id: 'atlas', archived: false, status: 'Not started', explanation: '', summary: '', revision: 0 },
  { id: 'other', name: 'Other', parent_id: null, archived: false, status: 'Not started', explanation: '', summary: '', revision: 0 }];
let items = [{ id: 'open-task', title: 'Open', body: 'Detail', workstream_id: 'child', due_date: '2026-11-01', done: false, source: 'slack', source_requester: 'Requester', source_url: 'https://team.slack.com/archives/C1/p1', source_message_key: 'key', source_task_index: 2 },
  { id: 'done-old', title: 'Old done', body: '', workstream_id: 'atlas', done: true, done_at: 100 },
  { id: 'done-new', title: 'New done', body: '', workstream_id: 'child', done: true, done_at: 200 },
  { id: 'outside-task', title: 'Outside', body: '', workstream_id: 'other', done: true, done_at: 300 }];
let overviewRequests = [];
let version = 0, writes = [], meetingCreates = [], authPosts = 0, authState = 'signing_in';
const pages = [{ id: 'pinned', title: '<img onerror=bad> Pinned', workstream_id: 'atlas', workstream_name: 'Atlas', body: body('Pinned text'), pinned: true, revision: 0, pin_order: 0 }];
const note = { id: 1, meeting_id: 'meeting-one', offset_s: 12, body: body('Timestamp original'), workstream_id: 'other', effective_workstream_id: 'other', revision: 0 };
const meeting = { id: 'meeting-one', title: 'Meeting', workstream_id: 'atlas', revision: 0, status: 'done', start_ts: 1000, workstream_name: 'Atlas' };
const documentNote = { meeting_id: 'meeting-one', body: body('Timestamp original'), revision: 0 };
let failNoteSave = false, todoConflict = false;
win.fetch = async (url, options = {}) => {
  const sent = options.body ? JSON.parse(options.body) : null;
  let value;
  if (url.endsWith('/finish')) value = { queued: true };
  else if (url.endsWith('/overview')) { overviewRequests.push(sent); value = { queued: true }; }
  else if (url === '/api/workstreams') value = streams;
  else if (url.startsWith('/api/workstreams/')) {
    const stream = streams.find(stream => stream.id === url.split('/').pop());
    if (options.method === 'PUT') {
      assert.equal(sent.base_revision, stream.revision); writes.push(sent.fields); Object.assign(stream, sent.fields, { revision: stream.revision + 1 }); value = stream;
    } else value = { workstream: stream, descendant_ids: stream.id === 'atlas' ? ['atlas', 'child'] : [stream.id], pages, meetings: [meeting], notes: [note] };
  } else if (url === '/api/todos') {
    if (options.method === 'PUT') {
      if (todoConflict) {
        todoConflict = false; version++;
        items[0].body = 'Remote body'; items[0].source_requester = 'Remote requester';
        return { ok: false, status: 409, statusText: 'Conflict', json: async () => ({ conflict: true, items: structuredClone(items), version }) };
      }
      assert.equal(sent.base_version, version); items = sent.items; value = { version: ++version };
    }
    else value = { items, version, suggested: [], slack_poll: { status: 'needs_signin', error: 'Long private diagnostics should not show' } };
  } else if (url === '/api/meetings') { meetingCreates.push(sent); value = { id: 'meeting-one' }; }
  else if (url === '/api/meetings/meeting-one') value = { meeting, notes: [note], segments: [], summaries: {}, recording: false, recorder: {}, folder: 'offline', my_names: [] };
  else if (url === '/api/meetings/meeting-one/document') {
    if (options.method === 'PUT') {
      if (failNoteSave) return { ok: false, status: 503, statusText: 'offline', json: async () => ({ detail: 'offline' }) };
      assert.equal(sent.base_revision, documentNote.revision);
      Object.assign(documentNote, { body: sent.body, revision: documentNote.revision + 1 });
    }
    value = documentNote;
  }
  else if (url === '/api/meetings/meeting-one/notes/1') {
    if (options.method === 'PUT') {
      if (failNoteSave) return { ok: false, status: 503, statusText: 'offline', json: async () => ({ detail: 'offline' }) };
      assert.equal(sent.base_revision, note.revision); assert.equal(sent.workstream_id, 'other');
      Object.assign(note, sent, { revision: note.revision + 1 });
    }
    value = note;
  } else if (url === '/api/snowflake/signin') { assert.equal(options.method, 'POST'); authPosts++; value = { status: authState }; }
  else if (url === '/api/signin/status') value = { snowflake: { status: authState }, calendar: { status: 'signed_in' }, slack: { status: 'signed_in' }, drive: { status: 'signed_in' } };
  else if (url === '/api/snowflake/session') value = { status: authState };
  else if (url === '/api/state') value = { upcoming: [], meetings: [], recording: false };
  else if (url === '/api/calendar/insights') value = { status: 'ready', conflicts: [], notices: [] };
  else throw new Error('Unexpected endpoint ' + url);
  return { ok: true, json: async () => structuredClone(value) };
};
win.eval(['editor.js', 'workspace.js', 'app.js'].map(file => fs.readFileSync(path.join(root, 'mn/static', file), 'utf8')).join('\n'));
const flush = async () => { for (let count = 0; count < 50; count++) await Promise.resolve(); };
const navigate = async hash => { win.location.hash = hash; await new Promise(resolve => win.setTimeout(resolve, 15)); await flush(); };
const input = (element, value, type = 'input') => { element.value = value; element.dispatchEvent(new win.Event(type, { bubbles: true })); };
(async () => {
  await flush();
  assert.equal(doc.querySelector('#tabs a[data-tab="todos"]').textContent, 'Notes');
  assert.deepEqual([...doc.querySelectorAll('#notesParents a')].map(link => link.textContent), ['Atlas', 'Other']);
  assert.match(doc.querySelector('.workstream-tree').textContent, /Child/);
  const toggle = doc.querySelector('#notesToggle'), parents = doc.querySelector('#notesParents');
  toggle.click(); assert.equal(parents.hidden, false); assert.equal(toggle.getAttribute('aria-expanded'), 'true');
  toggle.dispatchEvent(new win.KeyboardEvent('keydown', { key: 'ArrowDown', bubbles: true }));
  assert.equal(doc.activeElement, parents.querySelector('a'));
  doc.activeElement.dispatchEvent(new win.KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
  assert.equal(parents.hidden, true); assert.equal(doc.activeElement, toggle);
  const navigation = doc.querySelector('#notesNavigation');
  navigation.dispatchEvent(new win.Event('mouseenter')); assert.equal(parents.hidden, false);
  doc.querySelector('#q').focus(); navigation.dispatchEvent(new win.Event('mouseleave')); assert.equal(parents.hidden, true);
  navigation.dispatchEvent(new win.Event('touchstart')); navigation.dispatchEvent(new win.Event('mouseenter'));
  assert.equal(parents.hidden, true, 'touch-generated mouse enter must not toggle twice');
  toggle.click(); assert.equal(parents.hidden, false); toggle.click(); assert.equal(parents.hidden, true);
  assert.equal(doc.querySelector('#updateOverview').textContent, 'Refresh summary');
  assert.equal(doc.querySelector('#updateStatus').textContent, 'Refresh status');
  assert.match(doc.querySelector('#statusHint').textContent, /6 p.m. local/);
  assert.equal(doc.querySelector('#overviewSummary').value, 'Legacy explanation\n\nExisting summary');
  assert.equal(doc.querySelector('#overviewStatus').tagName, 'TEXTAREA');
  assert.equal(doc.querySelector('#overviewStatus').maxLength, 400);
  assert.equal(doc.querySelector('#overviewExplanation'), null);
  assert.equal(doc.querySelector('.overview .rt-bar'), null);
  assert.equal(writes.length, 0, 'read must not migrate or mark metadata dirty');
  assert.equal(doc.querySelector('#overviewSave button').disabled, false, 'explicit save can consolidate legacy text');
  const menu = doc.querySelector('.overview .overflow-menu');
  assert.equal(menu.open, false); assert.ok(menu.querySelector('#childStream')); assert.ok(menu.querySelector('#renameStream')); assert.ok(menu.querySelector('#archiveStream')); assert.ok(menu.querySelector('#streamParent'));
  doc.querySelector('#updateStatus').click(); await flush();
  assert.equal(overviewRequests.at(-1).refresh_summary, false);
  doc.querySelector('#updateOverview').click(); await flush();
  assert.equal(overviewRequests.at(-1).refresh_summary, true);
  assert.equal(streams[0].summary, 'Existing summary');
  input(doc.querySelector('#overviewStatus'), 'In progress'); await win.MNEditor.flush();
  assert.equal(streams[0].explanation, 'Legacy explanation'); assert.equal(streams[0].summary, 'Existing summary');
  doc.querySelector('#overviewSave button').click(); await flush();
  assert.equal(streams[0].summary, 'Legacy explanation\n\nExisting summary'); assert.equal(streams[0].explanation, '');
  assert.equal(doc.querySelector('#overviewSave button').disabled, true);
  input(doc.querySelector('#overviewSummary'), 'Edited combined'); await win.MNEditor.flush();
  assert.equal(streams[0].summary, 'Edited combined');
  assert.equal(doc.querySelectorAll('#workspaceNotes a[href="#/p/pinned"]').length, 1);
  assert.match(doc.querySelector('#workspaceNotes').textContent, /Note/); assert.match(doc.querySelector('#workspaceNotes').textContent, /Meeting/);
  assert.equal(doc.querySelector('#timestampPages'), null); assert.equal(doc.querySelector('#workspaceNotes img'), null);
  assert.equal(doc.querySelectorAll('a[href^="#/n/"]').length, 0);
  assert.equal(doc.querySelectorAll('.todo-item').length, 1);
  assert.equal(doc.querySelectorAll('.todo-item .due-label').length, 1);
  assert.match(doc.querySelector('.due-label').textContent, /Child.*Due/);
  assert.equal(doc.querySelector('details.completed'), null);
  assert.equal(doc.querySelector('.todo-archive').getAttribute('href'), '#/w/atlas/archive');
  assert.equal(authPosts, 0); assert.doesNotMatch(doc.querySelector('.slack-status').textContent, /diagnostics/);
  doc.querySelector('.snow-signin').click(); await flush(); assert.equal(authPosts, 1);
  assert.match(doc.querySelector('.slack-status').textContent, /in progress/);
  assert.equal(doc.querySelector('.snow-signin').disabled, true);
  authState = 'signed_in'; await new Promise(resolve => win.setTimeout(resolve, 1550)); await flush();
  assert.match(doc.querySelector('.slack-status').textContent, /Signed in/);
  todoConflict = true;
  input(doc.querySelector('.todo-item .tt'), 'Changed open'); doc.querySelector('.todo-save').click(); await flush();
  await new Promise(resolve => win.setTimeout(resolve, 15)); await flush();
  assert.equal(items[0].title, 'Changed open'); assert.equal(items[0].body, 'Remote body'); assert.equal(items[0].source_requester, 'Remote requester');
  assert.equal(items.length, 4); assert.equal(items[3].id, 'outside-task'); assert.equal(items[0].source_message_key, 'key'); assert.equal(items[0].source_task_index, 2); assert.equal(items[0].due_date, '2026-11-01');
  await navigate('#/w/atlas/archive');
  assert.deepEqual([...doc.querySelectorAll('.todo-item')].map(row => row.dataset.id), ['done-new', 'done-old']);
  assert.equal(doc.querySelector('.todo-add').hidden, true);
  assert.equal(doc.querySelector('#view a[href="#/w/atlas"]').textContent, 'Back to Atlas');
  const check = doc.querySelector('.todo-item .chk'); check.checked = false; check.dispatchEvent(new win.Event('change', { bubbles: true }));
  doc.querySelector('.todo-save').click(); await flush(); assert.equal(items[2].done, false); assert.equal(items[2].done_at, null); assert.equal(items.length, 4);
  await navigate('#/w/atlas'); assert.equal(doc.querySelectorAll('.todo-item').length, 2);
  assert.equal(doc.querySelectorAll('.todo-item.done').length, 0);
  await navigate('#/'); assert.equal(doc.querySelectorAll('.todo-item.done').length, 0);
  await navigate('#/w/atlas');
  // Menu actions use revisioned writes and recover legacy drafts without phantom migration.
  win.prompt = () => 'Renamed'; doc.querySelector('#renameStream').click(); await flush();
  assert.equal(streams[0].name, 'Renamed');
  assert.match(doc.querySelector('#notesParents').textContent, /Renamed/);
  doc.querySelector('#archiveStream').click(); await flush(); assert.equal(streams[0].archived, true);
  assert.doesNotMatch(doc.querySelector('#notesParents').textContent, /Renamed/);
  doc.querySelector('#archiveStream').click(); await flush(); assert.equal(streams[0].archived, false);
  input(doc.querySelector('#streamParent'), 'other', 'change'); await flush(); assert.equal(streams[0].parent_id, 'other');
  assert.doesNotMatch(doc.querySelector('#notesParents').textContent, /Renamed/);
  input(doc.querySelector('#streamParent'), '', 'change'); await flush(); assert.equal(streams[0].parent_id, null);
  Object.assign(streams[0], { explanation: 'Legacy again', summary: 'Saved again' });
  win.localStorage.setItem('rich-draft:workstream:atlas', JSON.stringify({ baseRevision: streams[0].revision, document: { ...streams[0], status: 'Done' } }));
  await navigate('#/w/child'); await navigate('#/w/atlas');
  assert.equal(doc.querySelector('#overviewSummary').value, 'Legacy again\n\nSaved again');
  await win.MNEditor.flush(); assert.equal(streams[0].status, 'Done'); assert.equal(streams[0].explanation, 'Legacy again');
  win.localStorage.setItem('rich-draft:workstream:atlas', JSON.stringify({ baseRevision: streams[0].revision, document: { ...streams[0], explanation: 'Draft explanation', summary: 'Draft summary' } }));
  await navigate('#/w/child'); await navigate('#/w/atlas');
  assert.equal(doc.querySelector('#overviewSummary').value, 'Draft explanation\n\nDraft summary');
  await win.MNEditor.flush(); assert.equal(streams[0].summary, 'Draft explanation\n\nDraft summary'); assert.equal(streams[0].explanation, '');
  win.prompt = () => 'Meeting title';
  // The composer owns its pending record; the read list never duplicates that record.
  win.localStorage.setItem('composer-target:meeting-one', '1');
  await navigate('#/m/meeting-one'); assert.equal(doc.querySelectorAll('ul.notes > li').length, 0);
  win.localStorage.removeItem('composer-target:meeting-one');
  await navigate('#/w/atlas');
  doc.querySelector('#newMeeting').click(); await flush();
  assert.deepEqual(meetingCreates, [{ title: 'Meeting title', workstream_id: 'atlas', start_recording: true, join: false }]);
  assert.equal(win.location.hash, '#/m/meeting-one');
  assert.equal(doc.querySelector('ul.notes a[href^="#/n/"]'), null);
  const editor = doc.querySelector('#note .ProseMirror'); assert.ok(editor); assert.equal(win.location.hash, '#/m/meeting-one');
  assert.equal(doc.querySelector('ul.notes'), null, 'one document replaces saved entry list');
  editor.textContent = 'Inline changed'; editor.dispatchEvent(new win.Event('input', { bubbles: true })); await new Promise(resolve => win.setTimeout(resolve, 20));
  await win.MNEditor.flush(); assert.match(JSON.stringify(documentNote.body), /Inline changed/); assert.equal(note.workstream_id, 'other');
  await navigate('#/n/meeting-one/1'); assert.equal(win.location.hash, '#/m/meeting-one'); assert.ok(doc.querySelector('#note .ProseMirror'));
  failNoteSave = true;
  const draftEditor = doc.querySelector('#note .ProseMirror'); draftEditor.textContent = 'Retained draft'; draftEditor.dispatchEvent(new win.Event('input', { bubbles: true }));
  await new Promise(resolve => win.setTimeout(resolve, 20)); await win.MNEditor.flush();
  await navigate('#/w/atlas');
  assert.equal(win.location.hash, '#/m/meeting-one', 'failed navigation flush keeps editor alive');
  assert.match(doc.querySelector('#note .ProseMirror').textContent, /Retained draft/);
  failNoteSave = false;
  await navigate('#/w/atlas'); await navigate('#/m/meeting-one');
  assert.match(doc.querySelector('#note .ProseMirror').textContent, /Retained draft/);
  await navigate('#/');
  items.push(...Array.from({ length: 5 }, (_, index) => ({ id: `preview-${index}`, title: `Preview ${index}`, body: '', done: false, due_date: `2026-10-${20 + index}`, workstream_id: 'other' })));
  items.push({ id: 'snoozed-preview', title: 'Hidden snoozed', body: '', done: false, snoozed_until: Date.now() / 1000 + 86400 });
  version++; await win.eval('todoRefresh()'); await flush();
  assert.equal(doc.querySelectorAll('.todo-item').length, 3);
  assert.equal(doc.querySelector('.snz'), null);
  assert.deepEqual([...doc.querySelectorAll('.todo-item')].map(row => row.dataset.id), ['preview-0', 'preview-1', 'preview-2']);
  assert.equal(doc.querySelector('.todo-see-more').getAttribute('href'), '#/tasks');
  assert.ok(doc.querySelector('.home-grid > aside'));
  input(doc.querySelector('.todo-item .tt'), 'Preview edited'); await win.eval('todoSave()'); await flush();
  assert.equal(items.length, 10, 'Home saves all tasks, not three preview rows');
  await navigate('#/tasks'); assert.equal(doc.querySelectorAll('.items > .todo-item').length, 7);
  assert.ok(doc.querySelector('.snz')); assert.ok(doc.querySelector('details.snoozed'));
  assert.equal(meetingCreates.length, 1); assert.equal(errors.length, 0);
  dom.window.close(); console.log('PASS compact overview/menu, safe combined fields, scoped archive/restore/full TODO saves, explicit sign-in, scoped meeting creation, unified pinned Notes, inline timestamp editing/draft recovery');
})().catch(error => { console.error(error); dom.window.close(); process.exitCode = 1; });
