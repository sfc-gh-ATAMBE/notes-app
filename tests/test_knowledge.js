const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { JSDOM } = require('jsdom');
const dom = new JSDOM('<nav id="tabs"><a data-tab="graph"></a></nav><main id="view"></main>', { url: 'http://127.0.0.1:8765/#/graph', runScripts: 'outside-only' });
const window = dom.window;
const doc = window.document;
const sheet = doc.createElement('style');
const css = fs.readFileSync(path.join(__dirname, '../mn/static/style.css'), 'utf8');
const tokens = Object.fromEntries([...css.matchAll(/--([\w-]+):([^;]+);/g)].map(match => [match[1], match[2].trim()]));
const resolve = value => value.replace(/var\(--([\w-]+)\)/g, (_, name) => resolve(tokens[name]));
sheet.textContent = resolve(css); doc.head.append(sheet);
const data = { signed_in: false, jobs: [{ state: 'waiting_signin' }],
  people: [{ id: 'p1', name: 'Mira <img src=x onerror=alert(1)>', revision: 0, aliases: ['Mira'], provenance: ['calendar:e1'], unresolved: false,
    identifiers: [{ kind: 'email', realm: '', value: 'mira@example.com', verified: true }] }],
  workstreams: [{ id: 'atlas', name: 'Atlas' }], participants: [{ person_id: 'p1', role: 'invited', date: '2026-10-30', source_id: 'calendar:e1', quote: 'mira@example.com' }],
  claims: [{ id: 'c1', entity_id: 'page:n1', person_id: 'p1', description: 'Review pilot <script>bad()</script>', workstream_id: 'atlas', relation: 'responsible', kind: 'inferred', confidence: .7,
    source_id: 'page:n1', source_url: 'javascript:alert(1)', source_date: '2026-10-30', quote: 'Mira will review the pilot.', decision: 'pending', revision: 0, outdated: false },
    { id: 'c2', entity_id: 'meeting:m1', person_id: 'p1', description: 'Historical action', workstream_id: 'atlas', relation: 'contributes', kind: 'explicit', confidence: .9,
      source_id: 'summary:m1:local', source_url: '#/m/m1', source_date: '2026-10-29', quote: 'Mira will send report.', decision: 'accepted', revision: 1, outdated: true }],
  assignments: [{ id: 'a1', entity_id: 'page:n1', workstream_id: 'atlas', confidence: .7, source_id: 'page:n1', source_url: '#/p/n1', source_date: '2026-10-30', quote: 'Atlas pilot', decision: 'pending', revision: 0, outdated: false }] };
