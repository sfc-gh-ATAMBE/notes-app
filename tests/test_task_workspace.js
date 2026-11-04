// Actual app + bundled editor in JSDOM. All transport is synthetic and local.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { JSDOM } = require('jsdom');
const root = path.join(__dirname, '..');
const html = fs.readFileSync(path.join(root, 'mn/static/index.html'), 'utf8').replace(/<script[^>]*><\/script>/g, '');
const dom = new JSDOM(html, { url: 'http://127.0.0.1:8787/#/tasks', runScripts: 'outside-only', pretendToBeVisual: true });
const win = dom.window, doc = win.document;
const css = fs.readFileSync(path.join(root, 'mn/static/style.css'), 'utf8');
const tokens = Object.fromEntries([...css.matchAll(/--([\w-]+):([^;]+);/g)].map(match => [match[1], match[2].trim()]));
const resolve = value => value.replace(/var\(--([\w-]+)\)/g, (_, name) => resolve(tokens[name]));
const styles = doc.createElement('style'); styles.textContent = resolve(css); doc.head.append(styles);
const computed = selector => win.getComputedStyle(doc.querySelector(selector));
win.structuredClone = structuredClone; win.CSS = { escape: value => value }; win.confirm = () => true;
const alerts = []; win.alert = value => alerts.push(value);
const hash = 'a'.repeat(64), hash2 = 'b'.repeat(64);
const resource = { requested_ref: 'page:one', ref: 'page:one', href: '#/ref/page:one', title: '<img src=x onerror=bad> Note', availability: 'available', content_hash: hash, coverage: 'complete current local resource' };
const origin = { ...resource, requested_ref: 'meeting:origin', ref: 'meeting:origin', href: '#/ref/meeting:origin', title: 'Origin meeting' };
let items = [{ id: 'one', title: 'Task one', body: 'Description only', status: 'active', done: false, workstream_id: 'other' },
  { id: 'two', title: 'Hidden other task', body: 'Preserve me', done: false, workstream_id: 'elsewhere', evidence: { quote: 'immutable' } }];
