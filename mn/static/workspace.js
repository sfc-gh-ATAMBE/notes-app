// Workspace presentation is scoped; the authoritative TODO document is never filtered for save.
const workspaceUI = { streams: [], scope: null, editors: [], epoch: 0 };
const streamLabel = id => workspaceUI.streams.find(stream => stream.id === id)?.name || 'Other';
function streamOptions(selected, inherit = false) {
  return (inherit ? `<option value="" ${selected == null ? 'selected' : ''}>Inherit meeting workstream</option>` : '')
    + workspaceUI.streams.map(stream => `<option value="${esc(stream.id)}" ${stream.id === selected ? 'selected' : ''}>${esc(stream.name)}${stream.archived ? ' (archived)' : ''}</option>`).join('');
}
function taskInScope(task) { return !workspaceUI.scope || workspaceUI.scope.has(task.workstream_id || 'other'); }
async function loadStreams() { workspaceUI.streams = await api('/api/workstreams'); }
function disposeEditors() { for (const editor of workspaceUI.editors) editor.destroy(); workspaceUI.editors = []; }
function bindEditor(element, options) {
  const result = MNEditor.mount(element, options); workspaceUI.editors.push(result); return result;
}
function workspaceTree(selected) {
  const branch = parent => workspaceUI.streams.filter(stream => stream.parent_id === parent).map(stream =>
    `<li><a href="#/w/${esc(stream.id)}" ${stream.id === selected ? 'aria-current="page"' : ''}>${esc(stream.name)}${stream.archived ? ' (archived)' : ''}</a>
    <ul>${branch(stream.id)}</ul></li>`).join('');
  return `<aside class="workstream-tree card"><h2>Workstreams</h2><ul>${branch(null)}</ul><button id="createStream">+ Workstream</button></aside>`;
}
async function createStream(parent = null) {
  const name = prompt('Workstream name'); if (!name?.trim()) return;
  const result = await api('/api/workstreams', { method: 'POST', body: { name, parent_id: parent } });
  location.hash = `#/w/${result.id}`;
}
async function workspaceHome(key = null) {
  const epoch = ++workspaceUI.epoch;
  disposeEditors(); await loadStreams(); if (epoch !== workspaceUI.epoch) return;
  key ||= workspaceUI.streams.find(stream => !stream.archived)?.id || 'other';
  const data = await api(`/api/workstreams/${encodeURIComponent(key)}`); if (epoch !== workspaceUI.epoch) return;
  document.querySelectorAll('#tabs a').forEach(anchor => anchor.classList.toggle('active', anchor.dataset.tab === 'todos'));
  const stream = data.workstream;
  workspaceUI.scope = new Set(data.descendant_ids);
  todo.full = true;
  view.dataset.tab = 'workspace';
  view.innerHTML = `<div class="workspace-layout">${workspaceTree(key)}<section class="workspace-content">
    <section class="card"><div class="row"><h2>${esc(stream.name)}${stream.archived ? ' (archived)' : ''}</h2><div class="actions">
    <button id="childStream">+ Child</button>${key !== 'other' ? '<button id="renameStream">Rename</button><button id="archiveStream">Archive / restore</button>' : ''}</div></div>
    ${key !== 'other' ? `<label>Parent <select id="streamParent"><option value="">Top level</option>${workspaceUI.streams.filter(candidate => !data.descendant_ids.includes(candidate.id)).map(candidate => `<option value="${esc(candidate.id)}" ${stream.parent_id === candidate.id ? 'selected' : ''}>${esc(candidate.name)}</option>`).join('')}</select></label>` : ''}
    <p class="muted">Includes descendant content with its actual workstream label. Archived content stays accessible.</p>
    <label>Status <select id="overviewStatus">${['Not started', 'In progress', 'Blocked', 'Done'].map(status => `<option ${status === stream.status ? 'selected' : ''}>${status}</option>`).join('')}</select></label>
    <label>Explanation<textarea id="overviewExplanation"></textarea></label>
    <label>Summary<textarea id="overviewSummary"></textarea></label>
    <div id="overviewSave"></div></section>
    <section class="card"><div class="row"><h2>Pinned notes</h2><button id="newPage">+ Note page</button></div><div id="pinnedPages"></div></section>
    <div id="workspaceTodos"></div>
    <section class="card"><h2>Note pages</h2><div id="notePages"></div></section>
    <section class="card"><h2>Timestamped notes</h2><div id="timestampPages"></div></section>
    <section class="card"><h2>Meetings</h2><div id="workspaceMeetings"></div></section>
    </section></div>`;
  $('#overviewExplanation').value = stream.explanation; $('#overviewSummary').value = stream.summary;
  const statusBox = $('#overviewSave');
  statusBox.innerHTML = '<span class="muted" role="status"></span> <button>Save overview</button> <button class="reload" hidden>Reload server</button> <button class="keep" hidden>Keep draft and retry</button>';
  const overview = new MNEditor.DraftSession({ key: `workstream:${key}`, document: stream,
    save: (document, revision) => api(`/api/workstreams/${encodeURIComponent(key)}`, { method: 'PUT', body: {
      base_revision: revision, fields: { status: document.status, explanation: document.explanation, summary: document.summary } } }) });
  workspaceUI.editors.push({ destroy: MNEditor.track(overview) });
  const applyOverview = () => { $('#overviewStatus').value = overview.document.status;
    $('#overviewExplanation').value = overview.document.explanation; $('#overviewSummary').value = overview.document.summary; };
  overview.changed = () => {
    $('span', statusBox).textContent = overview.conflict ? 'Conflict - draft retained. Choose reload or keep draft.' : overview.error ? `Error: ${overview.error}. Draft retained.` : overview.saving ? 'Saving...' : overview.dirty ? 'Unsaved local draft' : 'Saved';
    $('.reload', statusBox).hidden = $('.keep', statusBox).hidden = !overview.conflict;
  };
  applyOverview(); overview.changed();
  for (const [selector, field] of [['#overviewStatus', 'status'], ['#overviewExplanation', 'explanation'], ['#overviewSummary', 'summary']])
    $(selector).oninput = event => overview.edit({ [field]: event.target.value });
  $('button', statusBox).onclick = () => overview.save();
  $('.reload', statusBox).onclick = () => { if (confirm('Discard local overview draft?')) { overview.reload(); applyOverview(); } };
  $('.keep', statusBox).onclick = () => overview.keepDraft();
  const mutate = async fields => {
    if (overview.dirty && !await overview.save()) throw new Error('Save or resolve the overview draft first.');
    const latest = (await api(`/api/workstreams/${encodeURIComponent(key)}`)).workstream;
    await api(`/api/workstreams/${encodeURIComponent(key)}`, { method: 'PUT', body: { base_revision: latest.revision, fields } });
    await workspaceHome(key);
  };
  $('#createStream').onclick = () => createStream().catch(alertErr);
  $('#childStream').onclick = () => createStream(key).catch(alertErr);
  if ($('#renameStream')) $('#renameStream').onclick = () => { const name = prompt('New name', stream.name); if (name) mutate({ name }).catch(alertErr); };
  if ($('#archiveStream')) $('#archiveStream').onclick = () => mutate({ archived: !stream.archived }).catch(alertErr);
  if ($('#streamParent')) $('#streamParent').onchange = event => mutate({ parent_id: event.target.value || null }).catch(alertErr);
  $('#newPage').onclick = async () => {
    try { const page = await api('/api/note-pages', { method: 'POST', body: { workstream_id: key, title: 'Untitled note', body: MNEditor.empty() } }); location.hash = `#/p/${page.id}`; }
    catch (error) { alertErr(error); }
  };
  const pageRow = page => `<div class="workspace-entry"><a href="#/p/${esc(page.id)}">${esc(page.title)}</a><span class="muted">${esc(page.workstream_name)}</span></div>`;
  $('#pinnedPages').innerHTML = data.pages.filter(page => page.pinned).map(pageRow).join('') || '<p class="muted">Pin note pages explicitly to show them here.</p>';
  $('#notePages').innerHTML = data.pages.map(pageRow).join('') || '<p class="muted">No note pages yet.</p>';
  $('#timestampPages').innerHTML = data.notes.map(note => `<div class="workspace-entry"><a href="#/n/${esc(note.meeting_id)}/${note.id}">${esc(note.meeting_title)} - ${fmtTs(note.offset_s)}</a><span class="muted">${esc(note.workstream_name)}</span></div>`).join('') || '<p class="muted">No timestamped notes.</p>';
  $('#workspaceMeetings').innerHTML = data.meetings.map(meeting => `<div class="workspace-entry"><a href="#/m/${esc(meeting.id)}">${esc(meeting.title)}</a><span class="muted">${esc(meeting.workstream_name)} - ${esc(meeting.status)}</span></div>`).join('') || '<p class="muted">No meetings.</p>';
  $('#workspaceTodos').append(todo.el); await todoLoad(); todoRenderItems(); todoRenderSuggested();
}

