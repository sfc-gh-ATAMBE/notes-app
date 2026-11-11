// Local graph only. Evidence text uses textContent; SVG uses built-in DOM APIs.
const knowledgeUI = { data: null, epoch: 0, page: 0, timer: null, focus: null, trail: [], trailStates: [], explorerRequest: 0 };
function graphElement(tag, text = '', className = '') {
  const element = document.createElement(tag); element.textContent = text;
  if (className) element.className = className;
  return element;
}
function graphLink(url, label) {
  const link = graphElement('a', label);
  if (/^#\/(?:m|p|w|task|resource|client|concept|person)\/[A-Za-z0-9_-]+(?:\?(?:block=[A-Za-z0-9-]+|component=(?:summary|transcript)&source=(?:local|zoom|zoom_native|live)))?$|^#\/(?:tasks|graph)$/.test(url || '') || /^#\/ref\/[A-Za-z0-9_:-]+$/.test(url || '')) link.href = url;
  else {
    try { const parsed = new URL(url); if (['https:', 'http:'].includes(parsed.protocol) && !parsed.username && !parsed.password) { link.href = parsed.href; link.rel = 'noreferrer noopener'; link.target = '_blank'; } } catch { /* no unsafe link */ }
  }
  return link;
}
async function knowledgeGraph() {
  clearTimeout(knowledgeUI.timer); disposeEditors(); workspaceUI.scope = null;
  const epoch = ++knowledgeUI.epoch;
  const data = await api('/api/knowledge');
  if (epoch !== knowledgeUI.epoch || location.hash !== '#/graph') return;
  knowledgeUI.data = data; view.dataset.tab = 'knowledge';
  document.querySelectorAll('#tabs a').forEach(anchor => anchor.classList.toggle('active', anchor.dataset.tab === 'graph'));
  view.innerHTML = `<section class="card knowledge"><div class="row"><h2>Connection explorer</h2><button id="graphRefresh">Refresh</button></div>
    <p class="muted">Explore one local entity and its connections. Incoming links retain their original meaning. Manual assertions are not independently verified; pending and outdated evidence are not facts.</p>
    <div class="actions"><button id="addResource">Add resource</button><button id="addClient">Add client</button><button id="addConcept">Add concept</button><button id="linkNodes">Link nodes</button><button id="graphSignin">Sign in to Snowflake</button></div>
    <p id="graphHealth" class="muted" role="status"></p><details><summary>Analysis queue</summary><div id="graphQueue"></div></details>
    <div id="graphForm"></div>
    <div class="graph-focus-picker"><label>Focus on <input id="graphFocusSearch" list="graphFocusOptions" placeholder="Type a workstream, person, customer, resource…"></label><datalist id="graphFocusOptions"></datalist></div>
    <div id="graphView"></div>
    <details class="graph-inventory" id="graphAdvanced"><summary>Lists, filters and review</summary>
    <div class="graph-filters"><label>Node type <select id="graphType"><option value="">All types</option></select></label><label>Relationship <select id="graphRelation"><option value="">All relationships</option></select></label><label>Provenance <select id="graphProvenance"><option value="">All provenance</option></select></label><label><input id="graphArchived" type="checkbox"> Include archived nodes</label></div>
    <div class="graph-filters"><label>Search <input id="graphSearch" type="search" placeholder="Person, action or evidence"></label>
    <label>Person <select id="graphPerson"><option value="">All people</option></select></label>
    <label>Workstream <select id="graphStream"><option value="">All workstreams</option></select></label>
    <label>Review <select id="graphDecision"><option value="">All claims</option><option value="pending">Needs review</option><option value="accepted">Accepted</option><option value="outdated">Outdated evidence</option><option value="rejected">Dismissed</option></select></label></div>
    <div id="graphVisual" class="connection-explorer"></div><p id="graphCount" class="muted" role="status" aria-live="polite"></p><details class="graph-inventory"><summary>All entities and relationships - exhaustive lists</summary><div id="graphNodes"></div><div id="graphEdges"></div></details>
    <details class="graph-inventory"><summary>Responsibility evidence and review</summary><div class="graph-table-wrap"><table class="graph-table"><thead><tr><th>Person</th><th>Responsibility</th><th>Workstream</th><th>Evidence</th><th>Review</th></tr></thead><tbody id="graphClaims"></tbody></table></div></details>
    <h2>Category suggestions</h2><div id="graphAssignments"></div>
    <details><summary>People and identity evidence</summary><div id="graphPeople"></div></details>
    <details><summary>Invited participants and requesters (not owners)</summary><div id="graphParticipants"></div></details>
    <div id="graphCorrection"></div></details></section>`;
  const pending = data.jobs.filter(job => job.state !== 'ready');
  const waiting = pending.some(job => job.state === 'waiting_signin');
  document.getElementById('graphHealth').textContent = waiting || !data.signed_in
    ? `${pending.length} queued analyses. Waiting for existing Snowflake sign-in; use the Sign in control in meeting Background. No background login.`
    : pending.some(job => job.state === 'error') ? `${pending.length} queued analyses; an analysis failed and will retry. Sources remain unchanged.`
      : pending.length ? `${pending.length} analyses queued. Refresh to see results.` : 'Local evidence is current. Analysis uses bounded finished notes and summaries, not raw transcripts.';
  const personSelect = document.getElementById('graphPerson'), streamSelect = document.getElementById('graphStream');
  for (const person of data.people) { const option = graphElement('option', person.name); option.value = person.id; personSelect.append(option); }
  for (const stream of data.workstreams) { const option = graphElement('option', stream.name); option.value = stream.id; streamSelect.append(option); }
  for (const id of ['graphSearch', 'graphPerson', 'graphStream', 'graphDecision']) document.getElementById(id).oninput = renderKnowledge;
  document.getElementById('graphRefresh').onclick = () => knowledgeGraph().catch(alertErr);
  for (const [id, values] of [['graphType', [...new Set((data.nodes || []).map(node => node.kind))]], ['graphRelation', [...new Set((data.edges || []).map(edge => edge.relation))]], ['graphProvenance', [...new Set((data.edges || []).map(edge => edge.provenance))]]]) {
    const select = document.getElementById(id);
    for (const value of values.sort()) { const option = graphElement('option', graphWords(value)); option.value = value; select.append(option); }
  }
  for (const id of ['graphType', 'graphRelation', 'graphProvenance', 'graphArchived']) document.getElementById(id).onchange = () => { knowledgeUI.page = 0; renderKnowledge(); };
  document.getElementById('addResource').onclick = () => graphRecordForm('resource');
  document.getElementById('addClient').onclick = () => graphRecordForm('client');
  document.getElementById('addConcept').onclick = () => graphRecordForm('concept');
  document.getElementById('linkNodes').onclick = () => graphEdgeForm();
  document.getElementById('graphSignin').onclick = () => startSignin('snowflake');
  for (const id of ['graphSearch', 'graphPerson', 'graphStream', 'graphDecision']) document.getElementById(id).oninput = () => {
    knowledgeUI.page = 0;
    const value = document.getElementById(id).value;
    if (value && ['graphPerson', 'graphStream'].includes(id)) {
      const ref = (id === 'graphPerson' ? 'person:' : 'workstream:') + value;
      knowledgeUI.view?.focus(ref); exploreConnection(ref);
    }
    else renderKnowledge();
  };
  renderKnowledge();
  mountGraphView(data);
  if (data.nodes) pollGraphHealth(epoch);
}
function graphDefaultFocus(data) {
  const live = (data.nodes || []).filter(node => !node.archived);
  return (live.find(node => node.kind === 'workstream' && node.ref !== 'workstream:other') || live.find(node => node.kind === 'workstream') || live[0])?.ref;
}
function mountGraphView(data, focus = null) {
  const host = document.getElementById('graphView');
  if (!host || !window.MNGraphView || !data.nodes) return;
  knowledgeUI.view = window.MNGraphView.mount(host, data, focus || knowledgeUI.focus || graphDefaultFocus(data),
    { open: graphNodeUrl, onFocus: ref => { knowledgeUI.focus = ref; } });
  const options = document.getElementById('graphFocusOptions'), input = document.getElementById('graphFocusSearch');
  const byLabel = new Map();
  for (const node of data.nodes.filter(node => !node.archived && !['transcript', 'summary'].includes(node.kind))) {
    const label = `${node.title} (${graphWords(node.kind)})`;
    if (byLabel.has(label)) continue;
    byLabel.set(label, node.ref); const option = document.createElement('option'); option.value = label; options.append(option);
  }
  input.onchange = () => { const ref = byLabel.get(input.value); if (ref) { knowledgeUI.view.focus(ref); input.value = ''; } };
}
function renderKnowledge() {
  const data = knowledgeUI.data; if (!data || !document.getElementById('graphClaims')) return;
  const query = document.getElementById('graphSearch').value.toLowerCase();
  const personId = document.getElementById('graphPerson').value, streamId = document.getElementById('graphStream').value;
  const decision = document.getElementById('graphDecision').value;
  const personName = id => data.people.find(person => person.id === id)?.name || 'Unresolved';
  const streamName = id => data.workstreams.find(stream => stream.id === id)?.name || 'Unassigned';
  const claims = data.claims.filter(claim => (!personId || claim.person_id === personId) && (!streamId || claim.workstream_id === streamId)
    && (!decision ? claim.decision !== 'rejected' : decision === 'outdated' ? claim.outdated : claim.decision === decision) && `${personName(claim.person_id)} ${claim.description} ${claim.quote} ${streamName(claim.workstream_id)}`.toLowerCase().includes(query));
  const body = document.getElementById('graphClaims'); body.replaceChildren();
  for (const claim of claims) {
    const row = graphElement('tr');
    row.append(graphElement('td', personName(claim.person_id)), graphElement('td', `${claim.description}\n${claim.relation}`), graphElement('td', streamName(claim.workstream_id)));
    const evidence = graphElement('td');
    evidence.append(graphLink(claim.source_url, claim.source_id), graphElement('p', claim.quote), graphElement('small', `${claim.source_date} · ${claim.kind} · ${Math.round(claim.confidence * 100)}% confidence${claim.outdated ? ' · Outdated evidence' : ''}`));
    const controls = graphElement('td', claim.decision); controls.append(graphReviewButtons('claims', claim));
    row.append(evidence, controls); body.append(row);
  }
  document.getElementById('graphCount').textContent = `${claims.length} claims shown; graph displays up to 24 relationships. Dashed edges need review. No claims are hidden from the searchable table.`;
  if (data.nodes) renderTypedGraph(data); else drawKnowledge(claims.filter(claim => claim.decision !== 'rejected').slice(0, 24), data);
  const assignments = document.getElementById('graphAssignments'); assignments.replaceChildren();
  for (const item of data.assignments.filter(item => item.decision !== 'rejected' && (!streamId || item.workstream_id === streamId) && `${item.entity_id} ${item.quote} ${streamName(item.workstream_id)}`.toLowerCase().includes(query))) {
    const card = graphElement('article', '', 'graph-suggestion');
    card.append(graphElement('strong', `${item.entity_id} → ${streamName(item.workstream_id)}`), graphElement('p', item.quote),
      graphLink(item.source_url, item.source_id), graphElement('p', `${item.source_date} · ${Math.round(item.confidence * 100)}% · ${item.decision}${item.outdated ? ' · Outdated evidence' : ''}`, 'muted'), graphReviewButtons('assignments', item));
    assignments.append(card);
  }
  if (!assignments.children.length) assignments.append(graphElement('p', 'No category suggestions for these filters.', 'muted'));
  const peopleBox = document.getElementById('graphPeople'); peopleBox.replaceChildren();
  for (const person of data.people.filter(person => (!personId || person.id === personId) && `${person.name} ${person.aliases.join(' ')} ${person.identifiers.map(item => item.value).join(' ')}`.toLowerCase().includes(query))) {
    const card = graphElement('article', '', 'graph-suggestion');
    card.append(graphElement('strong', person.name + (person.unresolved ? ' (unresolved)' : '')),
      graphElement('p', person.identifiers.map(item => `${item.kind}: ${item.value}${item.realm ? ' / ' + item.realm : ''} (${item.verified ? 'connector' : 'manual claim'})`).join('\n') || 'No verified identifier'),
      graphElement('p', `Aliases: ${person.aliases.join(', ') || 'none'}\nProvenance: ${person.provenance.join(', ')}`, 'muted'));
    const edit = graphElement('button', 'Correct identity'); edit.onclick = () => correctGraphPerson(person); card.append(edit); peopleBox.append(card);
  }
  const participants = document.getElementById('graphParticipants'); participants.replaceChildren();
  for (const item of data.participants.filter(item => !personId || item.person_id === personId)) participants.append(graphElement('p', `${personName(item.person_id)} · ${item.role} · ${item.date} · ${item.source_id} · ${item.quote}`));
}
function graphReviewButtons(kind, item) {
  const controls = graphElement('div', '', 'graph-review');
  const review = async (decision, fields = {}) => {
    try { await api(`/api/knowledge/${kind}/${encodeURIComponent(item.id)}/review`, { method: 'POST', body: { base_revision: item.revision, decision, fields } }); await knowledgeGraph(); }
    catch (error) { alertErr(error); }
  };
  if (item.decision === 'pending' || kind === 'claims' && item.decision === 'accepted') {
    const approve = graphElement('button', 'Approve'); approve.disabled = item.outdated; approve.onclick = () => review('accepted'); controls.append(approve);
  }
  if (item.decision !== 'rejected') { const dismiss = graphElement('button', 'Dismiss'); dismiss.onclick = () => review('rejected'); controls.append(dismiss); }
  if (kind === 'claims') {
    const correct = graphElement('button', 'Correct'); correct.disabled = item.outdated;
    correct.onclick = () => {
      const box = document.getElementById('graphCorrection'); box.replaceChildren();
      const form = graphElement('form', '', 'graph-suggestion'); form.append(graphElement('h3', 'Manual responsibility correction'));
      const description = graphElement('input'); description.className = 'text'; description.value = item.description; description.maxLength = 500; description.required = true; description.setAttribute('aria-label', 'Responsibility');
      const person = graphElement('select'); person.setAttribute('aria-label', 'Responsible person');
      for (const candidate of knowledgeUI.data.people) { const option = graphElement('option', candidate.name); option.value = candidate.id; option.selected = item.person_id === candidate.id; person.append(option); }
      const stream = graphElement('select'); stream.setAttribute('aria-label', 'Workstream');
      for (const candidate of knowledgeUI.data.workstreams) { const option = graphElement('option', candidate.name); option.value = candidate.id; option.selected = item.workstream_id === candidate.id; stream.append(option); }
      const save = graphElement('button', 'Save manual correction'); save.type = 'submit'; form.append(description, person, stream, save);
      form.onsubmit = event => { event.preventDefault(); review('accepted', { description: description.value, person_id: person.value, workstream_id: stream.value }); };
      box.append(form); description.focus();
    }; controls.append(correct);
  }
  return controls;
}
function correctGraphPerson(person) {
  const box = document.getElementById('graphCorrection'); box.replaceChildren();
  const form = graphElement('form', '', 'graph-suggestion'); form.append(graphElement('h3', 'Correct identity'), graphElement('p', 'Added identifiers are labeled manual claims, not connector-verified. Existing identifiers are preserved.'));
  const input = (label, value = '') => { const wrap = graphElement('label', label); const field = graphElement('input'); field.className = 'text'; field.value = value; wrap.append(field); form.append(wrap); return field; };
  const name = input('Name', person.name), aliases = input('Aliases (comma separated)', person.aliases.join(', '));
  const email = input('Attach email (optional)'), realm = input('Slack workspace ID (optional)'), user = input('Slack user ID (optional)');
  const save = graphElement('button', 'Save correction'); save.type = 'submit'; form.append(save);
  form.onsubmit = async event => {
    event.preventDefault(); const identifiers = [];
    if (email.value.trim()) identifiers.push({ kind: 'email', realm: '', value: email.value.trim() });
    if (user.value.trim() || realm.value.trim()) identifiers.push({ kind: 'slack', realm: realm.value.trim(), value: user.value.trim() });
    try { await api(`/api/knowledge/people/${encodeURIComponent(person.id)}`, { method: 'PUT', body: { base_revision: person.revision, name: name.value, aliases: aliases.value.split(',').map(value => value.trim()).filter(Boolean), identifiers } }); await knowledgeGraph(); }
    catch (error) { alertErr(error); }
  };
  box.append(form); name.focus();
}
function drawKnowledge(claims, data) {
  const box = document.getElementById('graphVisual'); box.replaceChildren();
  if (!claims.length) { box.append(graphElement('p', 'No responsibility evidence yet. Finished notes and summaries are analyzed by the existing worker.', 'muted')); return; }
  const namespace = 'http://www.w3.org/2000/svg';
  const svg = document.createElementNS(namespace, 'svg'); svg.setAttribute('viewBox', `0 0 1000 ${Math.max(180, claims.length * 52 + 30)}`); svg.setAttribute('role', 'img'); svg.setAttribute('aria-label', 'People linked to responsibility, task or note, and workstream');
  const node = (x, y, label) => {
    const circle = document.createElementNS(namespace, 'circle'); circle.setAttribute('cx', x); circle.setAttribute('cy', y); circle.setAttribute('r', 5); svg.append(circle);
    const text = document.createElementNS(namespace, 'text'); text.setAttribute('x', x + 12); text.setAttribute('y', y + 4); text.textContent = label.length > 32 ? label.slice(0, 29) + '...' : label; const title = document.createElementNS(namespace, 'title'); title.textContent = label; text.append(title); svg.append(text);
  };
  for (const [index, claim] of claims.entries()) {
    const y = 30 + index * 52;
    for (const [start, end, label] of [[20, 340, claim.relation], [340, 690, 'contributes']]) {
      const line = document.createElementNS(namespace, 'line'); line.setAttribute('x1', start); line.setAttribute('x2', end); line.setAttribute('y1', y); line.setAttribute('y2', y); if (claim.decision !== 'accepted' || claim.outdated) line.setAttribute('stroke-dasharray', '4 4'); const title = document.createElementNS(namespace, 'title'); title.textContent = `${label}: ${claim.quote}`; line.append(title); svg.append(line);
    }
    node(20, y, data.people.find(person => person.id === claim.person_id)?.name || 'Unresolved');
    node(340, y, `${claim.entity_id.startsWith('todo:') ? 'Task' : claim.entity_id.startsWith('page:') ? 'Note' : 'Meeting'}: ${claim.description}`);
    node(690, y, data.workstreams.find(stream => stream.id === claim.workstream_id)?.name || 'Unassigned');
  }
  box.append(svg);
}

const graphWords = value => String(value || '').replaceAll('_', ' ');
const graphCollections = { resource: 'resources', client: 'clients', concept: 'concepts', edge: 'edges' };
function graphButton(label, action) {
  const button = graphElement('button', label); button.type = 'button'; button.onclick = action; return button;
}
function graphNodeUrl(node) {
  if (['resource', 'client', 'concept', 'person'].includes(node.kind)) return '#/' + node.kind + '/' + node.ref.split(':')[1];
  if (node.kind === 'todo') return '#/task/' + node.ref.split(':')[1];
  return node.navigation_url || '#/graph';
}
function graphNodeLink(node) { return graphLink(graphNodeUrl(node), node.title + ' (' + graphWords(node.kind) + ')'); }
function graphPaged(box, items, render, size = 40) {
  box.replaceChildren(); let page = 0;
  const content = graphElement('div'), controls = graphElement('div', '', 'actions'), status = graphElement('span', '', 'muted');
  const draw = () => {
    content.replaceChildren(); for (const item of items.slice(page * size, (page + 1) * size)) content.append(render(item));
    status.textContent = items.length ? `${page * size + 1}-${Math.min(items.length, (page + 1) * size)} of ${items.length}` : 'No matches';
    previous.disabled = page === 0; next.disabled = (page + 1) * size >= items.length;
  };
  const previous = graphButton('Previous', () => { page--; draw(); }), next = graphButton('Next', () => { page++; draw(); });
  controls.append(previous, status, next); box.append(content, controls); draw();
}
function renderTypedGraph(data) {
  const query = document.getElementById('graphSearch').value.toLowerCase(), type = document.getElementById('graphType').value;
  const relation = document.getElementById('graphRelation').value, provenance = document.getElementById('graphProvenance').value;
  const archived = document.getElementById('graphArchived').checked, person = document.getElementById('graphPerson').value, stream = document.getElementById('graphStream').value;
  const decision = document.getElementById('graphDecision').value;
  const all = new Map(data.nodes.map(node => [node.id || node.requested_ref || node.ref, node]));
  const title = ref => all.get(ref)?.title || 'Unavailable reference';
  let edges = data.edges.filter(edge => !edge.archived && (!relation || edge.relation === relation) && (!provenance || edge.provenance === provenance)
    && (!decision ? edge.decision !== 'rejected' : decision === 'outdated' ? edge.outdated : edge.decision === decision) && (!person || [edge.source_ref, edge.target_ref].includes('person:' + person))
    && (!stream || [edge.source_ref, edge.target_ref].includes('workstream:' + stream))
    && (archived || !all.get(edge.source_ref)?.archived && !all.get(edge.target_ref)?.archived)
    && (!type || all.get(edge.source_ref)?.kind === type || all.get(edge.target_ref)?.kind === type)
    && `${title(edge.source_ref)} ${title(edge.target_ref)} ${edge.relation} ${edge.provenance} ${edge.description || ''} ${edge.evidence_locator || ''}`.toLowerCase().includes(query));
  const connected = new Set(edges.flatMap(edge => [edge.source_ref, edge.target_ref]));
  const nodes = [...all.values()].filter(node => (archived || !node.archived) && (!type || node.kind === type)
    && ((!relation && !provenance && !person && !stream && !decision) || connected.has(node.ref))
    && (`${node.title} ${node.kind} ${node.metadata?.description || ''}`.toLowerCase().includes(query) || connected.has(node.ref) && !!query));
  const nodeBox = document.getElementById('graphNodes'), edgeBox = document.getElementById('graphEdges');
  graphPaged(nodeBox, nodes, node => { const row = graphElement('article', '', 'workspace-entry'); row.append(graphNodeLink(node), graphElement('small', `${node.availability}${node.archived ? ' / archived' : ''} / ${node.provenance || 'existing local authority'}`, 'muted')); row.append(graphButton('Explore', () => exploreConnection(node.ref)), graphButton('Details', () => graphNodeDetail(node.ref))); return row; });
  graphPaged(edgeBox, edges, edge => graphEdgeRow(edge, all));
  document.getElementById('graphCount').textContent = `${nodes.length} entities / ${edges.length} relationships match the exhaustive lists. Explore a focused neighborhood above. Manual assertions are not independently verified.`;
  renderConnectionExplorer(data).catch(error => {
    const status = document.getElementById('graphCount');
    if (status) status.textContent = 'Connections unavailable. Refresh to retry. ' + (error.status === 409 ? 'The graph changed; restart exploration.' : '');
  });
}
const connectionGroups = { person: 'People', client: 'Clients', workstream: 'Workstreams', meeting: 'Meetings', concept: 'Concepts', resource: 'Resources', todo: 'Tasks', page: 'Notes', document: 'Documents', summary: 'Summaries', transcript: 'Transcripts', slack: 'Slack sources' };
const connectionFilterIds = ['graphSearch', 'graphType', 'graphRelation', 'graphProvenance', 'graphDecision', 'graphArchived', 'graphPerson', 'graphStream'];
function connectionFilterState() {
  return Object.fromEntries(connectionFilterIds.map(id => {
    const field = document.getElementById(id); return [id, field.type === 'checkbox' ? field.checked : field.value];
  }));
}
function exploreConnection(ref, restore = null) {
  if (!ref) return;
  const current = knowledgeUI.trail.length - 1;
  if (current >= 0) knowledgeUI.trailStates[current] = connectionFilterState();
  if (restore !== null) {
    const state = knowledgeUI.trailStates[restore];
    if (state) for (const [id, value] of Object.entries(state)) {
      const field = document.getElementById(id); if (field.type === 'checkbox') field.checked = value; else field.value = value;
    }
    knowledgeUI.trail = knowledgeUI.trail.slice(0, restore + 1);
    knowledgeUI.trailStates = knowledgeUI.trailStates.slice(0, restore + 1);
  } else if (knowledgeUI.focus !== ref) {
    knowledgeUI.trail.push(ref); knowledgeUI.trailStates.push(connectionFilterState());
  }
  knowledgeUI.focus = ref;
  renderKnowledge();
  document.querySelector('.connection-focus button')?.focus();
}
async function renderConnectionExplorer(data) {
  const box = document.getElementById('graphVisual'); if (!box) return;
  const eligible = data.nodes.filter(node => !node.archived && node.availability !== 'missing');
  if (!data.nodes.some(node => node.ref === knowledgeUI.focus)) {
    knowledgeUI.focus = eligible.find(node => node.kind === 'workstream')?.ref || eligible[0]?.ref;
    knowledgeUI.trail = knowledgeUI.focus ? [knowledgeUI.focus] : [];
    knowledgeUI.trailStates = knowledgeUI.focus ? [connectionFilterState()] : [];
  }
  const request = ++knowledgeUI.explorerRequest;
  box.replaceChildren();
  if (!knowledgeUI.focus) { box.append(graphElement('p', 'No local entities yet. Add a client, concept or resource above.')); return; }
  const focus = data.nodes.find(node => node.ref === knowledgeUI.focus);
  const nav = graphElement('nav', '', 'connection-trail'); nav.setAttribute('aria-label', 'Exploration history');
  const back = graphButton('Back', () => exploreConnection(knowledgeUI.trail.at(-2), knowledgeUI.trail.length - 2)); back.disabled = knowledgeUI.trail.length < 2; nav.append(back);
  knowledgeUI.trail.forEach((ref, index) => {
    const button = graphButton(data.nodes.find(node => node.ref === ref)?.title || ref, () => exploreConnection(ref, index));
    if (index === knowledgeUI.trail.length - 1) button.setAttribute('aria-current', 'location');
    nav.append(button);
  });
  const layout = graphElement('div', '', 'connection-layout'), canvas = graphElement('section', '', 'connection-canvas');
  canvas.setAttribute('aria-label', 'Focused neighborhood');
  const center = graphElement('div', '', 'connection-focus');
  center.append(graphElement('small', connectionGroups[focus.kind] || graphWords(focus.kind), 'connection-eyebrow'), graphElement('h2', focus.title),
    graphElement('p', focus.metadata?.description || focus.coverage || 'Current local entity', 'muted'), graphButton('Inspect focus', () => inspect(focus)));
  const groups = graphElement('div', '', 'connection-groups'), inspector = graphElement('aside', '', 'connection-inspector');
  inspector.tabIndex = -1; inspector.setAttribute('aria-label', 'Connection inspector');
  const status = graphElement('p', 'Loading local relationships...', 'muted'); status.setAttribute('role', 'status'); status.setAttribute('aria-live', 'polite');
  const more = graphButton('More connections', () => load(true)); more.hidden = true;
  canvas.append(center, status, groups, more); layout.append(canvas, inspector); box.append(nav, layout);
  let pageNodes = new Map(data.nodes.map(node => [node.id || node.requested_ref || node.ref, node])), edges = [], cursor = null, loading = false;
  function inspect(node, edge = null, moveFocus = true) {
    inspector.replaceChildren(graphElement('small', connectionGroups[node.kind] || graphWords(node.kind), 'connection-eyebrow'),
      graphElement('h2', node.title), graphElement('p', `${node.availability}${node.archived ? ' / archived' : ''}`, 'muted'));
    inspector.append(graphElement('p', node.metadata?.description || node.coverage || 'Current local authority.'));
    if (edge) {
      inspector.append(graphElement('h3', 'Original relationship'), graphElement('p',
        `${pageNodes.get(edge.source_ref)?.title || edge.source_ref} → ${graphWords(edge.relation)} → ${pageNodes.get(edge.target_ref)?.title || edge.target_ref}`),
        graphElement('p', `${graphWords(edge.provenance)} / ${edge.review_state}${edge.decision ? ' / review: ' + edge.decision : ''}`, 'connection-state ' + edge.review_state));
      inspector.append(graphElement('p', ['manual', 'manual_claim'].includes(edge.provenance) ? 'Manual assertion, not independently verified.' :
        ['pending', 'outdated', 'rejected'].includes(edge.review_state) ? 'Unconfirmed or stale evidence. Do not treat this connection as fact.' : 'Recorded local relationship; not proof of ownership.', 'muted'));
      if (edge.confidence !== null && edge.confidence !== undefined) inspector.append(graphElement('p', `${Math.round(edge.confidence * 100)}% model confidence - not verification.`, 'muted'));
      const evidence = edge.evidence || {};
      inspector.append(graphElement('p', evidence.quote || edge.description || 'No evidence excerpt recorded.', 'connection-evidence'));
      if (evidence.locator || evidence.date) inspector.append(graphElement('p', [evidence.date, evidence.locator].filter(Boolean).join(' / '), 'muted'));
      if (evidence.ref) inspector.append(graphLink('#/ref/' + evidence.ref, 'Open evidence'));
      const identity = graphElement('details'); identity.append(graphElement('summary', 'Identity and revisions'), graphElement('p',
        `${edge.id}\nSource revision: ${edge.source_revision ?? 'not available'}\nTarget revision: ${edge.target_revision ?? 'not available'}\nEdge revision: ${edge.revision ?? 'derived'}\n${edge.relationship_hash || ''}`, 'connection-id')); inspector.append(identity);
      if (edge.provenance === 'manual') inspector.append(graphButton('Edit link', () => graphEdgeForm({}, edge)));
      const claim = edge.id.startsWith('claim:') ? data.claims.find(item => 'claim:' + item.id === edge.id) : null;
      const assignment = edge.id.startsWith('assignment:') ? data.assignments.find(item => 'assignment:' + item.id === edge.id) : null;
      if (claim || assignment) inspector.append(graphReviewButtons(claim ? 'claims' : 'assignments', claim || assignment));
    }
    const explore = graphButton('Explore ' + node.title, () => exploreConnection(node.ref)); explore.className = 'connection-primary'; explore.disabled = node.ref === knowledgeUI.focus;
    inspector.append(explore, graphButton('Open details / edit', () => graphNodeDetail(node.ref)), graphNodeLink(node));
    inspector.append(graphButton('Link this entity', () => graphEdgeForm({ source_ref: node.ref })));
    inspector.onkeydown = event => { if (event.key === 'Escape') { center.querySelector('button').focus(); event.stopPropagation(); } };
    if (moveFocus) inspector.focus();
  }
  function draw() {
    groups.replaceChildren();
    const buckets = new Map();
    for (const edge of edges) {
      const ref = edge.direction === 'outgoing' || edge.direction === 'self' ? edge.target_ref : edge.source_ref, node = pageNodes.get(ref);
      if (!node) continue;
      const heading = connectionGroups[node.kind] || graphWords(node.kind);
      if (!buckets.has(heading)) buckets.set(heading, new Map());
      const bucket = buckets.get(heading); if (!bucket.has(ref)) bucket.set(ref, { node, edges: [] }); bucket.get(ref).edges.push(edge);
    }
    for (const heading of [...new Set(Object.values(connectionGroups))]) {
      const bucket = buckets.get(heading); if (!bucket) continue;
      const group = graphElement('section', '', 'connection-group'); group.append(graphElement('h3', `${heading} / ${bucket.size}`));
      for (const { node, edges: links } of bucket.values()) {
        const card = graphElement('article', '', 'connection-neighbor'); card.append(graphElement('strong', node.title));
        for (const edge of links) {
          const button = graphButton('', () => inspect(node, edge)); button.className = 'connection-link ' + edge.review_state;
          button.append(graphElement('span', `${edge.direction === 'self' ? 'Self' : edge.direction === 'incoming' ? 'Incoming' : 'Outgoing'} · ${graphWords(edge.relation)}${edge.role ? ' (' + graphWords(edge.role) + ')' : ''}`),
            graphElement('small', `${graphWords(edge.provenance)} / ${edge.review_state}`)); button.setAttribute('aria-label', `${node.title}: ${button.textContent}`); card.append(button);
        }
        group.append(card);
      }
      groups.append(group);
    }
  }
  async function load(append = false) {
    if (loading) return; loading = true; more.disabled = true;
    const params = new URLSearchParams({ focus: focus.ref, audience: 'ui', limit: '40',
      query: document.getElementById('graphSearch').value, node_type: document.getElementById('graphType').value,
      relation: document.getElementById('graphRelation').value, provenance: document.getElementById('graphProvenance').value,
      review: document.getElementById('graphDecision').value,
      include_archived: String(document.getElementById('graphArchived').checked),
      include_rejected: String(document.getElementById('graphDecision').value === 'rejected') });
    if (append && cursor) params.set('cursor', cursor);
    if (!append) { edges = []; cursor = null; }
    more.textContent = 'More connections';
    try {
      const result = await api('/api/knowledge/relationships?' + params);
      if (request !== knowledgeUI.explorerRequest || !box.isConnected || !groups.isConnected || location.hash !== '#/graph') return;
      for (const node of result.nodes) pageNodes.set(node.id || node.ref, node);
      edges = append ? [...edges, ...result.edges] : result.edges; cursor = result.next_cursor;
      draw(); more.hidden = !result.has_more;
      status.textContent = `${edges.length} of ${result.total} matching relationships loaded. ${result.has_more ? 'More connections available.' : 'Neighborhood enumeration complete.'} Original direction retained.`;
      if (!edges.length) groups.append(graphElement('p', 'No connections match these filters. Try another entity in the exhaustive list below.', 'muted'));
    } catch (error) {
      if (request !== knowledgeUI.explorerRequest || !groups.isConnected) return;
      status.textContent = error.status === 409 ? 'The graph changed. Refresh to restart this neighborhood; no pages were mixed.' : 'Connections unavailable. Retry without changing local data.';
      more.textContent = 'Retry connections'; more.hidden = false;
      if (error.status === 409) { cursor = null; edges = []; groups.replaceChildren(); }
    } finally { loading = false; more.disabled = false; }
  }
  inspect(focus, null, false); await load();
}
function graphEdgeRow(edge, nodes, formHost) {
  const row = graphElement('article', '', 'workspace-entry');
  const source = nodes.get(edge.source_ref), target = nodes.get(edge.target_ref);
  row.append(source ? graphNodeLink(source) : graphElement('span', 'Unavailable source'), graphElement('strong', graphWords(edge.relation)), target ? graphNodeLink(target) : graphElement('span', 'Unavailable target'));
  row.append(graphElement('small', `${graphWords(edge.provenance)}${edge.decision ? ' / ' + edge.decision : ''}${edge.outdated ? ' / outdated' : ''}${edge.attribution ? ' / ' + edge.attribution : ''}`, 'muted'));
  if (edge.description || edge.evidence_locator) row.append(graphElement('p', [edge.description, edge.evidence_locator].filter(Boolean).join(' / ')));
  if (edge.evidence_ref) row.append(graphLink('#/ref/' + edge.evidence_ref, 'Open evidence'));
  if (edge.provenance === 'manual') row.append(graphButton('Edit link', () => graphEdgeForm({}, edge, formHost)));
  return row;
}
function drawTypedGraph(edges, nodes, matches) {
  const box = document.getElementById('graphVisual'); box.replaceChildren(); box.classList.add('typed-graph-viewport');
  const ns = 'http://www.w3.org/2000/svg', svg = document.createElementNS(ns, 'svg');
  svg.setAttribute('viewBox', `0 0 1000 ${Math.max(160, edges.length ? edges.length * 84 + 30 : Math.min(matches.length, 24) * 45 + 60)}`); svg.setAttribute('role', 'img'); svg.setAttribute('aria-label', 'Typed local nodes with directed, labeled relationships and provenance');
  const element = (tag, attrs, text) => { const item = document.createElementNS(ns, tag); for (const [key, value] of Object.entries(attrs)) item.setAttribute(key, value); if (text) item.textContent = text; return item; };
  svg.setAttribute('class', 'typed-graph');
  const defs = element('defs', {}), marker = element('marker', { id: 'graphArrow', viewBox: '0 0 10 10', refX: 9, refY: 5, markerWidth: 6, markerHeight: 6, orient: 'auto-start-reverse' });
  marker.append(element('path', { d: 'M 0 0 L 10 5 L 0 10 z' })); defs.append(marker); svg.append(defs);
  const node = (ref, x, y) => {
    const item = nodes.get(ref), link = element('a', { href: item ? graphNodeUrl(item) : '#/graph' });
    link.append(element('circle', { cx: x, cy: y, r: 6 }));
    const label = item ? `${graphWords(item.kind)}: ${item.title}` : 'Unavailable reference';
    link.append(element('text', { x: x + 12, y: y - 12 }, label.length > 42 ? label.slice(0, 39) + '...' : label), element('title', {}, label)); svg.append(link);
  };
  edges.forEach((edge, index) => {
    const y = 45 + index * 84, line = element('line', { x1: 35, x2: 570, y1: y, y2: y, 'marker-end': 'url(#graphArrow)' });
    if (edge.provenance === 'inference' || edge.outdated) line.setAttribute('stroke-dasharray', '4 4');
    line.append(element('title', {}, [edge.relation, edge.provenance, edge.description, edge.evidence_locator].filter(Boolean).join(' / '))); svg.append(line);
    svg.append(element('text', { x: 160, y: y + 20 }, `${graphWords(edge.relation)} / ${graphWords(edge.provenance)}`));
    node(edge.source_ref, 35, y); node(edge.target_ref, 585, y);
  });
  if (!edges.length) matches.slice(0, 24).forEach((item, index) => node(item.ref, 35, 40 + index * 45));
  if (!matches.length && !edges.length) box.append(graphElement('p', 'No matching local nodes or relationships.', 'muted')); else box.append(svg);
}
function graphField(form, label, value = '', options = {}) {
  const wrap = graphElement('label', label), field = graphElement(options.multiline ? 'textarea' : 'input');
  field.value = value; field.name = options.name || label.toLowerCase().replaceAll(' ', '_');
  field.setAttribute('aria-label', label); field.maxLength = options.max || 4000;
  if (!options.multiline) field.type = options.type || 'text'; field.required = !!options.required;
  wrap.append(field); form.append(wrap); return field;
}
function graphSelect(form, label, choices, value) {
  const wrap = graphElement('label', label), select = graphElement('select'); select.setAttribute('aria-label', label); select.required = true;
  for (const [key, text] of choices) { const option = graphElement('option', text); option.value = key; select.append(option); }
  if (value) select.value = value; wrap.append(select); form.append(wrap); return select;
}
function graphFormHost(host) {
  host ||= document.getElementById('graphForm') || document.getElementById('resourceForm') || document.getElementById('graphDetailForm');
  host.replaceChildren(); const form = graphElement('form', '', 'graph-suggestion graph-form'); host.append(form); return form;
}
function graphFormError(status, error) {
  status.textContent = error.status === 409 ? 'Conflict: another edit changed this record. Your form is retained. Reload the record before trying again; nothing was overwritten.'
    : error.status === 404 ? 'This record is no longer available. Your form is retained.' : 'Could not save. Check the fields and try again. Your form is retained.';
}
async function graphRefreshAfter(host) {
  if (location.hash === '#/graph') await knowledgeGraph();
  else if (/^#\/w\//.test(location.hash)) await workspaceHome(workspaceUI.key);
  else if (host?.dataset.ref) await graphNodeDetail(host.dataset.ref, view);
  else route();
}
function graphRecordForm(kind, record = null, preset = {}, host) {
  const form = graphFormHost(host); form.append(graphElement('h3', `${record ? 'Edit' : 'Add'} ${kind}`));
  form.append(graphElement('p', 'Saved locally without fetching. Manual metadata is not verified external content.', 'muted'));
  const title = graphField(form, 'Title', record?.title || '', { required: true, max: 500 });
  let resourceKind, url, locatorUrl, locatorLabel;
  if (kind === 'resource') {
    resourceKind = graphSelect(form, 'Kind', ['document', 'spreadsheet', 'presentation', 'web', 'repository', 'demo', 'recording'].map(value => [value, graphWords(value)]), record?.kind);
    url = graphField(form, 'URL (no passwords or access tokens)', record?.url || '', { type: 'url', required: true });
    if (record) {
      locatorUrl = graphField(form, 'Add section / tab / slide URL (optional)', '', { type: 'url' });
      locatorLabel = graphField(form, 'New locator label (optional)', '', { max: 500 });
    }
  }
  const description = graphField(form, 'Description', record?.description || '', { multiline: true });
  const attribution = graphField(form, 'Manual provenance / supplied by', record?.attribution || 'User supplied', { required: true });
  const status = graphElement('p', '', 'muted'); status.setAttribute('role', 'status');
  const save = graphElement('button', 'Save without fetching'); save.type = 'submit';
  form.append(status, save, graphButton('Cancel', () => form.parentElement.replaceChildren()));
  if (record) form.append(graphButton('Reload record (discard form)', async () => {
    if (!confirm('Discard this form and load the latest record?')) return;
    try { const latest = await api(`/api/local-graph/${graphCollections[kind]}/${encodeURIComponent(record.id)}`); graphRecordForm(kind, latest, preset, form.parentElement); }
    catch (error) { graphFormError(status, error); }
  }));
  if (record) form.append(graphButton(record.archived ? 'Restore' : 'Archive', async () => {
    save.disabled = true;
    try { await api(`/api/local-graph/${graphCollections[kind]}/${encodeURIComponent(record.id)}`, { method: 'PUT', body: { base_revision: record.revision, fields: { archived: !record.archived } } }); await graphRefreshAfter(host); }
    catch (error) { graphFormError(status, error); } finally { save.disabled = false; }
  }));
  form.onsubmit = async event => {
    event.preventDefault(); if (save.disabled || !form.reportValidity()) return; save.disabled = true;
    const fields = { title: title.value, description: description.value, attribution: attribution.value };
    if (kind === 'resource') {
      Object.assign(fields, { kind: resourceKind.value, url: url.value });
      if (locatorUrl?.value.trim()) fields.locators = [...record.locators, { url: url.value, label: '' }, { url: locatorUrl.value.trim(), label: locatorLabel.value }];
    }
    try {
      const result = await api(`/api/local-graph/${graphCollections[kind]}${record ? '/' + encodeURIComponent(record.id) : ''}`, { method: record ? 'PUT' : 'POST', body: record ? { base_revision: record.revision, fields } : { fields } });
      if (!record && result.created === false) {
        status.textContent = 'Already registered. Existing metadata was preserved. Open the existing record to edit or add a locator.';
        form.append(graphLink('#/' + kind + '/' + result.record.id, 'Open existing record')); return;
      }
      if (!record && preset.target_ref) {
        status.textContent = 'Resource saved. Confirm the relationship below.';
        const data = await api('/api/knowledge'); knowledgeUI.data = data;
        graphEdgeForm({ source_ref: kind + ':' + result.record.id, target_ref: preset.target_ref, relation: 'supports' }, null, form.parentElement); return;
      }
      await graphRefreshAfter(host);
    } catch (error) { graphFormError(status, error); } finally { save.disabled = false; }
  };
  title.focus(); return form;
}
function graphEdgeForm(preset = {}, record = null, host) {
  const form = graphFormHost(host); form.append(graphElement('h3', record ? 'Edit manual link' : 'Link local nodes'));
  const nodes = (knowledgeUI.data?.nodes || []).filter(node => !node.archived && node.availability !== 'missing' && node.ref.split(':').length === 2 && !['summary', 'transcript', 'slack', 'note'].includes(node.kind));
  const choices = [['', 'Choose a node'], ...nodes.sort((left, right) => left.title.localeCompare(right.title)).map(node => [node.ref, `${node.title} (${graphWords(node.kind)})`])];
  const pick = (label, value) => {
    const search = graphField(form, 'Search ' + label.toLowerCase(), '', { type: 'search', max: 200 });
    const select = graphSelect(form, label, choices, value);
    search.oninput = () => { for (const option of select.options) option.hidden = !!option.value && !option.selected && !option.textContent.toLowerCase().includes(search.value.toLowerCase()); };
    select.disabled = !!record; return select;
  };
  const source = pick('Source node', record?.source_ref || preset.source_ref), target = pick('Target node', record?.target_ref || preset.target_ref);
  const relation = graphSelect(form, 'Relationship', ['supports', 'about', 'explains', 'discusses', 'demo_of', 'learned_in', 'related_to', 'client_of'].map(value => [value, graphWords(value)]), record?.relation || preset.relation);
  relation.disabled = !!record;
  const description = graphField(form, 'Description / evidence', record?.description || '', { multiline: true });
  const locator = graphField(form, 'Evidence locator (optional)', record?.evidence_locator || '');
  const attribution = graphField(form, 'Manual provenance / supplied by', record?.attribution || 'User supplied', { required: true });
  const status = graphElement('p', '', 'muted'); status.setAttribute('role', 'status'); const save = graphElement('button', 'Save manual link'); save.type = 'submit';
  form.append(graphElement('p', 'Manual assertion, not verified ownership. Responsibility changes use claim review.'), status, save, graphButton('Cancel', () => form.parentElement.replaceChildren()));
  if (record) form.append(graphButton('Reload link (discard form)', async () => {
    if (!confirm('Discard this form and load the latest link?')) return;
    try { const latest = await api('/api/local-graph/edges/' + encodeURIComponent(record.id)); graphEdgeForm({}, latest, form.parentElement); }
    catch (error) { graphFormError(status, error); }
  }));
  if (record) form.append(graphButton('Archive link', async () => { try { await api('/api/local-graph/edges/' + encodeURIComponent(record.id), { method: 'PUT', body: { base_revision: record.revision, fields: { archived: true } } }); await graphRefreshAfter(host); } catch (error) { graphFormError(status, error); } }));
  form.onsubmit = async event => {
    event.preventDefault(); if (save.disabled || !form.reportValidity()) return; save.disabled = true;
    const fields = { description: description.value, evidence_locator: locator.value, attribution: attribution.value };
    if (!record) Object.assign(fields, { source_ref: source.value, target_ref: target.value, relation: relation.value });
    try {
      const result = await api('/api/local-graph/edges' + (record ? '/' + encodeURIComponent(record.id) : ''), { method: record ? 'PUT' : 'POST', body: record ? { base_revision: record.revision, fields } : { fields } });
      if (!record && !result.created) { status.textContent = 'This relationship already exists; no duplicate or overwrite was created.'; return; }
      await graphRefreshAfter(host);
    } catch (error) { graphFormError(status, error); } finally { save.disabled = false; }
  };
  source.focus(); return form;
}
async function graphNodeDetail(ref, host) {
  const hash = location.hash, epoch = ++knowledgeUI.epoch;
  const data = await api('/api/knowledge'); if (location.hash !== hash || epoch !== knowledgeUI.epoch) return;
  knowledgeUI.data = data; const node = data.nodes.find(item => item.ref === ref);
  host ||= document.getElementById('graphForm') || view;
  host.replaceChildren(); host.dataset.ref = ref;
  if (!node || node.availability === 'missing') { host.append(graphElement('p', 'This reference is unavailable. Historical links are retained.')); return; }
  const card = graphElement('section', '', 'card'); host.append(card);
  card.append(graphLink('#/graph', 'Knowledge Graph'), graphButton('Back to graph', () => { if (location.hash === '#/graph') knowledgeGraph().catch(alertErr); else location.hash = '#/graph'; }), graphElement('h2', node.title), graphElement('p', `${graphWords(node.kind)} / ${node.availability}${node.archived ? ' / archived' : ''}`, 'muted'));
  const record = node.metadata;
  card.append(graphElement('p', record?.description || node.coverage || 'Current local authority.'));
  if (record) card.append(graphElement('p', 'Manual provenance: ' + record.attribution));
  if (node.navigation_url && !['resource', 'client', 'concept', 'person'].includes(node.kind)) card.append(graphLink(graphNodeUrl(node), 'Open original local content'));
  if (node.kind === 'resource') {
    card.append(graphElement('p', 'Metadata only. Opening a link is explicit; no external content or metadata has been fetched.', 'muted'));
    card.append(graphElement('p', record.url, 'muted'));
    if (!record.private_access_required) card.append(graphLink(record.url, 'Open external resource'));
    for (const locator of record.locators || []) if (!record.private_access_required) card.append(graphLink(locator.url, locator.label || 'Open saved locator'));
    if (record.unresolved_names?.length) card.append(graphElement('p', 'User-supplied unresolved names: ' + record.unresolved_names.join(', ')));
    if (!node.archived) graphCredentialControls(card, record);
  }
  const formHost = graphElement('div'); formHost.id = 'graphDetailForm'; formHost.dataset.ref = ref;
  if (record) card.append(graphButton('Edit ' + node.kind, () => graphRecordForm(node.kind, record, {}, formHost)));
  if (!node.archived) card.append(graphButton('Link this node', () => graphEdgeForm({ source_ref: ref }, null, formHost)));
  if (node.kind === 'person') card.append(graphButton('Correct identity in graph', () => { location.hash = '#/graph'; }));
  card.append(formHost);
  const nodes = new Map(data.nodes.map(item => [item.ref, item]));
  for (const [heading, field] of [['Outgoing relationships', 'source_ref'], ['Incoming relationships', 'target_ref']]) {
    card.append(graphElement('h3', heading)); const list = graphElement('div'); card.append(list);
    graphPaged(list, data.edges.filter(edge => !edge.archived && edge.decision !== 'rejected' && edge[field] === ref), edge => graphEdgeRow(edge, nodes, formHost));
  }
}
function graphCredentialControls(card, record) {
  const box = graphElement('section', '', 'graph-suggestion'), status = graphElement('p', 'Credentials stay in local Keychain. No automatic reads. Register or update them with the owner-only local import helper.', 'muted');
  status.setAttribute('role', 'status'); box.append(graphElement('h3', 'Private access'), status); card.append(box);
  let sequence = 0;
  const clear = () => { sequence++; box.querySelectorAll('[data-private]').forEach(item => { item.textContent = ''; item.remove(); }); };
  const requestAccess = action => (typeof boundedRequest === 'function' ? boundedRequest : api)(`/api/local-graph/resources/${encodeURIComponent(record.id)}/access`, { method: 'POST', cache: 'no-store', body: { action, authorized: true } });
  const act = async action => {
    clear(); const current = sequence; box.querySelectorAll('button').forEach(button => { button.disabled = true; });
    try {
      const result = await requestAccess(action);
      if (!box.isConnected || current !== sequence || document.visibilityState === 'hidden') return;
      if (action === 'status') status.textContent = result.registered ? 'A private credential is registered locally.' : 'No credential registered. Use the local import helper; no secret was read.';
      else if (action === 'reveal') { const output = graphElement('output', result.password); output.dataset.private = 'true'; box.append(output); status.textContent = 'Password revealed for 30 seconds. Hide it when finished.'; setTimeout(clear, 30000); }
      else if (action === 'copy') { await navigator.clipboard.writeText(result.password); status.textContent = 'Password copied by your explicit request.'; }
      else {
        const parsed = new URL(result.access_url);
        if (!['https:', 'http:'].includes(parsed.protocol) || parsed.username || parsed.password) throw new Error('Unsafe private URL');
        const link = graphLink(parsed.href, 'Open private access URL'); link.dataset.private = 'true'; box.append(link);
        status.textContent = 'Private link ready. Click to open it; no password was sent automatically.'; setTimeout(clear, 30000);
      }
    } catch { status.textContent = 'Private access unavailable. A credential may be missing, the native helper may not be installed, or Keychain may be locked. Register locally and retry.'; }
    finally { box.querySelectorAll('button').forEach(button => { button.disabled = false; }); }
  };
  for (const [label, action] of [['Check registration', 'status'], ['Reveal password', 'reveal'], ['Copy password', 'copy'], ['Prepare private access link', 'access']]) box.append(graphButton(label, () => act(action)));
  box.append(graphButton('Hide private access', clear));
  const hide = () => { clear(); if (!box.isConnected) { document.removeEventListener('visibilitychange', hide); window.removeEventListener('hashchange', hide); } };
  document.addEventListener('visibilitychange', hide); window.addEventListener('hashchange', hide);
}
async function pollGraphHealth(epoch) {
  if (epoch !== knowledgeUI.epoch || location.hash !== '#/graph') return;
  try {
    const result = await (typeof boundedRequest === 'function' ? boundedRequest : api)('/api/knowledge/status?limit=100');
    if (epoch !== knowledgeUI.epoch || location.hash !== '#/graph') return;
    const health = document.getElementById('graphHealth');
    const stamp = value => value ? new Date(value * 1000).toLocaleString() : 'none';
    health.textContent = `${result.signed_in ? 'Snowflake signed in' : 'Waiting for existing Snowflake sign-in; no background login'}. Due ${result.due}, blocked ${result.blocked}, retrying ${result.retrying}, running ${result.running}, completed ${result.completed}. Worker ${result.worker?.state || 'unknown'}; heartbeat ${stamp(result.worker?.heartbeat_at)}. Oldest overdue ${result.oldest_overdue_seconds ?? 0}s.`;
    document.getElementById('graphSignin').hidden = result.signed_in;
    const box = document.getElementById('graphQueue'); box.replaceChildren();
    const drawJob = job => {
      const row = graphElement('article', '', 'workspace-entry');
      row.append(graphElement('strong', knowledgeUI.data.nodes.find(node => node.ref === job.entity_id)?.title || 'Unavailable source'), graphElement('p', `${job.state} / ${job.stage || 'unknown'} / ${job.failure_category || 'no error'} / attempts ${job.attempts}. Retry ${stamp(job.next_retry_at)}. Started ${stamp(job.last_started_at)}; finished ${stamp(job.last_finished_at)}.`));
      if (['error', 'failed', 'waiting_signin', 'skipped'].includes(job.state)) row.append(graphButton('Retry analysis', async event => {
        const button = event.currentTarget; button.disabled = true;
        try { await api('/api/knowledge/retry', { method: 'POST', body: { entity_id: job.entity_id, epoch: job.epoch, fingerprint: job.fingerprint } }); await pollGraphHealth(epoch); }
        catch (error) { row.append(graphElement('p', error.status === 409 ? 'Queue changed; refresh before retrying.' : 'Retry unavailable. Source may be missing.')); }
        finally { if (button.isConnected) button.disabled = false; }
      })); return row;
    };
    for (const job of result.jobs) box.append(drawJob(job));
    if (result.next_cursor) box.append(graphButton('Load more queue entries', async function loadMore() {
      const button = this; button.disabled = true;
      try { const more = await api('/api/knowledge/status?limit=100&after=' + encodeURIComponent(result.next_cursor)); if (!box.isConnected) return; button.remove(); for (const job of more.jobs) box.append(drawJob(job)); if (more.next_cursor) { result.next_cursor = more.next_cursor; box.append(graphButton('Load more queue entries', loadMore)); } }
      catch { button.textContent = 'Queue unavailable - retry'; button.disabled = false; }
    }));
  } catch { if (epoch === knowledgeUI.epoch && document.getElementById('graphHealth')) document.getElementById('graphHealth').textContent = 'Analysis status unavailable. Local metadata remains usable; refresh to retry.'; }
  clearTimeout(knowledgeUI.timer);
  if (epoch === knowledgeUI.epoch && location.hash === '#/graph') knowledgeUI.timer = setTimeout(() => { if (document.visibilityState !== 'hidden' && !document.querySelector('#graphForm form') && !document.querySelector('#graphQueue').parentElement.open) pollGraphHealth(epoch); else pollGraphHealthLater(epoch); }, 5000);
}
function pollGraphHealthLater(epoch) {
  if (epoch !== knowledgeUI.epoch || location.hash !== '#/graph') return;
  knowledgeUI.timer = setTimeout(() => {
    if (document.visibilityState === 'hidden' || document.querySelector('#graphForm form') || document.querySelector('#graphQueue')?.parentElement.open) pollGraphHealthLater(epoch);
    else pollGraphHealth(epoch);
  }, 15000);
}
async function workstreamResources(key, host, epoch) {
  const data = await api('/api/knowledge'); if (!host.isConnected || epoch !== workspaceUI.epoch) return;
  const nodes = new Map(data.nodes.map(node => [node.ref, node])), ref = 'workstream:' + key;
  const graphHost = document.getElementById('workstreamGraph');
  if (graphHost && window.MNGraphView) window.MNGraphView.mount(graphHost, data, ref, { open: graphNodeUrl });
  const rows = data.edges.filter(edge => !edge.archived && edge.decision !== 'rejected' && [edge.source_ref, edge.target_ref].includes(ref) && (nodes.get(edge.source_ref)?.kind === 'resource' || nodes.get(edge.target_ref)?.kind === 'resource') && !nodes.get(edge.source_ref)?.archived && !nodes.get(edge.target_ref)?.archived);
  host.replaceChildren(); const formHost = graphElement('div');
  host.append(graphButton('Add resource', () => { knowledgeUI.data = data; graphRecordForm('resource', null, { target_ref: ref }, formHost); }), graphButton('Link existing resource', () => { knowledgeUI.data = data; graphEdgeForm({ target_ref: ref, relation: 'supports' }, null, formHost); }));
  host.append(formHost); const list = graphElement('div'); host.append(list); graphPaged(list, rows, edge => graphEdgeRow(edge, nodes, formHost));
  const stream = data.workstreams.find(item => item.id === key);
  if (stream?.parent_id) host.append(graphLink('#/w/' + stream.parent_id, 'Open parent workstream resources (not duplicated here)'));
  for (const child of data.workstreams.filter(item => item.parent_id === key)) host.append(graphLink('#/w/' + child.id, 'Child resources: ' + child.name));
}