let version = 0;
const validPlan = { goal: 'Read context', steps: ['Read'], proposed_reads: ['page:one'], proposed_changes: [], outputs: ['Summary'], dependencies: [], questions: [], citations: [{ ref: 'page:one', content_hash: hash }], outward_actions: [] };
let plan = { revision: 0, snapshot_hash: hash, state: 'empty', plan: null, fresh: false, approved: false, ready: false, approval_id: null };
let attachments = { revision: 0, attachments: [] }, job = { state: 'idle' };
const reason = 'Installed ACP does not provide verified confinement of agent-owned tools or mandatory per-operation approval. No task prompt will be submitted.';
let verification = { state: 'idle' };
let availability = { available: false, state: 'blocked_policy', reason };
let run, events = [], holdTodo = false, releaseTodo, planConflict = false, attachmentConflict = false, failSearch = false, staleChunk = false, releaseDetail, holdDetail = false;
let holdPlan = false, releasePlan, rejectPermission = false, failTodo = false, latePlanOutcome = null;
let channel;
win.BroadcastChannel = class { constructor(name) { if (name === 'meeting-notes') channel = this; } postMessage() {} close() {} };
const calls = [], writes = [];
const clone = value => structuredClone(value);
const response = (value, status = 200) => ({ ok: status < 400, status, statusText: 'Conflict', json: async () => clone(value) });
function savedPlan(value) {
  plan = { ...plan, revision: plan.revision + 1, state: 'draft', fresh: true, ready: false, approved: false, approval_id: null,
    plan: { plan: clone(value), revision: plan.revision + 1, plan_hash: hash2, snapshot_hash: plan.snapshot_hash } };
}
win.fetch = async (url, options = {}) => {
  const body = options.body ? JSON.parse(options.body) : null, method = options.method || 'GET'; calls.push({ url, method, body });
  if (url === '/api/workstreams') return response([{ id: 'other', name: 'Other', parent_id: null, archived: false }]);
  if (url === '/api/todos') {
    if (method === 'PUT') {
      writes.push(clone(body));
      if (failTodo) { failTodo = false; return response({ detail: 'Task save offline' }, 503); }
      if (holdTodo) { holdTodo = false; await new Promise(resolve => { releaseTodo = resolve; }); }
      assert.equal(body.items.length, 2, 'task detail never sends a filtered subset');
      assert.equal(body.items[1].body, 'Preserve me'); assert.equal(body.items[1].evidence.quote, 'immutable');
      if (body.base_version !== version) return response({ conflict: true, items, version }, 409);
      items = clone(body.items); return response({ version: ++version });
    }
    return response({ items, suggested: [], version, slack_poll: { status: 'ready' } });
  }
  if (url === '/api/state') return response({ upcoming: [], meetings: [], recording: false });
  if (url === '/api/calendar/insights') return response({ status: 'ready', conflicts: [], notices: [] });
  if (url === '/api/signin/status') return response(Object.fromEntries(['slack', 'calendar', 'drive', 'snowflake'].map(service => [service, { status: 'signed_in' }])));
  if (url === '/api/task-execution/verify') {
    if (method === 'POST') { assert.deepEqual(body, { allow_login: true }); verification = { id: 'verify-one', state: 'running' }; availability = { available: false, reason: 'Verifying' }; }
    return response(verification, method === 'POST' ? 202 : 200);
  }
  if (url === '/api/task-execution/verify/verify-one/cancel') { verification = { id: 'verify-one', state: 'cancelled' }; return response(verification); }
  if (url.endsWith('/outputs/output-one')) return { ok: true, text: async () => '<script>draft preview only</script>' };
  if (url === '/api/task-execution/availability') return response(availability);
  if (url.startsWith('/api/context-refs/search')) {
    if (failSearch) return response({ detail: 'Search offline' }, 503);
    return response([resource]);
  }
  if (url === '/api/todos/one/detail') {
    if (holdDetail) { holdDetail = false; await new Promise(resolve => { releaseDetail = resolve; }); }
    return response({ task: items[0], attached_context: attachments, origin: [origin], backlinks: [{ source: resource }], evidence: { quote: '<script>evidence</script>' } });
  }
  if (url === '/api/todos/one/context/preparation') return response({ scope: { revision: 0, providers: [], source_refs: [] }, package: null, fresh: false });
  if (url === '/api/todos/one/context') {
    if (method === 'PUT') {
      assert.deepEqual(Object.keys(body).sort(), ['attachments', 'base_revision']);
      if (attachmentConflict) { attachmentConflict = false; attachments.revision++; return response({ conflict: true, document: attachments }, 409); }
      assert.equal(body.base_revision, attachments.revision); attachments = { revision: attachments.revision + 1, attachments: body.attachments };
      plan = { ...plan, snapshot_hash: hash2, state: plan.plan ? 'stale' : 'empty', ready: false, fresh: false, approved: false, approval_id: null };
    }
    return response(method === 'PUT' ? attachments : { resources: [resource], coverage: 'bounded graph enumeration', omissions: [], attachments: attachments.attachments });
  }
  if (url.startsWith('/api/todos/one/context/resource?')) {
    const query = new URL(url, win.location.origin).searchParams, offset = Number(query.get('offset'));
    assert.equal(query.get('format'), 'markdown'); assert.equal(query.get('expected_hash'), hash);
    if (staleChunk && offset) return response({ conflict: true, document: { restart_offset: 0 } }, 409);
    return response({ resource, chunk: offset ? 'second <script>unsafe</script>' : 'first ', offset, next_offset: offset ? null : 6, complete: !!offset });
  }
  if (url === '/api/todos/one/context/readable') return response({ markdown: '# Manifest only' });
  if (url === '/api/todos/one/plan') {
    if (method === 'PUT') {
      if (holdPlan) { holdPlan = false; await new Promise(resolve => { releasePlan = resolve; }); }
      if (latePlanOutcome === 'error') { latePlanOutcome = null; return response({ detail: 'Late offline failure' }, 503); }
      if (latePlanOutcome === '409') { latePlanOutcome = null; planConflict = true; }
      if (planConflict) { planConflict = false; plan.revision++; return response({ conflict: true, document: plan }, 409); }
      assert.equal(body.base_revision, plan.revision); assert.equal(body.expected_snapshot_hash, plan.snapshot_hash);
      savedPlan(body.plan);
    }
    return response(plan);
  }
  if (url.startsWith('/api/todos/one/plan/generation')) return response(job);
  if (url === '/api/todos/one/plan/generate') {
    assert.equal(body.base_revision, plan.revision); assert.equal(body.expected_snapshot_hash, plan.snapshot_hash);
    job = { state: 'queued', id: 'job-one' }; plan.revision++; plan.approved = plan.ready = false; plan.approval_id = null; return response(job, 202);
  }
  if (url === '/api/todos/one/plan/approve') {
    assert.equal(body.base_revision, plan.revision); assert.equal(body.plan_revision, plan.plan.revision); assert.equal(body.plan_hash, hash2);
    assert.equal(body.expected_snapshot_hash, plan.snapshot_hash);
    plan = { ...plan, revision: plan.revision + 1, approved: true, ready: true, approval_id: 'approved-one', state: 'approved' }; return response(plan);
  }
  if (url === '/api/todos/one/plan/discard') { plan = { ...plan, revision: plan.revision + 1, state: 'empty', plan: null, ready: false }; return response(plan); }
  if (url === '/api/todos/one/runs' && method === 'POST') {
    assert.equal(body.approval_id, 'approved-one'); assert.ok(body.request_id); assert.equal(typeof body.allow_login, 'boolean');
    run = { id: 'run-one', state: 'requested', permissions: [] }; return response(run, 202);
  }
  if (url === '/api/todos/one/runs/run-one') return response(run);
  if (url.startsWith('/api/todos/one/runs/run-one/events?')) {
    const after = Number(new URL(url, win.location.origin).searchParams.get('after'));
    const page = events.filter(event => event.sequence > after).slice(0, 1);
    return response({ events: page, next_after: page.at(-1)?.sequence || after, has_more: events.some(event => event.sequence > (page.at(-1)?.sequence || after)) });
  }
  if (url.endsWith('/permissions/permission-one')) {
    if (rejectPermission) { rejectPermission = false; return response({ conflict: true, document: { reason: 'permission_expired_or_already_decided' } }, 409); }
    assert.equal(body.operation_hash, hash); assert.ok(['deny', 'approve_once'].includes(body.decision));
    run.permissions[0].state = body.decision; run.state = 'running'; return response(run);
  }
  if (url.endsWith('/cancel')) { run = { ...run, state: 'cancelled', receipt: { task_completed: false, no_replay: true } }; return response(run); }
  throw new Error('Unexpected endpoint: ' + method + ' ' + url);
};
win.eval(['editor.js', 'workspace.js', 'app.js'].map(file => fs.readFileSync(path.join(root, 'mn/static', file), 'utf8')).join('\n'));
const flush = async () => { for (let count = 0; count < 120; count++) await Promise.resolve(); };
const wait = async (ms = 30) => { await new Promise(resolve => win.setTimeout(resolve, ms)); await flush(); };
const navigate = async hash => { win.location.hash = hash; await wait(); };
const input = (selector, value) => { const el = doc.querySelector(selector); el.value = value; el.dispatchEvent(new win.Event('input', { bubbles: true })); return el; };
const click = async selector => { doc.querySelector(selector).click(); await flush(); };
const count = url => calls.filter(call => call.url === url && call.method === 'POST').length;
(async () => {
  await flush(); assert.equal(doc.querySelector('.task-open').getAttribute('href'), '#/task/one');
  await navigate('#/task/one');
  assert.ok(doc.querySelector('#contextScope'));
  assert.deepEqual([...doc.querySelectorAll('.task-stages a')].map(link => link.textContent), ['1 Prepare', '2 Review', '3 Run', '4 Results']);
  assert.equal(doc.querySelector('#planAdvanced').open, false);
  assert.equal(doc.querySelector('#runDiagnostics').open, false);
  assert.match(doc.querySelector('#taskNextState').textContent, /prepare context/);
  assert.ok(doc.querySelector('#taskNext'));
  assert.equal(doc.querySelector('#contextPreparationStatus').closest('details'), null, 'compact coverage remains visible');
  assert.match(doc.querySelector('#contextScope').textContent, /Discovery does not grant neighbor bodies/);
  assert.equal(doc.querySelector('#contextDrive').checked, false);
  assert.equal(doc.querySelector('#contextResume').disabled, true);
  assert.equal(calls.filter(call => call.url.endsWith('/context/prepare')).length, 0, 'opening task never starts external reads');
  assert.equal(doc.querySelector('#taskExecute').disabled, true); assert.equal(doc.querySelector('#executionReason').textContent, reason);
  assert.equal(computed('#taskExecute').cursor, 'not-allowed');
  assert.equal(computed('#taskExecute').backgroundColor, 'rgb(237, 241, 246)');
  assert.equal(computed('.task-workspace').minWidth, '0');
  assert.equal(computed('#taskEvidence pre').overflow, 'auto');
  assert.equal(computed('#taskError').display, 'none');
  assert.equal(doc.querySelector('#executionReason').getAttribute('role'), 'status');
  assert.equal(doc.querySelector('#taskOrigins button'), null, 'origins cannot be removed');
  assert.equal(doc.querySelector('#taskEvidence').open, false); assert.equal(doc.querySelector('#taskDescription').value, 'Description only');
  assert.equal(doc.querySelector('.task-workspace script, .task-workspace img'), null);
  assert.equal(doc.querySelector('#taskBacklinks a').getAttribute('href'), '#/ref/page:one');
  assert.equal(doc.activeElement.id, 'taskHeading');
  // Broadcast, visibility and explicit refresh synchronize clean fields before later edits.
  for (const source of ['broadcast', 'visibility', 'explicit']) {
    items[0].title = 'Remote title ' + source; items[0].body = 'Remote body ' + source; version++;
    if (source === 'broadcast') await channel.onmessage({ data: { type: 'todos' } });
    else if (source === 'visibility') { doc.dispatchEvent(new win.Event('visibilitychange')); await flush(); }
    else await click('#contextRefresh');
    assert.equal(doc.querySelector('#taskTitle').value, items[0].title);
    assert.equal(doc.querySelector('#taskDescription').value, items[0].body);
    input('#taskDescription', items[0].body + ' local'); await click('#taskSave');
    assert.equal(items[0].title, 'Remote title ' + source);
  }
  // Dirty fields retain their original base; unrelated remote fields merge into the UI and PUT.
  input('#taskDescription', 'Local dirty body');
  items[0].title = 'Remote clean title'; items[0].body = 'Concurrent remote body'; version++;
  await channel.onmessage({ data: { type: 'todos' } });
  assert.equal(doc.querySelector('#taskTitle').value, 'Remote clean title');
  assert.equal(doc.querySelector('#taskDescription').value, 'Local dirty body');
  await click('#taskSave'); assert.equal(items[0].title, 'Remote clean title'); assert.equal(items[0].body, 'Local dirty body');
  // Save barrier waits for both the in-flight array and newer edits.
  const writesBefore = writes.length;
  holdTodo = true; input('#taskDescription', 'First edit'); doc.querySelector('#taskSave').click(); await flush();
  assert.ok(releaseTodo); input('#taskDescription', 'Second edit');
  assert.equal(count('/api/todos/one/plan/generate'), 0); releaseTodo(); await flush();
  assert.equal(writes.length, writesBefore + 2); assert.equal(items[0].body, 'Second edit');
  // Refresh during an in-flight write must not advance its CAS base; 409 merges remote clean fields.
  holdTodo = true; input('#taskDescription', 'CAS local body'); doc.querySelector('#taskSave').click(); await flush();
  items[0].title = 'CAS remote title'; version++;
  await channel.onmessage({ data: { type: 'todos' } });
  releaseTodo(); await flush();
  assert.equal(items[0].body, 'CAS local body'); assert.equal(items[0].title, 'CAS remote title');
  assert.equal(doc.querySelector('#taskTitle').value, 'CAS remote title');
  // Retained invalid draft survives failed save and navigation; no model request.
  input('#taskPlan', '{invalid'); await click('#planSave'); assert.match(doc.querySelector('#taskPlanSaveState').textContent, /valid JSON/);
  assert.notEqual(computed('#taskPlanSaveState').display, 'none');
  assert.equal(doc.querySelector('#taskPlan').getAttribute('aria-describedby'), 'taskPlanSaveState');
  assert.ok(win.localStorage.getItem('rich-draft:task-plan:one'));
  await navigate('#/tasks'); await navigate('#/task/one'); assert.equal(doc.querySelector('#taskPlan').value, '{invalid');
  input('#taskPlan', JSON.stringify(validPlan)); await click('#planSave'); assert.equal(plan.state, 'draft');
  assert.equal(win.localStorage.getItem('rich-draft:task-plan:one'), null);
  assert.match(doc.querySelector('#taskPlanReview').textContent, /Read context.*Steps.*Read.*Expected outputs.*Summary/s);
  const mountedPlan = doc.querySelector('#taskPlan'), mountedDescription = doc.querySelector('#taskDescription');
  doc.querySelector('#planAdvanced').open = true;
  await click('#contextRefresh');
  assert.equal(doc.querySelector('#taskPlan'), mountedPlan); assert.equal(doc.querySelector('#taskDescription'), mountedDescription);
  assert.equal(doc.querySelector('#planAdvanced').open, true, 'polling does not reset disclosure');
  // 409 does not wipe text/undo or submit again without explicit rebase/save.
  planConflict = true; const changed = { ...validPlan, goal: 'Retained edit' }; input('#taskPlan', JSON.stringify(changed)); await click('#planSave');
  assert.equal(doc.querySelector('#planConflict').hidden, false); assert.equal(doc.querySelector('#taskPlan').value, JSON.stringify(changed));
  assert.equal(doc.querySelector('#planApprove').disabled, true); await click('#planKeep'); assert.equal(doc.querySelector('#planConflict').hidden, true);
  await click('#planSave'); assert.equal(plan.plan.plan.goal, 'Retained edit');
  // Approval waits for plan acknowledgement, including editing while save is pending.
  holdPlan = true;
  input('#taskPlan', JSON.stringify({ ...changed, outputs: ['new'] })); doc.querySelector('#planSave').click(); await flush();
  assert.ok(releasePlan); const approvalsBefore = count('/api/todos/one/plan/approve');
  input('#taskPlan', JSON.stringify({ ...changed, outputs: ['newer edit'] }));
  doc.querySelector('#planApprove').click(); await flush(); assert.equal(count('/api/todos/one/plan/approve'), approvalsBefore);
  releasePlan(); await wait(1000);
  assert.equal(plan.plan.plan.outputs[0], 'new', 'only the explicitly submitted generation was saved');
  assert.match(doc.querySelector('#taskPlanSaveState').textContent, /Unsaved/);
  await click('#planApprove');
  assert.equal(plan.plan.plan.outputs[0], 'newer edit'); assert.equal(plan.ready, true); assert.equal(doc.querySelector('#taskExecute').disabled, true); assert.equal(count('/api/todos/one/runs'), 0);
  failTodo = true; input('#taskDescription', 'Save failure retained'); await click('#planGenerate');
  assert.equal(count('/api/todos/one/plan/generate'), 0); assert.match(doc.querySelector('#taskError').textContent, /Task save failed/);
  await click('#taskSave');
  // Keyboard picker, safe rendering, conflict retention and explicitly acknowledged attachments.
  failSearch = true; await click('#taskAttach'); assert.match(doc.querySelector('#taskPicker [role=status]').textContent, /Search failed/);
  failSearch = false; input('#taskPicker input', 'Note'); await flush();
  doc.querySelector('#taskPicker input').dispatchEvent(new win.KeyboardEvent('keydown', { key: 'ArrowDown', bubbles: true }));
  assert.equal(doc.activeElement, doc.querySelector('.picker-results button'));
  attachmentConflict = true; doc.activeElement.click(); await flush(); assert.equal(doc.querySelector('#attachmentConflict').hidden, false);
  assert.ok(win.localStorage.getItem('task-attachments:one')); await click('#attachmentKeep');
  assert.equal(attachments.attachments.length, 1); assert.equal(win.localStorage.getItem('task-attachments:one'), null);
  assert.equal(doc.querySelector('#planApprove').disabled, true, 'attachment changes stale approval');
  await click('#taskAttach'); doc.querySelector('#taskPicker input').dispatchEvent(new win.KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
  assert.equal(doc.querySelector('#taskPicker').hidden, true); assert.equal(doc.activeElement.id, 'taskAttach');
  await click('#taskAttachments button'); assert.equal(attachments.attachments.length, 0);
  // Full chunk reads never show mixed snapshots and never render source HTML.
  staleChunk = true; await click('#taskResources button'); assert.equal(doc.querySelector('#taskResource pre').textContent, '');
  assert.match(doc.querySelector('#taskResource [role=status]').textContent, /mixed chunks discarded/);
  staleChunk = false; await click('#taskResources button'); assert.match(doc.querySelector('#taskResource pre').textContent, /first second <script>/);
  assert.equal(doc.querySelector('#taskResource script'), null);
  // Generation and feedback are durable; stale/error jobs are displayed honestly.
  input('#taskFeedback', 'Address missing evidence'); await click('#planGenerate');
  assert.equal(job.state, 'queued'); assert.equal(calls.find(call => call.url.endsWith('/plan/generate')).body.feedback, 'Address missing evidence');
  assert.equal(doc.querySelector('#planGenerate').disabled, true);
  job = { id: 'job-one', state: 'auth_needed', error: 'Snowflake sign-in required; no browser opened.' }; await wait(1600);
  assert.match(doc.querySelector('#taskPlanState').textContent, /auth_needed.*sign-in required/);
  assert.equal(count('/api/snowflake/signin'), 0);
  job = { state: 'idle' }; savedPlan(validPlan); await click('#contextRefresh'); await click('#planApprove');
  assert.equal(count('/api/task-execution/verify'), 0, 'verification never starts automatically');
  await click('#runtimeVerify'); assert.equal(count('/api/task-execution/verify'), 1);
  assert.equal(doc.querySelector('#taskExecute').disabled, true);
  assert.equal(doc.querySelector('#runtimeVerifyCancel').hidden, false);
  await click('#runtimeVerifyCancel'); await wait(1600);
  assert.match(doc.querySelector('#runtimeVerifyState').textContent, /cancelled/);
  // Verified runtime with interactive auth requires explicit per-run consent, never an automatic POST.
  availability = { available: true, runtime_ready: true, auth_requirements: { run_specific_consent_required: true }, expires_at: Date.now() / 1000 + 3600 }; await navigate('#/tasks'); await navigate('#/task/one');
  assert.equal(doc.querySelector('#taskFeedback').value, 'Address missing evidence'); assert.equal(doc.querySelector('#taskExecute').disabled, true);
  assert.equal(doc.querySelector('#runAllowLogin').checked, false);
  assert.match(doc.querySelector('#runAllowLogin').parentElement.textContent, /Allow browser sign-in for this run if needed/);
  await click('#taskExecute'); assert.equal(count('/api/todos/one/runs'), 0);
  await click('#runAllowLogin'); assert.equal(doc.querySelector('#taskExecute').disabled, false);
  await wait(1600); assert.equal(count('/api/todos/one/runs'), 0, 'selected consent and polling never execute automatically');
  await click('#taskExecute'); assert.equal(calls.find(call => call.url.endsWith('/runs') && call.method === 'POST').body.allow_login, true);
  assert.equal(doc.querySelector('#runAllowLogin').checked, false, 'consent cleared after explicit initial attempt'); assert.equal(run.state, 'requested'); assert.match(doc.querySelector('#runState').textContent, /requested/);
  run.state = 'awaiting_approval'; run.permissions = [{ id: 'permission-one', operation_hash: hash, state: 'pending', deadline: Date.now() / 1000 + 30, operation: { title: '<img onerror=bad>', scope: 'pinned local read only' } }];
  events = [{ sequence: 1, kind: 'progress', payload: { content: { text: '<script>bad</script>' } } }, { sequence: 2, kind: 'permission_requested', payload: { id: 'permission-one' } }];
  await wait(1600); assert.match(doc.querySelector('#runOutput').textContent, /<script>bad/); assert.equal(doc.querySelector('#runOutput script, #runPermissions img'), null);
  assert.equal(doc.querySelector('#runPermissions button').textContent, 'Deny');
  rejectPermission = true; doc.querySelectorAll('#runPermissions button')[1].click(); await flush();
  assert.equal(run.permissions[0].state, 'pending'); assert.match(doc.querySelector('#taskError').textContent, /Conflict/);
  doc.querySelectorAll('#runPermissions button')[1].click(); await flush(); assert.equal(run.permissions[0].state, 'approve_once');
  run.state = 'awaiting_approval'; run.permissions[0].state = 'pending'; await wait(1600);
  await click('#runPermissions button'); assert.equal(run.permissions[0].state, 'deny');
  await click('#runCancel'); assert.equal(run.state, 'cancelled'); assert.equal(items[0].done, false);
  assert.equal(doc.querySelector('#taskExecute').disabled, true, 'cancel requires new explicit consent');
  assert.equal(count('/api/todos/one/runs'), 1);
  assert.match(doc.querySelector('#runOutput').textContent, /no_replay/);
  run.outputs = [{ id: 'output-one', filename: 'synthetic.md', revision: 1, bytes: 35, content_hash: hash, provenance: { plan_revision: 1 } }];
  await navigate('#/tasks'); await navigate('#/task/one');
  assert.equal(doc.querySelector('#runDeliverables a').getAttribute('href'), '/api/todos/one/runs/run-one/outputs/output-one');
  assert.equal(doc.querySelector('#runDeliverables a').download, 'synthetic.md');
  assert.match(doc.querySelector('#resultSummary').textContent, /1 saved output receipt/);
  assert.match(doc.querySelector('#runDeliverables details pre').textContent, /content_hash/);
  assert.equal(doc.querySelector('#runDiagnostics').open, false);
  await click('#runDeliverables button'); assert.match(doc.querySelector('#draftRead').textContent, /<script>draft/);
  assert.equal(doc.querySelector('#draftRead script'), null);
  assert.equal(doc.querySelector('#runAllowLogin').checked, false, 'navigation/restoration never retain consent');
  availability = { available: true, expires_at: Date.now() / 1000 + 3600 }; await wait(1600);
  assert.equal(doc.querySelector('#taskExecute').disabled, false, 'noninteractive runtime does not require checkbox');
  await click('#taskExecute'); assert.equal(calls.filter(call => call.url.endsWith('/runs') && call.method === 'POST').at(-1).body.allow_login, false);
  run.state = 'cancelled'; await wait(1600);
  availability.expires_at = Date.now() / 1000 - 1; await wait(1600);
  assert.match(doc.querySelector('#executionReason').textContent, /expired/); assert.equal(doc.querySelector('#taskExecute').disabled, true);
  // Run restored on navigation; blocked receipts are not fake success.
  run.state = 'blocked_policy'; run.error = reason; availability = { available: false, reason };
  await navigate('#/tasks'); await navigate('#/task/one'); assert.match(doc.querySelector('#runState').textContent, /blocked_policy/);
  assert.equal(doc.querySelector('#taskExecute').disabled, true);
  await click('#planDiscard'); assert.equal(plan.plan, null);
  // Real navigation retains tracked plan drafts; old delayed responses cannot clobber a reopened owner.
  for (const outcome of ['success', '409', 'error']) {
    holdPlan = true; latePlanOutcome = outcome === 'success' ? null : outcome;
    input('#taskPlan', JSON.stringify({ ...validPlan, goal: 'Old ' + outcome }));
    doc.querySelector('#planSave').click(); await flush(); assert.ok(releasePlan);
    assert.equal(win.MNEditor.pending(), true);
    await navigate('#/tasks'); assert.equal(doc.querySelector('.task-workspace'), null);
    await navigate('#/task/one');
    const newer = JSON.stringify({ ...validPlan, goal: 'Reopened ' + outcome }); input('#taskPlan', newer);
    const retained = win.localStorage.getItem('rich-draft:task-plan:one');
    releasePlan(); await wait(1000);
    assert.equal(doc.querySelector('#taskPlan').value, newer);
    assert.equal(win.localStorage.getItem('rich-draft:task-plan:one'), retained);
    assert.equal(win.MNEditor.pending(), true);
    await click('#contextRefresh'); await click('#planReload');
    assert.equal(win.MNEditor.pending(), false);
  }
  // An obsolete route request cannot replace the next page; no polling after disposal.
  await navigate('#/tasks'); holdDetail = true; win.location.hash = '#/task/one'; await wait(); assert.ok(releaseDetail);
  await navigate('#/tasks'); releaseDetail(); await flush(); assert.equal(doc.querySelector('.task-workspace'), null);
  const pollCount = calls.filter(call => call.url.includes('/runs/run-one')).length; await wait(1600);
  assert.equal(calls.filter(call => call.url.includes('/runs/run-one')).length, pollCount);
  assert.deepEqual(alerts, []);
  console.log('PASS actual task routing; full-array in-flight save barrier; immutable origins/evidence; picker/backlinks; resource chunks/conflicts; retained JSON drafts, save/approve/discard/replan; auth/stale status; blocked execution; available-runtime output, permissions, cancel, restoration; safe render and disposed polling');
  win.close();
})().catch(error => { console.error(error); win.close(); process.exitCode = 1; });