async function notePage(key, mid = null) {
  const epoch = ++workspaceUI.epoch; disposeEditors(); await loadStreams();
  const endpoint = mid ? `/api/meetings/${encodeURIComponent(mid)}/notes/${encodeURIComponent(key)}` : `/api/note-pages/${encodeURIComponent(key)}`;
  const document = await api(endpoint); if (epoch !== workspaceUI.epoch) return;
  workspaceUI.scope = null;
  view.dataset.tab = 'note-page';
  view.innerHTML = `<section class="card"><div class="row"><a id="noteBack" href="#/w/${esc(document.effective_workstream_id || document.workstream_id)}">Workstream</a>
    ${mid ? `<a href="#/m/${esc(mid)}">Meeting - ${fmtTs(document.offset_s)}</a>` : '<label><input id="pagePinned" type="checkbox"> Pinned</label>'}</div>
    ${mid ? '<h2>Timestamped note</h2>' : '<label>Title <input id="pageTitle" class="text"></label><label>Pin order <input id="pinOrder" type="number" min="0" max="100000"></label>'}
    <label>Workstream <select id="pageAssignment">${streamOptions(document.workstream_id, !!mid)}</select></label><div id="pageEditor"></div>
    <button id="pageExport">Download Markdown</button></section>`;
  const controller = bindEditor($('#pageEditor'), { key: mid ? `note:${mid}:${key}` : `page:${key}`, document,
    save: (value, revision) => api(endpoint, { method: 'PUT', body: mid ? { base_revision: revision, body: value.body, workstream_id: value.workstream_id }
      : { base_revision: revision, fields: { title: value.title, body: value.body, workstream_id: value.workstream_id, pinned: !!value.pinned, pin_order: value.pin_order } } }),
    onReload: value => applyMetadata(value) });
  const session = controller.session;
  const applyMetadata = value => {
    $('#pageAssignment').value = value.workstream_id || '';
    if (!mid) { $('#pageTitle').value = value.title; $('#pagePinned').checked = !!value.pinned; $('#pinOrder').value = value.pin_order; }
  };
  applyMetadata(session.document);
  $('#pageAssignment').onchange = event => session.edit({ workstream_id: event.target.value || null });
  if (!mid) {
    $('#pageTitle').oninput = event => session.edit({ title: event.target.value });
    $('#pagePinned').onchange = event => session.edit({ pinned: event.target.checked });
    $('#pinOrder').onchange = event => { if (event.target.validity.valid) session.edit({ pin_order: Number(event.target.value) }); };
  }
  $('#pageExport').onclick = async () => {
    if (session.dirty && !await session.save()) return;
    try {
      const data = mid ? await api(endpoint) : await api(endpoint + '/export');
      const text = data.markdown || data.text;
      const link = documentGlobal().createElement('a'); const url = URL.createObjectURL(new Blob([text], { type: 'text/markdown' }));
      link.href = url; link.download = `${mid ? 'timestamp-note-' : 'note-page-'}${key}.md`; link.click(); URL.revokeObjectURL(url);
    } catch (error) { alertErr(error); }
  };
}
const documentGlobal = () => window.document;

