// Local graph only. Evidence text uses textContent; SVG uses built-in DOM APIs.
const knowledgeUI = { data: null, epoch: 0 };
function graphElement(tag, text = '', className = '') {
  const element = document.createElement(tag); element.textContent = text;
  if (className) element.className = className;
  return element;
}
function graphLink(url, label) {
  const link = graphElement('a', label);
  if (/^#\/(?:m|p)\/[A-Za-z0-9_-]+(?:\?block=[A-Za-z0-9-]+)?$|^#\/tasks$/.test(url || '')) link.href = url;
  else {
    try { const parsed = new URL(url); if (['https:', 'http:'].includes(parsed.protocol) && !parsed.username && !parsed.password) { link.href = parsed.href; link.rel = 'noreferrer noopener'; link.target = '_blank'; } } catch { /* no unsafe link */ }
  }
  return link;
}
async function knowledgeGraph() {
  disposeEditors(); workspaceUI.scope = null;
  const epoch = ++knowledgeUI.epoch;
  const data = await api('/api/knowledge');
  if (epoch !== knowledgeUI.epoch || location.hash !== '#/graph') return;
  knowledgeUI.data = data; view.dataset.tab = 'knowledge';
  document.querySelectorAll('#tabs a').forEach(anchor => anchor.classList.toggle('active', anchor.dataset.tab === 'graph'));
  view.innerHTML = `<section class="card knowledge"><div class="row"><h2>Knowledge Graph</h2><button id="graphRefresh">Refresh</button></div>
    <p class="muted">Evidence-backed people and responsibilities. Invitations and attendance do not imply ownership. Approval changes graph claims only, never task ownership.</p>
    <p id="graphHealth" class="muted" role="status"></p>
    <div class="graph-filters"><label>Search <input id="graphSearch" type="search" placeholder="Person, action or evidence"></label>
    <label>Person <select id="graphPerson"><option value="">All people</option></select></label>
    <label>Workstream <select id="graphStream"><option value="">All workstreams</option></select></label>
    <label>Review <select id="graphDecision"><option value="">All claims</option><option value="pending">Needs review</option><option value="accepted">Accepted</option><option value="rejected">Dismissed</option></select></label></div>
    <div id="graphVisual" class="graph-visual"></div><p id="graphCount" class="muted"></p>
    <div class="graph-table-wrap"><table class="graph-table"><thead><tr><th>Person</th><th>Responsibility</th><th>Workstream</th><th>Evidence</th><th>Review</th></tr></thead><tbody id="graphClaims"></tbody></table></div>
    <h2>Category suggestions</h2><div id="graphAssignments"></div>
    <details><summary>People and identity evidence</summary><div id="graphPeople"></div></details>
    <details><summary>Invited participants and requesters (not owners)</summary><div id="graphParticipants"></div></details>
    <div id="graphCorrection"></div></section>`;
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
  renderKnowledge();
}
function renderKnowledge() {
  const data = knowledgeUI.data; if (!data || !document.getElementById('graphClaims')) return;
  const query = document.getElementById('graphSearch').value.toLowerCase();
  const personId = document.getElementById('graphPerson').value, streamId = document.getElementById('graphStream').value;
  const decision = document.getElementById('graphDecision').value;
  const personName = id => data.people.find(person => person.id === id)?.name || 'Unresolved';
  const streamName = id => data.workstreams.find(stream => stream.id === id)?.name || 'Unassigned';
  const claims = data.claims.filter(claim => (!personId || claim.person_id === personId) && (!streamId || claim.workstream_id === streamId)
    && (!decision || claim.decision === decision) && `${personName(claim.person_id)} ${claim.description} ${claim.quote} ${streamName(claim.workstream_id)}`.toLowerCase().includes(query));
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
  drawKnowledge(claims.filter(claim => claim.decision !== 'rejected').slice(0, 24), data);
  const assignments = document.getElementById('graphAssignments'); assignments.replaceChildren();
  for (const item of data.assignments.filter(item => (!streamId || item.workstream_id === streamId) && `${item.entity_id} ${item.quote} ${streamName(item.workstream_id)}`.toLowerCase().includes(query))) {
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
