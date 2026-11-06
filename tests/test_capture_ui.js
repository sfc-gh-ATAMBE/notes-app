// Home "Captured sessions" card and unread marking; transport is entirely offline.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { JSDOM } = require('jsdom');
const root = path.join(__dirname, '..');
const html = fs.readFileSync(path.join(root, 'mn/static/index.html'), 'utf8').replace(/<script[^>]*><\/script>/g, '');
const source = ['editor.js', 'workspace.js', 'app.js'].map(file => fs.readFileSync(path.join(root, 'mn/static', file), 'utf8')).join('\n');
const flush = async () => { for (let count = 0; count < 180; count++) await Promise.resolve(); };
const reply = value => ({ ok: true, json: async () => structuredClone(value) });
const dom = new JSDOM(html, { url: 'http://127.0.0.1:8787/#/', runScripts: 'outside-only', pretendToBeVisual: true });
const win = dom.window, doc = win.document;
win.structuredClone = structuredClone; win.CSS = { escape: value => value };
win.alert = message => { throw new Error(message); };
win.setTimeout = () => 0; win.clearTimeout = () => {}; win.setInterval = () => 0; win.clearInterval = () => {};
const meetings = [
  { id: 'cap1', title: 'The AI Blueprint for Finance Teams', status: 'done', captured: 1, unread: 1, rec_started_at: 1793900000 },
  { id: 'cap2', title: 'Tax Agents', status: 'capturing', captured: 1, unread: 0, progress: 'Downloading audio', created_at: 1793910000 },
  { id: 'norm', title: 'Weekly 1:1', status: 'done', captured: 0, unread: 0, rec_started_at: 1793800000 },
];
const posts = [];
win.fetch = async (url, options = {}) => {
  if (options.method === 'POST') posts.push({ url, body: options.body ? JSON.parse(options.body) : null });
  if (url === '/api/state') return reply({ upcoming: [], meetings, recording: null, recorder: { meeting_id: null } });
  if (url === '/api/capture-url') return reply({ job: 'j1', meeting_id: 'cap3', state: 'queued' });
  if (url === '/api/workstreams') return reply([{ id: 'other', name: 'Other', parent_id: null, archived: false }]);
  if (url === '/api/todos') return reply({ items: [], suggested: [], version: 0, slack_poll: { status: 'disconnected' } });
  if (url === '/api/signin/status') return reply({ snowflake: { status: 'signed_in' } });
  if (url === '/api/calendar/insights') return reply({ status: 'ready', conflicts: [], notices: [] });
  if (url === '/api/meetings/cap1') return reply({ meeting: { ...meetings[0], attendees: '', workstream_id: 'other' }, document: { body: { type: 'doc', content: [{ type: 'paragraph' }] }, revision: 0 }, my_names: [], summaries: {}, segments: [], recording: false, recorder: { meeting_id: null } });
  if (url === '/api/meetings/cap1/read') return reply({ ok: true });
  if (url.startsWith('/api/context-refs/')) return reply({ items: [], incoming: [], outgoing: [] });
  if (url.startsWith('/api/meetings/cap1/')) return reply({});
  throw new Error('Unexpected endpoint ' + url);
};
const deadline = setTimeout(() => { dom.window.close(); console.error('Capture suite deadline exceeded'); process.exit(1); }, 20000);
const navigate = async hash => { win.history.replaceState(null, '', hash); win.dispatchEvent(new win.HashChangeEvent('hashchange')); await flush(); };
(async () => {
  win.eval(source); await flush();
  const rows = [...doc.querySelectorAll('#captureList .capture-row')];
  assert.equal(rows.length, 2, 'only captured meetings are listed');
  assert.ok(rows[0].classList.contains('unread') && rows[0].querySelector('.unread-dot'), 'unread capture first, with a dot');
  assert.match(rows[0].textContent, /AI Blueprint/);
  assert.match(rows[1].textContent, /Downloading audio/, 'in-flight capture shows its progress');
  assert.equal(rows[1].querySelector('.unread-dot'), null);
  assert.equal(doc.querySelector('#captureUnread').textContent, '1 unread');

  const form = doc.querySelector('#captureForm');
  form.elements.url.value = 'https://events.example.com/agenda';
  form.elements.target.value = 'Tax Agents';
  form.elements.passcode.value = 'pw';
  form.dispatchEvent(new win.Event('submit', { cancelable: true })); await flush();
  assert.deepEqual(posts.find(p => p.url === '/api/capture-url').body,
    { url: 'https://events.example.com/agenda', target: 'Tax Agents', passcode: 'pw', description: null });
  assert.equal(form.elements.passcode.value, '', 'form (and passcode) cleared after queueing');
  assert.match(doc.querySelector('#captureNotice').textContent, /Queued/);

  await navigate('#/m/cap1');
  assert.ok(posts.some(p => p.url === '/api/meetings/cap1/read'), 'opening an unread meeting marks it read');
  clearTimeout(deadline); dom.window.close();
  console.log('capture UI tests passed');
})().catch(error => { console.error(error); process.exit(1); });
