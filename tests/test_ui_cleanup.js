// Actual DOM + bundled Tiptap; all API responses are synthetic and offline.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { JSDOM } = require('jsdom');
const root = path.join(__dirname, '..');
// CSSOM and synthetic controls keep theme checks offline, without touching a live app.
const css = fs.readFileSync(path.join(root, 'mn/static/style.css'), 'utf8');
const tokens = Object.fromEntries([...css.matchAll(/--([\w-]+):([^;]+);/g)].map(match => [match[1], match[2].trim()]));
const resolveToken = value => value.replace(/var\(--([\w-]+)\)/g, (_match, name) => {
  assert.ok(tokens[name], `Undefined theme token ${name}`); return resolveToken(tokens[name]);
});
for (const [name, value] of Object.entries({ bg: '#f3f6fa', surface: '#ffffff', fg: '#18283d', muted: '#58677a', accent: '#2357b8', line: '#dbe3ee' })) {
  assert.equal(tokens[name], value);
}
assert.equal((css.match(/:root\s*\{/g) || []).length, 1, 'one authoritative theme');
assert.match(tokens['font-display'], /"Avenir Next"/);
assert.match(tokens['font-body'], /-apple-system/);
assert.match(tokens['font-utility'], /ui-monospace/);
assert.doesNotMatch(css, /@import|url\(|outline\s*:\s*(?:none|0)/i);
const luminance = color => {
  const channels = resolveToken(color).slice(1).match(/../g).map(hex => parseInt(hex, 16) / 255)
    .map(value => value <= .04045 ? value / 12.92 : ((value + .055) / 1.055) ** 2.4);
  return channels.reduce((sum, value, index) => sum + value * [.2126, .7152, .0722][index], 0);
};
const contrast = (foreground, background, minimum = 4.5) => {
  const values = [luminance(tokens[foreground]), luminance(tokens[background])].sort((left, right) => right - left);
  const ratio = (values[0] + .05) / (values[1] + .05);
  assert.ok(ratio >= minimum, `${foreground}/${background}: ${ratio.toFixed(2)} < ${minimum}`);
  return ratio;
};
const textRatios = [];
for (const foreground of ['fg', 'muted', 'accent', 'accent-hover', 'accent-pressed', 'red']) {
  for (const background of ['bg', 'surface', 'surface-muted', 'accent-soft']) textRatios.push(contrast(foreground, background));
}
for (const background of ['accent', 'accent-hover', 'accent-pressed', 'red', 'error-hover', 'error-pressed']) textRatios.push(contrast('on-accent', background));
for (const [foreground, background] of [['disabled-fg', 'disabled-bg'], ['success', 'success-bg'], ['warning', 'warning-bg'], ['red', 'error-bg'], ['muted', 'hl']]) textRatios.push(contrast(foreground, background));
contrast('focus-color', 'surface', 3); contrast('focus-color', 'bg', 3); contrast('control-line', 'surface', 3);
const theme = new JSDOM('<style></style><button disabled class="primary">Save</button><button disabled class="danger">Delete</button><button disabled class="linkish">More</button><input disabled><textarea disabled></textarea><select disabled><option>Normal</option></select><section id="deliverablesCard" hidden>Deliverables</section><div class="rt-bar"><button class="rt-icon">B</button><button class="rt-text">Internal link</button></div>');
theme.window.document.querySelector('style').textContent = resolveToken(css);
const rules = [...theme.window.document.styleSheets[0].cssRules];
const focus = rules.find(rule => rule.selectorText === ':focus-visible');
assert.equal(focus.style.outline, '2px solid #2357b8'); assert.equal(focus.style['outline-offset'], '2px');
assert.ok(rules.some(rule => rule.conditionText === '(prefers-reduced-motion:reduce)' && [...rule.cssRules].some(child => child.style.animation === 'none' && child.style.transition === 'none')));
for (const control of theme.window.document.querySelectorAll(':disabled')) {
  const style = theme.window.getComputedStyle(control);
  assert.equal(style.color, 'rgb(88, 103, 122)'); assert.equal(style.backgroundColor, 'rgb(237, 241, 246)');
  assert.equal(style.opacity, '1'); assert.equal(style.cursor, 'not-allowed');
  assert.notEqual(style.display, 'none'); assert.notEqual(style.visibility, 'hidden');
}
const folio = theme.window.document.querySelector('#deliverablesCard');
assert.equal(theme.window.getComputedStyle(folio).display, 'none', 'signature never overrides hidden');
folio.hidden = false; assert.notEqual(theme.window.getComputedStyle(folio).display, 'none');
assert.equal(theme.window.getComputedStyle(folio).borderLeftWidth, '3px');
assert.equal(theme.window.getComputedStyle(theme.window.document.querySelector('.rt-icon')).width, '32px');
assert.equal(theme.window.getComputedStyle(theme.window.document.querySelector('.rt-text')).width, 'auto');
theme.window.close();
console.log(`PASS theme tokens, CSS controls/hidden/focus/reduced motion; minimum normal-text contrast ${Math.min(...textRatios).toFixed(2)}:1`);
const html = fs.readFileSync(path.join(root, 'mn/static/index.html'), 'utf8').replace(/<script[^>]*><\/script>/g, '');
const dom = new JSDOM(html, { url: 'http://127.0.0.1:8787/#/w/atlas', runScripts: 'outside-only', pretendToBeVisual: true });
const win = dom.window, doc = win.document;
// JSDOM has CSSOM but no layout engine. Apply matching media rules to the real
// rendered DOM to check the cascade and explicit grid placement at each width.
const styleSheet = doc.createElement('style'); doc.head.append(styleSheet);
function atViewport(width, coarse = false) {
  const selected = rules.flatMap(rule => {
    if (!rule.conditionText) return rule.cssText;
    const maximum = rule.conditionText.match(/max-width:\s*(\d+)px/);
    return maximum ? (width <= Number(maximum[1]) ? [...rule.cssRules].map(child => child.cssText) : [])
      : rule.conditionText === '(pointer:coarse)' && coarse ? [...rule.cssRules].map(child => child.cssText) : [];
  });
  styleSheet.textContent = selected.join('\n');
}
const computed = selector => win.getComputedStyle(typeof selector === 'string' ? doc.querySelector(selector) : selector);
function taskGrid(width, preview, coarse = false) {
  atViewport(width, coarse);
  const row = doc.querySelector('.todo-item');
  assert.ok(row);
  const style = computed(row), areas = style.gridTemplateAreas.replace(/"/g, '').split(/\s+/);
  assert.equal(style.display, 'grid');
  assert.equal(style.gridTemplateColumns.includes('minmax(0,1fr)'), true);
  for (const selector of ['.tgl', '.chk', '.tt', '.prog', '.task-actions', '.due-label', '.tb']) {
    const element = row.querySelector(selector);
    assert.equal(element.parentElement, row, `${selector} remains a direct grid child`);
    assert.ok(areas.includes(computed(element).gridArea), `${selector} has a named slot at ${width}px`);
  }
  assert.equal(areas.includes('snooze'), !preview);
  assert.equal(areas.includes('drag'), !preview);
  assert.equal(computed(row.querySelector('.tt')).minWidth, '0');
  assert.equal(computed(row.querySelector('.tt')).borderTopWidth, '0px', 'task title stays borderless after the shared input rule');
  assert.equal(computed(row.querySelector('.tt')).paddingLeft, '2px');
  assert.equal(computed(row.querySelector('.tgl')).minHeight, coarse ? '40px' : '32px');
  if (width <= 750 || coarse) assert.equal(computed(row.querySelector('.del')).visibility, 'visible');
}
const RealDate = win.Date;
const fixedNow = new RealDate(2026, 10, 1, 12).getTime();
win.Date = class FixedDate extends RealDate {
  constructor(...args) { super(...(args.length ? args : [fixedNow])); }
  static now() { return fixedNow; }
};
win.structuredClone = structuredClone; win.CSS = { escape: value => value }; win.confirm = () => true;
const errors = []; win.alert = message => errors.push(message); win.prompt = () => 'Meeting title';
const body = text => ({ type: 'doc', content: [{ type: 'paragraph', content: [{ type: 'text', text }] }] });
const streams = [{ id: 'atlas', name: 'Atlas', parent_id: null, archived: false, status: 'Blocked', explanation: 'Legacy explanation', summary: 'Existing summary ' + 'manual prose '.repeat(2000), revision: 0 },
  { id: 'child', name: 'Child', parent_id: 'atlas', archived: false, status: 'Not started', explanation: '', summary: '', revision: 0 },
  { id: 'other', name: 'Other', parent_id: null, archived: false, status: 'Not started', explanation: '', summary: '', revision: 0 }];
const originalSummary = streams[0].summary;
let items = [{ id: 'open-task', title: 'Open', body: 'Detail', workstream_id: 'child', due_date: '2026-11-01', done: false, source: 'slack', source_requester: 'Requester', source_url: 'https://team.slack.com/archives/C1/p1', source_message_key: 'key', source_task_index: 2 },
  { id: 'done-old', title: 'Old done', body: '', workstream_id: 'atlas', done: true, done_at: 100 },
  { id: 'done-new', title: 'New done', body: '', workstream_id: 'child', done: true, done_at: 200 },
  { id: 'outside-task', title: 'Outside', body: '', workstream_id: 'other', done: true, done_at: 300 }];
let overviewRequests = [];
let version = 0, writes = [], meetingCreates = [], pageCreates = [], authoringStarts = [], authPosts = 0, authState = 'idle';
const pages = [{ id: 'deliverable', title: 'Child deliverable', workstream_id: 'child', workstream_name: 'Child', body: body('Output'), pinned: true, deliverable: true, revision: 0, pin_order: 0, updated_at: 1700000000 },
  { id: 'pinned', title: '<img onerror=bad> Pinned', workstream_id: 'atlas', workstream_name: 'Atlas', body: body('Pinned text'), pinned: true, revision: 0, pin_order: 0 }];
const note = { id: 1, meeting_id: 'meeting-one', offset_s: 12, body: body('Timestamp original'), workstream_id: 'other', effective_workstream_id: 'other', revision: 0 };
const meeting = { id: 'meeting-one', title: 'Meeting', workstream_id: 'atlas', revision: 0, status: 'done', notes_updated_at: 1700000100, start_ts: 1000, workstream_name: 'Atlas' };
const documentNote = { meeting_id: 'meeting-one', body: body('Timestamp original'), revision: 0 };
let failNoteSave = false, todoConflict = false, pendingApply = null, deferApply = false;
win.fetch = async (url, options = {}) => {
  const sent = options.body ? JSON.parse(options.body) : null;
  let value;
  if (url.endsWith('/finish')) value = { queued: true };
  else if (url.endsWith('/overview')) { overviewRequests.push(sent); value = { queued: true }; }
  else if (url === '/api/knowledge') value = { nodes: [], edges: [], workstreams: streams };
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
  else if (url === '/api/note-pages' && options.method === 'POST') { pageCreates.push(sent); value = { id: 'new-document', ...sent, revision: 0 }; }
  else if (url === '/api/chat/authoring/start') { authoringStarts.push(sent); value = { ref: sent.ref, state: { state: 'scoping_questions' }, version: 1 }; }
  else if (url === '/api/meetings/meeting-one') value = { meeting, notes: [note], segments: [], summaries: {}, recording: false, recorder: {}, folder: 'offline', my_names: [] };
  else if (url === '/api/meetings/meeting-one/document/activity') value = { ...documentNote, editor_epoch: 1 };
  else if (url === '/api/meetings/meeting-one/document/history') value = { revisions: [{ revision: 0, kind: 'original' }], next_before: null };
  else if (url === '/api/meetings/meeting-one/document/history/0') value = { revision: 0, body: body('Original fixture restored') };
  else if (url === '/api/meetings/meeting-one/document/restore') {
    assert.equal(sent.base_revision, documentNote.revision);
    Object.assign(documentNote, { body: body('Original fixture restored'), revision: documentNote.revision + 1, editor_epoch: 2 }); value = documentNote;
  }
  else if (url === '/api/meetings/meeting-one/document/candidates') value = [{ id: 'fixture', generation: 1, coverage: { authored_total: 1 }, body: body('Generated fixture review') }];
  else if (url === '/api/meetings/meeting-one/document/candidates/fixture/apply') {
    Object.assign(documentNote, { body: body('Generated fixture review'), revision: documentNote.revision + 1, editor_epoch: 3 }); value = documentNote;
    if (deferApply) await new Promise(resolve => { pendingApply = resolve; });
  }
  else if (url === '/api/meetings/meeting-one/document/originals?after=') value = { sources: [], next_after: null };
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
  } else if (url === '/api/snowflake/signin') { assert.equal(options.method, 'POST'); authPosts++; authState = 'signing_in'; value = { status: authState }; }
  else if (url === '/api/signin/status') value = { snowflake: { status: authState }, calendar: { status: 'signed_in' }, slack: { status: 'signed_in' }, drive: { status: 'signed_in' } };
  else if (url === '/api/snowflake/session') value = { status: authState };
  else if (url === '/api/state') value = { upcoming: [{ uid: 'offline-calendar', title: 'Customer meeting '.repeat(60), location: 'Office_location_'.repeat(50), start_ts: fixedNow / 1000 + 3600, end_ts: fixedNow / 1000 + 7200, join_url: 'https://example.invalid/meeting' }], meetings: [], recording: false };
  else if (url === '/api/calendar/insights') value = { status: 'ready', conflicts: [], notices: [] };
  else throw new Error('Unexpected endpoint ' + url);
  return { ok: true, json: async () => structuredClone(value) };
};
win.eval(['editor.js', 'workspace.js', 'knowledge.js', 'app.js'].map(file => fs.readFileSync(path.join(root, 'mn/static', file), 'utf8')).join('\n') + '\nwindow.fixtureWorkspace = workspaceUI;');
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
  assert.equal(doc.querySelector('#statusHint'), null);
  assert.equal(doc.querySelector('#overviewStatus').hasAttribute('aria-describedby'), false);
  assert.equal(doc.querySelector('#overviewSummary').value, 'Legacy explanation\n\n' + originalSummary);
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
  assert.equal(streams[0].summary, originalSummary);
  input(doc.querySelector('#overviewStatus'), 'In progress'); await win.MNEditor.flush();
  assert.equal(streams[0].explanation, 'Legacy explanation'); assert.equal(streams[0].summary, originalSummary);
  doc.querySelector('#overviewSave button').click(); await flush();
  assert.equal(streams[0].summary, 'Legacy explanation\n\n' + originalSummary); assert.equal(streams[0].explanation, '');
  assert.equal(doc.querySelector('#overviewSave button').disabled, true);
  input(doc.querySelector('#overviewSummary'), 'Edited combined'); await win.MNEditor.flush();
  assert.equal(streams[0].summary, 'Edited combined');
  assert.equal(doc.querySelector('#workspaceNotes a[href="#/p/deliverable"]'), null);
  assert.equal(doc.querySelectorAll('#workspaceDeliverables a[href="#/p/deliverable"]').length, 1);
  assert.match(doc.querySelector('#workspaceDeliverables').textContent, /Child.*Last updated/);
  assert.match(doc.querySelector('#workspaceNotes').textContent, /Last updated/);
  assert.ok(doc.querySelector('#deliverablesCard').compareDocumentPosition(doc.querySelector('#workspaceTodos')) & win.Node.DOCUMENT_POSITION_FOLLOWING);
  assert.equal(doc.querySelectorAll('#workspaceNotes a[href="#/p/pinned"]').length, 1);
  assert.match(doc.querySelector('#workspaceNotes').textContent, /Note/); assert.match(doc.querySelector('#workspaceNotes').textContent, /Meeting/);
  assert.equal(doc.querySelector('#timestampPages'), null); assert.equal(doc.querySelector('#workspaceNotes img'), null);
  assert.equal(doc.querySelectorAll('a[href^="#/n/"]').length, 0);
  assert.equal(doc.querySelectorAll('.todo-item').length, 1);
  assert.equal(doc.querySelectorAll('.todo-item .due-label').length, 1);
  assert.match(doc.querySelector('.due-label').textContent, /Child.*Due/);
  for (const width of [1100, 750, 375, 320]) taskGrid(width, false);
  taskGrid(375, false, true);
  for (const selector of ['.workspace-content', '.overview-fields label', '.workspace-entry a']) assert.equal(computed(selector).minWidth, '0');
  assert.equal(computed('.menu-panel').overflow, 'auto');
  assert.equal(computed('.menu-panel').position, 'fixed');
  assert.equal(computed('.menu-panel').left, '12px');
  assert.equal(computed('.menu-panel').right, '12px');
  assert.equal(computed('.menu-panel').bottom, '12px');
  assert.ok(computed('.menu-panel').maxHeight.includes('vh'));
  assert.equal(doc.querySelector('.tgl').getAttribute('aria-expanded'), 'false');
  doc.querySelector('.tgl').click();
  assert.equal(doc.querySelector('.tgl').getAttribute('aria-expanded'), 'true');
  assert.equal(doc.querySelector('.tb').classList.contains('hidden'), false);
  doc.querySelector('.tgl').click();
  assert.equal(doc.querySelector('details.completed'), null);
  assert.equal(doc.querySelector('.todo-archive').getAttribute('href'), '#/w/atlas/archive');
  assert.equal(authPosts, 0); assert.doesNotMatch(doc.querySelector('.slack-status').textContent, /diagnostics/);
  doc.querySelector('.snow-signin').click(); await flush(); assert.equal(authPosts, 1);
  assert.match(doc.querySelector('.slack-status').textContent, /in progress/);
  assert.equal(doc.querySelector('.snow-signin').disabled, true);
  authState = 'signed_in'; await new Promise(resolve => win.setTimeout(resolve, 1550)); await flush();
  assert.match(doc.querySelector('.slack-status').textContent, /signed in/i);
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
  win.confirm = () => false; doc.querySelector('#archiveStream').click(); await flush(); assert.equal(streams[0].archived, false);
  win.confirm = () => true;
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
  // + Document: a cancelled goal prompt creates nothing; a goal creates a deliverable page and starts authoring.
  await navigate('#/w/atlas');
  win.prompt = () => null; doc.querySelector('#newDocument').click(); await flush();
  assert.equal(pageCreates.length, 0); assert.equal(authoringStarts.length, 0);
  win.crypto = win.crypto || {}; if (!win.crypto.randomUUID) win.crypto.randomUUID = () => 'request-1';
  win.prompt = () => '  Explain the Q3 pricing decision to finance  ';
  doc.querySelector('#newDocument').click(); await flush();
  assert.deepEqual(pageCreates.map(({ workstream_id, title, deliverable }) => ({ workstream_id, title, deliverable })),
    [{ workstream_id: 'atlas', title: 'Explain the Q3 pricing decision to finance', deliverable: true }]);
  assert.equal(authoringStarts.length, 1); assert.equal(authoringStarts[0].ref, 'page:new-document');
  assert.equal(authoringStarts[0].goal, 'Explain the Q3 pricing decision to finance');
  assert.equal(win.location.hash, '#/p/new-document');
  await navigate('#/m/meeting-one');
  assert.equal(doc.querySelector('ul.notes a[href^="#/n/"]'), null);
  const meetingHeading = doc.querySelector('.meeting-heading');
  assert.ok(meetingHeading.querySelector('.meeting-copy'));
  atViewport(320);
  assert.equal(computed(meetingHeading).flexWrap, 'wrap');
  assert.equal(computed('.meeting-controls').flexWrap, 'wrap');
  assert.equal(computed('.meeting-metadata').maxWidth, '100%');
  assert.equal(doc.querySelector('#summary'), null, 'no separate summary panel');
  assert.equal(doc.querySelectorAll('#note .ProseMirror').length, 1, 'one canonical editable document');
  doc.querySelector('#documentHistory').click(); await flush();
  let review = doc.querySelector('#documentReview details'); review.open = true;
  review.dispatchEvent(new win.Event('toggle')); await flush();
  assert.match(review.textContent, /Original fixture restored/);
  review.querySelector('button').click(); await flush();
  assert.match(doc.querySelector('#note .ProseMirror').textContent, /Original fixture restored/);
  doc.querySelector('#documentCandidates').click(); await flush();
  review = doc.querySelector('#documentReview details'); review.open = true;
  review.dispatchEvent(new win.Event('toggle')); await flush();
  review.querySelector('button').click(); await flush();
  assert.match(doc.querySelector('#note .ProseMirror').textContent, /Generated fixture review/);
  doc.querySelector('#documentCandidates').click(); await flush();
  review = doc.querySelector('#documentReview details'); review.open = true;
  review.dispatchEvent(new win.Event('toggle')); await flush();
  deferApply = true; review.querySelector('button').click(); await flush();
  assert.ok(pendingApply, 'reviewed apply is in flight');
  win.eval("fixtureWorkspace.meetingDocument.editor.commands.insertContent('Typing during apply ')");
  pendingApply(); await flush(); deferApply = false;
  assert.match(doc.querySelector('#note .ProseMirror').textContent, /Typing during apply/);
  assert.ok(win.eval('fixtureWorkspace.meetingDocument.session.conflict'), 'late apply response retains local draft as conflict');
  await win.eval('fixtureWorkspace.meetingDocument.session.keepDraft()'); await flush();
  const editor = doc.querySelector('#note .ProseMirror'); assert.ok(editor); assert.equal(win.location.hash, '#/m/meeting-one');
  assert.equal(doc.querySelector('ul.notes'), null, 'one document replaces saved entry list');
  editor.textContent = 'Inline changed'; editor.dispatchEvent(new win.Event('input', { bubbles: true })); await new Promise(resolve => win.setTimeout(resolve, 20));
  await win.MNEditor.flush(); assert.match(JSON.stringify(documentNote.body), /Inline changed/); assert.equal(note.workstream_id, 'other');
  assert.doesNotMatch(doc.querySelector('#view').textContent, /Line timing records authoring/);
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
  const longTitle = 'Unbroken_customer_workstream_'.repeat(35);
  items.push(...Array.from({ length: 5 }, (_, index) => ({ id: `preview-${index}`, title: index ? `Preview ${index}` : longTitle, body: '', done: false, due_date: `2026-10-${20 + index}`, workstream_id: 'other' })));
  items.push({ id: 'snoozed-preview', title: 'Hidden snoozed', body: '', done: false, snoozed_until: Date.now() / 1000 + 86400 });
  version++; await win.eval('todoRefresh()'); await flush();
  assert.equal(doc.querySelectorAll('.todo-item').length, 7);
  assert.equal(doc.querySelector('.snz'), null);
  assert.deepEqual([...doc.querySelectorAll('.todo-item')].slice(0, 5).map(row => row.dataset.id), ['preview-0', 'preview-1', 'preview-2', 'preview-3', 'preview-4']);
  assert.equal(doc.querySelector('.todo-see-more').getAttribute('href'), '#/tasks');
  assert.ok(doc.querySelector('.home-grid > aside'));
  assert.equal(doc.querySelector('.todo-item .tt').value, longTitle);
  for (const width of [1100, 750, 375, 320]) taskGrid(width, true);
  taskGrid(375, true, true);
  for (const button of doc.querySelectorAll('.rt-bar .rt-text')) assert.equal(computed(button).width, 'auto');
  input(doc.querySelector('.todo-item .tt'), 'Preview edited'); await win.eval('todoSave()'); await flush();
  assert.equal(items.length, 10, 'Home saves all tasks, including completed and snoozed items');
  await navigate('#/tasks'); assert.equal(doc.querySelectorAll('.items > .todo-item').length, 7);
  assert.ok(doc.querySelector('.snz')); assert.ok(doc.querySelector('details.snoozed'));
  atViewport(1100);
  assert.equal(computed('.home-grid').gridTemplateColumns, 'minmax(0,1fr)');
  assert.equal(computed('#homeRest').display, 'none');
  await navigate('#/upcoming');
  for (const width of [1100, 375, 320]) {
    atViewport(width);
    assert.equal(computed('.home-grid').gridTemplateColumns, 'minmax(0,1fr)');
    assert.equal(computed('#homeTasks').display, 'none');
    assert.notEqual(computed('#homeRest').display, 'none');
    assert.equal(computed('.upcoming-card').flexWrap, 'wrap');
    assert.equal(computed('.meeting-copy').minWidth, '0');
    assert.equal(computed('.upcoming-card .actions').flexWrap, 'wrap');
    assert.equal(computed('.adhoc-card input').minWidth, '0');
    assert.equal(doc.querySelectorAll('.upcoming-card button').length, 2);
  }
  assert.equal(meetingCreates.length, 1); assert.equal(errors.length, 0);
  dom.window.close(); console.log('PASS compact overview/menu, safe combined fields, scoped archive/restore/full TODO saves, explicit sign-in, scoped meeting creation, unified pinned Notes, inline timestamp editing/draft recovery');
})().catch(error => { console.error(error); dom.window.close(); process.exitCode = 1; });