function meetingAssignment(mid, data) {
  const assignment = document.createElement('label'); assignment.textContent = 'Workstream ';
  const select = document.createElement('select'); select.innerHTML = streamOptions(data.meeting.workstream_id); assignment.append(select);
  $('#meetingAssignment').replaceChildren(assignment);
  select.onchange = async () => {
    try { const current = await api(`/api/meetings/${encodeURIComponent(mid)}/workstream`, { method: 'PUT', body: { base_revision: data.meeting.revision, workstream_id: select.value } });
      data.meeting = current; announce({ type: 'todos' }); }
    catch (error) { select.value = data.meeting.workstream_id; alertErr(error); }
  };
}
async function meetingEditors(mid, data) {
  await loadStreams();
  meetingAssignment(mid, data);
  renderMeetingNotes(data.notes);
  let created = null;
  const target = localStorage.getItem(`composer-target:${mid}`);
  if (target) {
    try { created = await api(`/api/meetings/${encodeURIComponent(mid)}/notes/${encodeURIComponent(target)}`); }
    catch { /* retain local draft even if its target was removed */ }
  }
  const localKey = `composer:${mid}`;
  const legacyDraft = sessionStorage.getItem('draft:' + mid);
  const initial = created || { body: legacyDraft ? { type: 'doc', content: [{ type: 'paragraph', content: [{ type: 'text', text: legacyDraft }] }] } : MNEditor.empty(), revision: 0 };
  const composer = bindEditor($('#note'), { key: localKey, document: initial,
    save: async (value, revision) => {
      if (!created && !value.body.content.some(node => node.content?.length)) return { ...value, revision };
      if (!created) {
        created = await api(`/api/meetings/${encodeURIComponent(mid)}/notes`, { method: 'POST', body: { body: value.body } });
        localStorage.setItem(`composer-target:${mid}`, String(created.id));
      } else created = await api(`/api/meetings/${encodeURIComponent(mid)}/notes/${created.id}`, { method: 'PUT', body: { base_revision: revision, body: value.body, workstream_id: value.workstream_id !== undefined ? value.workstream_id : created.workstream_id } });
      const latest = await api(`/api/meetings/${encodeURIComponent(mid)}`); renderMeetingNotes(latest.notes); announce({ type: 'notes', mid });
      return { ...created, revision: created.revision };
    },
    onSubmit: async (session, editor) => {
      if (!await session.save() && session.dirty) return;
      created = null; localStorage.removeItem(`composer-target:${mid}`); sessionStorage.removeItem('draft:' + mid);
      session.remote = { body: MNEditor.empty(), revision: 0 }; session.document = structuredClone(session.remote);
      editor.commands.setContent(MNEditor.empty(), { emitUpdate: false }); session.changed();
    } });
  if (legacyDraft && !created) composer.session.edit({ body: initial.body });
  $('#note').focus = () => composer.editor.commands.focus();
}
function renderMeetingNotes(notes) {
  const list = $('ul.notes'); if (!list) return;
  list.replaceChildren();
  for (const note of notes) {
    const row = document.createElement('li');
    const timestamp = document.createElement('span'); timestamp.className = 'ts'; timestamp.dataset.ts = fmtTs(note.offset_s); timestamp.textContent = fmtTs(note.offset_s);
    const edit = document.createElement('a'); edit.href = `#/n/${encodeURIComponent(note.meeting_id)}/${note.id}`; edit.textContent = 'Edit note';
    const label = document.createElement('span'); label.className = 'muted'; label.textContent = ' - ' + streamLabel(note.effective_workstream_id);
    row.append(timestamp, edit, label, MNEditor.render(note.body)); list.append(row);
  }
}