const requests = [];
window.api = async (url, opts) => { if (opts) requests.push({ url, ...opts }); return data; };
window.disposeEditors = () => {}; window.workspaceUI = {}; window.view = window.document.getElementById('view'); window.alertErr = error => { throw error; };
window.eval(fs.readFileSync(path.join(__dirname, '../mn/static/knowledge.js'), 'utf8'));
(async () => {
  await window.knowledgeGraph();
  assert.equal(window.document.querySelectorAll('#graphClaims tr').length, 2);
  assert.equal(doc.querySelectorAll('#graphVisual svg').length, 1);
  assert.equal(window.document.querySelectorAll('#graphVisual svg line').length, 4);
  assert.equal(doc.querySelectorAll('#graphVisual svg circle').length, 6);
  const legacyVisual = doc.getElementById('graphVisual'); legacyVisual.classList.add('graph-visual');
  window.renderKnowledge();
  const edge = doc.querySelector('#graphVisual svg line');
  assert.equal(window.getComputedStyle(edge).stroke, '#58677a', 'relationship edges use legible ink, not the faint card-border token');
  for (const selector of ['.graph-visual', '.graph-table-wrap']) {
    const style = window.getComputedStyle(doc.querySelector(selector));
    assert.equal(style.overflow, 'auto'); assert.equal(style.minWidth, '0'); assert.equal(style.maxWidth, '100%');
  }
  assert.equal(window.getComputedStyle(doc.querySelector('.graph-table')).minWidth, '720px');
  assert.equal(window.getComputedStyle(doc.querySelector('#graphVisual svg')).minWidth, '680px');
  assert.equal(doc.querySelector('#graphVisual svg').getAttribute('role'), 'img');
  assert.ok(doc.querySelector('#graphVisual svg').getAttribute('aria-label'));
  data.claims[0].quote = 'long_unbroken_evidence_'.repeat(100);
  window.renderKnowledge();
  const cell = doc.querySelectorAll('#graphClaims tr:first-child td')[3];
  assert.equal(window.getComputedStyle(cell).overflowWrap, 'anywhere');
  assert.match(cell.textContent, /long_unbroken_evidence_/);
  assert.equal(window.document.querySelectorAll('img,script').length, 0);
  assert.equal(window.document.querySelectorAll('a[href^="javascript:"]').length, 0);
  assert.match(window.document.getElementById('graphHealth').textContent, /existing Snowflake sign-in/);
  assert.match(window.document.getElementById('graphParticipants').textContent, /invited/);
  assert.equal(window.document.querySelectorAll('#graphClaims tr').length, 2);
  const query = window.document.getElementById('graphSearch'); query.value = 'Historical'; query.dispatchEvent(new window.Event('input'));
  assert.equal(window.document.querySelectorAll('#graphClaims tr').length, 1);
  assert.match(window.document.getElementById('graphClaims').textContent, /Outdated evidence/);
  assert.equal([...window.document.querySelectorAll('#graphClaims button')].find(button => button.textContent === 'Approve').disabled, true);
  query.value = ''; query.dispatchEvent(new window.Event('input'));
  const select = window.document.getElementById('graphDecision'); select.value = 'pending'; select.dispatchEvent(new window.Event('input'));
  assert.equal(window.document.querySelectorAll('#graphClaims tr').length, 1);
  window.document.querySelector('#graphClaims button').click(); await new Promise(resolve => setTimeout(resolve, 0));
  assert.equal(requests[0].url, '/api/knowledge/claims/c1/review'); assert.equal(requests[0].body.decision, 'accepted');
  const correct = [...window.document.querySelectorAll('#graphClaims button')].find(button => button.textContent === 'Correct'); correct.click();
  assert.equal(window.document.getElementById('graphCorrection').querySelectorAll('select').length, 2);
  const form = window.document.getElementById('graphCorrection').querySelector('form'); form.querySelector('input').value = 'Manual corrected action'; form.dispatchEvent(new window.Event('submit', { cancelable: true }));
  await new Promise(resolve => setTimeout(resolve, 0));
  assert.equal(requests[1].body.fields.description, 'Manual corrected action');
  window.document.getElementById('graphPeople').querySelector('button').click();
  assert.match(window.document.getElementById('graphCorrection').textContent, /manual claims, not connector-verified/);
  const identity = window.document.getElementById('graphCorrection').querySelector('form'); const inputs = identity.querySelectorAll('input'); inputs[0].value = 'Mira'; inputs[2].value = 'manual@example.com'; identity.dispatchEvent(new window.Event('submit', { cancelable: true }));
  await new Promise(resolve => setTimeout(resolve, 0));
  assert.equal(requests[2].url, '/api/knowledge/people/p1'); assert.equal(requests[2].body.identifiers[0].kind, 'email');
  window.document.getElementById('graphAssignments').querySelector('button').click(); await new Promise(resolve => setTimeout(resolve, 0));
  assert.equal(requests[3].url, '/api/knowledge/assignments/a1/review');
  assert.ok(requests.every(request => !request.url.includes('/api/todos')));
  console.log('Knowledge graph DOM, SVG, escaping, filters, review and correction controls pass');
  window.close();
})().catch(error => { console.error(error); window.close(); process.exitCode = 1; });
