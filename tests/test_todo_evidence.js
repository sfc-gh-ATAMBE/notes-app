const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { JSDOM } = require('jsdom');
const root = path.join(__dirname, '..');
const html = fs.readFileSync(path.join(root, 'mn/static/index.html'), 'utf8').replace(/<script[^>]*><\/script>/g, '');
const dom = new JSDOM(html, { url: 'http://127.0.0.1:8787/#/tasks', runScripts: 'outside-only', pretendToBeVisual: true });
const win = dom.window, doc = win.document;
win.structuredClone = structuredClone; win.CSS = { escape: value => value };
win.alert = message => { throw new Error(message); };
const evidence = { ownership_quote: '<img src=x onerror=bad> Please review', deadline_quote: 'tomorrow', timestamp: '1000.1' };
let items = [{ id: 'active-task', title: 'Review proposal', body: 'Only task description', done: false,
  source: 'slack', source_requester: 'Requester', source_url: 'https://team.slack.com/archives/C1/p1', evidence, workstream_id: 'other' }];
let suggested = [{ id: 'suggested-task', title: 'Meet reviewer', body: 'Describe the meeting task', meeting_id: 'meeting-one',
  evidence: { quote: 'Source proof', meeting_title: 'Meeting', timestamp: '00:12' }, workstream_id: 'other' }];
let version = 0, acceptCalls = 0, writes = 0, conflict = false;
win.fetch = async (url, options = {}) => {
  let result;
  if (url === '/api/workstreams') result = [{ id: 'other', name: 'Other', parent_id: null, archived: false }];
  else if (url === '/api/todos') {
    if (options.method === 'PUT') {
      const sent = JSON.parse(options.body); writes++;
      if (conflict) {
        conflict = false; version++; items[0].evidence = { ...evidence, requester: 'Remote provenance' };
        return { ok: false, status: 409, json: async () => ({ conflict: true, items, suggested, version }) };
      }
      assert.equal(sent.base_version, version); items = sent.items; version++;
      result = { version };
    } else result = { items, suggested, version, slack_poll: { status: 'ready' } };
  } else if (url.endsWith('/accept')) {
    acceptCalls++; items.push({ ...suggested[0], done: false }); suggested = []; result = { version: ++version };
  } else if (url === '/api/state') result = { upcoming: [], meetings: [], recording: false };
  else if (url === '/api/calendar/insights') result = { status: 'ready', conflicts: [], notices: [] };
  else if (url === '/api/signin/status') result = Object.fromEntries(['slack', 'calendar', 'drive', 'snowflake'].map(service => [service, { status: 'signed_in' }]));
  else throw new Error('Unexpected endpoint ' + url);
  return { ok: true, json: async () => structuredClone(result) };
};
win.eval(['editor.js', 'workspace.js', 'app.js'].map(file => fs.readFileSync(path.join(root, 'mn/static', file), 'utf8')).join('\n'));
const flush = async () => { for (let count = 0; count < 50; count++) await Promise.resolve(); };
const navigate = async hash => { win.location.hash = hash; await new Promise(resolve => win.setTimeout(resolve, 20)); await flush(); };
function checkMenu(row, expected) {
  const menu = row.querySelector('.task-evidence-menu'), panel = menu.querySelector('.task-evidence');
  assert.equal(menu.open, false); assert.equal(panel.hidden, true);
  assert.match(menu.querySelector('summary').getAttribute('aria-label'), /Evidence options for/);
  menu.open = true; assert.equal(panel.hidden, true, 'opening overflow alone does not reveal proof');
  menu.querySelector('.evidence-view').click(); assert.equal(panel.hidden, false);
  assert.match(panel.textContent, expected); assert.equal(menu.querySelector('.evidence-view').getAttribute('aria-expanded'), 'true');
  assert.equal(panel.querySelector('textarea,input,img'), null);
  menu.querySelector('.evidence-view').dispatchEvent(new win.KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
  assert.equal(menu.open, false); assert.equal(panel.hidden, true); assert.equal(doc.activeElement, menu.querySelector('summary'));
}
(async () => {
  await flush();
  const row = doc.querySelector('.todo-item');
  assert.equal(row.querySelector('.body').value, 'Only task description');
  row.querySelector('.tgl').click(); assert.equal(row.querySelector('.task-evidence').hidden, true);
  assert.equal(row.querySelector('.tb .task-evidence'), null, 'evidence is not inside editable task details');
  checkMenu(row, /Please review/);
  assert.equal(row.querySelector('.task-evidence a').getAttribute('href'), 'https://team.slack.com/archives/C1/p1');
  checkMenu(doc.querySelector('.sugg-item'), /Source proof/);
  assert.equal(acceptCalls, 0, 'evidence click never accepts or dismisses suggestion');
  conflict = true;
  const body = row.querySelector('.body'); body.value = 'Edited task body'; body.dispatchEvent(new win.Event('input', { bubbles: true }));
  doc.querySelector('.todo-save').click(); await flush(); await new Promise(resolve => win.setTimeout(resolve, 20)); await flush();
  assert.equal(items[0].body, 'Edited task body'); assert.equal(items[0].evidence.requester, 'Remote provenance');
  assert.ok(writes >= 2); assert.equal(doc.querySelector('.task-evidence').hidden, true);
  doc.querySelector('.s-accept').click(); await flush(); assert.equal(acceptCalls, 1);
  assert.equal(items[1].body, 'Describe the meeting task'); assert.equal(items[1].evidence.quote, 'Source proof');
  await navigate('#/');
  for (const task of doc.querySelectorAll('.todo-item')) assert.equal(task.querySelector('.task-evidence').hidden, true);
  checkMenu(doc.querySelector('.todo-item'), /Please review/);
  const source = fs.readFileSync(path.join(root, 'mn/static/app.js'), 'utf8');
  const start = source.indexOf('function slackProvenance('), end = source.indexOf('function taskEvidenceMenu(', start);
  win.eval(source.slice(start, end));
  assert.doesNotMatch(win.slackProvenance({ source: 'slack', source_url: 'javascript:alert(1)' }), /href=/);
  assert.doesNotMatch(win.slackProvenance({ source: 'slack', source_url: 'https://team.slack.com.evil.test/archives/x' }), /href=/);
  console.log('PASS description-only UI, nested Evidence action, escaping/URLs, Escape/focus, suggestion acceptance, 409 metadata merge and Home collapse');
  dom.window.close();
})().catch(error => { console.error(error); dom.window.close(); process.exitCode = 1; });
