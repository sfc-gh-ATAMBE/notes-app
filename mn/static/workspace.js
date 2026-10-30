// Workspace presentation is scoped; the authoritative TODO document is never filtered for save.
const workspaceUI = { streams: [], scope: null, key: null, archive: false, editors: [], noteEditors: new Map(), epoch: 0 };
function combinedOverview(document) {
  if (document.combinedOverview) return document;
  const summary = [...new Set([document.explanation, document.summary].filter(text => text !== ''))].join('\n\n');
  return { ...document, summary, combinedOverview: true };
}
const streamLabel = id => workspaceUI.streams.find(stream => stream.id === id)?.name || 'Other';
function streamOptions(selected, inherit = false) {
  return (inherit ? `<option value="" ${selected == null ? 'selected' : ''}>Inherit meeting workstream</option>` : '')
    + workspaceUI.streams.map(stream => `<option value="${esc(stream.id)}" ${stream.id === selected ? 'selected' : ''}>${esc(stream.name)}${stream.archived ? ' (archived)' : ''}</option>`).join('');
}
function taskInScope(task) { return !workspaceUI.scope || workspaceUI.scope.has(task.workstream_id || 'other'); }
async function loadStreams() { workspaceUI.streams = await api('/api/workstreams'); renderNotesNavigation(); }
function renderNotesNavigation() {
  const container = document.getElementById('notesNavigation');
  if (!container) return;
  const panel = document.getElementById('notesParents');
  panel.innerHTML = workspaceUI.streams.filter(stream => !stream.parent_id && !stream.archived)
    .map(stream => `<a href="#/w/${esc(stream.id)}">${esc(stream.name)}</a>`).join('');
  const button = document.getElementById('notesToggle');
  const setOpen = open => { panel.hidden = !open; button.setAttribute('aria-expanded', String(open)); };
  button.onclick = () => setOpen(panel.hidden);
  container.ontouchstart = () => { workspaceUI.navigationTouchAt = Date.now(); };
  container.onmouseenter = () => { if (Date.now() - (workspaceUI.navigationTouchAt || 0) > 800) setOpen(true); };
  container.onmouseleave = () => { if (!container.contains(document.activeElement)) setOpen(false); };
  container.onfocusin = event => { if (event.target !== button) setOpen(true); };
  container.onfocusout = event => { if (!container.contains(event.relatedTarget)) setOpen(false); };
  container.onkeydown = event => {
    const links = [...panel.querySelectorAll('a')];
    if (event.key === 'Escape') { event.preventDefault(); button.focus(); setOpen(false); }
    if (['ArrowDown', 'ArrowUp'].includes(event.key) && links.length) {
      event.preventDefault(); setOpen(true);
      const index = links.indexOf(document.activeElement);
      links[(index + (event.key === 'ArrowDown' ? 1 : -1) + links.length) % links.length].focus();
    }
  };
  panel.onclick = () => setOpen(false);
  setOpen(false);
}
function disposeEditors() { clearTimeout(workspaceUI.overviewTimer); for (const editor of workspaceUI.editors) editor.destroy(); workspaceUI.editors = []; workspaceUI.noteEditors.clear(); }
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
async function workspaceHome(key = null, archive = false) {
  const epoch = ++workspaceUI.epoch;
  disposeEditors(); await loadStreams(); if (epoch !== workspaceUI.epoch) return;
  key ||= workspaceUI.streams.find(stream => !stream.archived)?.id || 'other';
  const data = await api(`/api/workstreams/${encodeURIComponent(key)}`); if (epoch !== workspaceUI.epoch) return;
  document.querySelectorAll('#tabs a').forEach(anchor => anchor.classList.toggle('active', anchor.dataset.tab === 'todos'));
  const stream = data.workstream;
  workspaceUI.scope = new Set(data.descendant_ids);
  workspaceUI.key = key; workspaceUI.archive = archive;
  todo.full = true;
  if (archive) {
    view.dataset.tab = 'todo-archive';
    view.innerHTML = `<section class="card"><a href="#/w/${esc(key)}">Back to ${esc(stream.name)}</a><h2>Completed TODOs</h2></section><div id="workspaceTodos"></div>`;
    $('#workspaceTodos').append(todo.el); await todoLoad(); todoRenderItems(); todoRenderSuggested(); return;
  }
  view.dataset.tab = 'workspace';
  view.innerHTML = `<div class="workspace-layout">${workspaceTree(key)}<section class="workspace-content">
    <section class="card overview"><div class="row"><h2>${esc(stream.name)}${stream.archived ? ' (archived)' : ''}</h2>
    <details class="overflow-menu"><summary aria-label="Workstream actions">…</summary><div class="menu-panel">
    <button id="childStream">Add child workstream</button>${key !== 'other' ? `<button id="renameStream">Rename</button><button id="archiveStream">${stream.archived ? 'Restore' : 'Archive'} workstream</button>` : ''}
    ${key !== 'other' ? `<label>Parent <select id="streamParent"><option value="">Top level</option>${workspaceUI.streams.filter(candidate => !data.descendant_ids.includes(candidate.id)).map(candidate => `<option value="${esc(candidate.id)}" ${stream.parent_id === candidate.id ? 'selected' : ''}>${esc(candidate.name)}</option>`).join('')}</select></label>` : ''}
    </div></details></div>
    <label class="overview-status">Current status<textarea id="overviewStatus" rows="2" maxlength="400" aria-describedby="statusHint"></textarea></label>
    <p id="statusHint" class="muted">Generated from finished context daily at 6 p.m. local time, with catch-up after sleep. Edits last until the next automatic update.</p>
    <label>Summary<textarea id="overviewSummary" rows="2"></textarea></label>
    <div id="overviewSave" class="compact-save"></div><div class="row"><span id="overviewState" class="muted" role="status"></span><button id="updateStatus">Refresh status</button><button id="updateOverview">Refresh summary</button></div><div id="overviewSources" class="muted"></div></section>
    <div id="workspaceTodos"></div>
    <section class="card"><div class="row"><h2>Notes</h2><div class="actions"><button id="newPage">+ Note</button><button id="newMeeting">+ Meeting</button></div></div><div id="workspaceNotes"></div></section>
    </section></div>`;
  const statusBox = $('#overviewSave');
  statusBox.innerHTML = '<span class="muted" role="status"></span> <button>Save overview</button> <button class="reload" hidden>Reload server</button> <button class="keep" hidden>Keep draft and retry</button>';
  const overview = new MNEditor.DraftSession({ key: `workstream:${key}`, document: combinedOverview(stream),
    save: async (document, revision) => {
      const fields = {};
      if (document.status !== overview.remote.status) fields.status = document.status;
      if (document.summaryEdited) Object.assign(fields, { summary: document.summary, explanation: '' });
      try { return combinedOverview(await api(`/api/workstreams/${encodeURIComponent(key)}`, { method: 'PUT', body: { base_revision: revision, fields } })); }
      catch (error) { if (error.data?.document) error.data.document = combinedOverview(error.data.document); throw error; }
    } });
  // Earlier separate-field drafts keep both texts; status-only drafts do not migrate them.
  if (overview.recovered && !overview.document.combinedOverview
      && (overview.document.summary !== stream.summary || overview.document.explanation !== stream.explanation)) overview.document.summaryEdited = true;
  overview.document = combinedOverview(overview.document);
  workspaceUI.editors.push({ destroy: MNEditor.track(overview) });
  const applyOverview = () => { $('#overviewStatus').value = overview.document.status;
    $('#overviewSummary').value = overview.document.summary; };
  overview.changed = () => {
    $('span', statusBox).textContent = overview.conflict ? 'Conflict - draft retained. Choose reload or keep draft.' : overview.error ? `Error: ${overview.error}. Draft retained.` : overview.saving ? 'Saving...' : overview.dirty ? 'Unsaved local draft' : 'Saved';
    $('.reload', statusBox).hidden = $('.keep', statusBox).hidden = !overview.conflict;
    $('button', statusBox).disabled = overview.saving || !!overview.conflict || (!overview.dirty && !overview.document.explanation);
  };
  applyOverview(); overview.changed();
  $('#overviewStatus').oninput = event => overview.edit({ status: event.target.value });
  $('#overviewSummary').oninput = event => overview.edit({ summary: event.target.value, summaryEdited: true });
  $('button', statusBox).onclick = () => { if (overview.document.explanation || !overview.dirty) overview.edit({ summaryEdited: true }); overview.save(); };
  $('.reload', statusBox).onclick = () => { if (confirm('Discard local overview draft?')) { overview.reload(); applyOverview(); } };
  $('.keep', statusBox).onclick = () => overview.keepDraft();
  const states = { ready: 'Status current', pending: 'Status update queued', waiting_signin: 'Status waiting for Snowflake sign-in', error: 'Status update failed; will retry' };
  const sourceLabels = provenance => (provenance.citations || []).map(source => `${source.title || source.id} (${source.date})`).join(' · ')
    + (provenance.coverage ? ` · Bounded excerpts: ${provenance.coverage.entities_in_prompt} of ${provenance.coverage.entities_considered} context entities` : '');
  $('#overviewState').textContent = states[stream.overview_state] || '';
  try {
    const provenance = JSON.parse(stream.overview_provenance || '[]');
    $('#overviewSources').textContent = sourceLabels(provenance);
  } catch { /* legacy metadata remains readable */ }
  const pollOverview = async () => {
    if (epoch !== workspaceUI.epoch || !statusBox.isConnected) return;
    try {
      const latest = (await api(`/api/workstreams/${encodeURIComponent(key)}`)).workstream;
      if (epoch !== workspaceUI.epoch || !statusBox.isConnected) return;
      $('#overviewState').textContent = states[latest.overview_state] || '';
      if (!overview.dirty && !overview.saving && !['overviewStatus', 'overviewSummary'].includes(document.activeElement?.id)
          && latest.revision !== overview.remote.revision) {
        overview.remote = combinedOverview(latest); overview.document = structuredClone(overview.remote);
        applyOverview(); overview.changed();
        const provenance = JSON.parse(latest.overview_provenance || '[]');
        $('#overviewSources').textContent = sourceLabels(provenance);
      }
      workspaceUI.overviewTimer = setTimeout(pollOverview, ['pending', 'waiting_signin', 'error'].includes(latest.overview_state) ? 5000 : 60000);
    } catch { workspaceUI.overviewTimer = setTimeout(pollOverview, 10000); }
  };
  workspaceUI.overviewTimer = setTimeout(pollOverview, 10000);
  const refreshOverview = async (refreshSummary, button) => {
    button.disabled = true;
    try {
      if (!await overview.finish()) return;
      const latest = (await api(`/api/workstreams/${encodeURIComponent(key)}`)).workstream;
      await api(`/api/workstreams/${encodeURIComponent(key)}/overview`, { method: 'POST', body: { base_revision: latest.revision, refresh_summary: refreshSummary } });
      await workspaceHome(key);
    } catch (error) { alertErr(error); } finally { button.disabled = false; }
  };
  $('#updateOverview').onclick = () => refreshOverview(true, $('#updateOverview'));
  $('#updateStatus').onclick = () => refreshOverview(false, $('#updateStatus'));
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
  $('#newMeeting').onclick = async () => {
    const title = prompt('Meeting title (optional)'); if (title === null) return;
    const button = $('#newMeeting'); button.disabled = true;
    try { const result = await api('/api/meetings', { method: 'POST', body: { title, workstream_id: key, start_recording: true, join: false } }); await openNotes(result.id); }
    catch (error) { alertErr(error); } finally { button.disabled = false; }
  };
  const pageRow = page => `<div class="workspace-entry"><a href="#/p/${esc(page.id)}">${esc(page.title)}</a><span class="muted">Note · ${esc(page.workstream_name)}</span></div>`;
  const entries = [...data.pages.filter(page => !page.pinned).map(page => ({ time: page.updated_at || page.created_at || 0, html: pageRow(page) })),
    ...data.meetings.map(meeting => ({ time: meeting.rec_started_at || meeting.start_ts || meeting.created_at || 0,
      html: `<div class="workspace-entry"><a href="#/m/${esc(meeting.id)}">${esc(meeting.title)}</a><span class="muted">Meeting · ${esc(meeting.workstream_name)} · ${esc(meeting.status)}</span></div>` }))].sort((a, b) => b.time - a.time);
  const pinned = data.pages.filter(page => page.pinned).map(pageRow).join('');
  $('#workspaceNotes').innerHTML = (pinned ? `<div class="pinned-notes"><h3>Pinned</h3>${pinned}</div>` : '') + (entries.map(entry => entry.html).join('') || (!pinned ? '<p class="muted">No notes yet.</p>' : ''));
  $('#workspaceTodos').append(todo.el); await todoLoad(); todoRenderItems(); todoRenderSuggested();
}

async function notePage(key) {
  const epoch = ++workspaceUI.epoch; disposeEditors(); await loadStreams();
  const endpoint = `/api/note-pages/${encodeURIComponent(key)}`;
  const document = await api(endpoint); if (epoch !== workspaceUI.epoch) return;
  workspaceUI.scope = null;
  view.dataset.tab = 'note-page';
  view.innerHTML = `<section class="card"><div class="row"><a id="noteBack" href="#/w/${esc(document.workstream_id)}">Workstream</a>
    <label><input id="pagePinned" type="checkbox"> Pinned</label></div>
    <label>Title <input id="pageTitle" class="text"></label><label>Pin order <input id="pinOrder" type="number" min="0" max="100000"></label>
    <label>Workstream <select id="pageAssignment">${streamOptions(document.workstream_id)}</select></label><div id="pageEditor"></div>
    <button id="pageExport">Download Markdown</button></section>`;
  const controller = bindEditor($('#pageEditor'), { key: `page:${key}`, document,
    save: (value, revision) => api(endpoint, { method: 'PUT', body: { base_revision: revision, fields: { title: value.title, body: value.body, workstream_id: value.workstream_id, pinned: !!value.pinned, pin_order: value.pin_order } } }),
    onFinish: value => api(endpoint + '/finish', { method: 'POST', body: { base_revision: value.revision } }),
    onReload: value => applyMetadata(value) });
  const session = controller.session;
  const applyMetadata = value => {
    $('#pageAssignment').value = value.workstream_id;
    $('#pageTitle').value = value.title; $('#pagePinned').checked = !!value.pinned; $('#pinOrder').value = value.pin_order;
  };
  applyMetadata(session.document);
  $('#pageAssignment').onchange = event => session.edit({ workstream_id: event.target.value });
  $('#pageTitle').oninput = event => session.edit({ title: event.target.value });
  $('#pagePinned').onchange = event => session.edit({ pinned: event.target.checked });
  $('#pinOrder').onchange = event => { if (event.target.validity.valid) session.edit({ pin_order: Number(event.target.value) }); };
  $('#noteBack').onclick = async event => {
    event.preventDefault();
    if (await session.finish()) location.hash = `#/w/${session.document.workstream_id}`;
  };
  $('#pageExport').onclick = async () => {
    if ((session.dirty || session.saving) && !await session.save()) return;
    try {
      const data = await api(endpoint + '/export');
      const link = documentGlobal().createElement('a'); const url = URL.createObjectURL(new Blob([data.markdown], { type: 'text/markdown' }));
      link.href = url; link.download = `note-page-${key}.md`; link.click(); URL.revokeObjectURL(url);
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
    onFinish: value => created ? api(`/api/meetings/${encodeURIComponent(mid)}/notes/${created.id}/finish`, { method: 'POST', body: { base_revision: value.revision } }) : Promise.resolve(),
    onSubmit: async (session, editor) => {
      if (!await session.finish()) return;
      created = null; localStorage.removeItem(`composer-target:${mid}`); sessionStorage.removeItem('draft:' + mid);
      session.remote = { body: MNEditor.empty(), revision: 0 }; session.document = structuredClone(session.remote);
      editor.commands.setContent(MNEditor.empty(), { emitUpdate: false }); session.changed();
      const latest = await api(`/api/meetings/${encodeURIComponent(mid)}`); renderMeetingNotes(latest.notes);
    } });
  if (legacyDraft && !created) composer.session.edit({ body: initial.body });
  $('#note').focus = () => composer.editor.commands.focus();
}
function renderMeetingNotes(notes) {
  const list = $('ul.notes'); if (!list) return;
  list.replaceChildren();
  for (const note of notes) {
    if (localStorage.getItem(`composer-target:${note.meeting_id}`) === String(note.id)) continue;
    const row = document.createElement('li');
    const timestamp = document.createElement('span'); timestamp.className = 'ts'; timestamp.dataset.ts = fmtTs(note.offset_s); timestamp.textContent = fmtTs(note.offset_s);
    const key = `${note.meeting_id}:${note.id}`;
    row.dataset.noteKey = key;
    const edit = document.createElement('button'); edit.className = 'linkish'; edit.textContent = 'Edit note'; edit.setAttribute('aria-label', `Edit note at ${fmtTs(note.offset_s)}`);
    const label = document.createElement('span'); label.className = 'muted';
    label.textContent = note.workstream_id ? ' · ' + streamLabel(note.effective_workstream_id) + ' (override)' : '';
    const content = document.createElement('div'); content.className = 'timestamp-note-content';
    const existing = workspaceUI.noteEditors.get(key);
    content.append(existing ? existing.element : MNEditor.render(note.body));
    if (existing) edit.textContent = 'Done editing';
    row.append(timestamp, edit, label, content); list.append(row);
    edit.onclick = async () => {
      const current = workspaceUI.noteEditors.get(key);
      if (current) {
        if (!await current.controller.session.finish()) return;
        const saved = current.controller.session.document; current.controller.destroy(); workspaceUI.noteEditors.delete(key);
        workspaceUI.editors = workspaceUI.editors.filter(controller => controller !== current.controller);
        Object.assign(note, saved); content.replaceChildren(MNEditor.render(saved.body)); edit.textContent = 'Edit note'; return;
      }
      try {
        const endpoint = `/api/meetings/${encodeURIComponent(note.meeting_id)}/notes/${note.id}`;
        const saved = await api(endpoint); if (!row.isConnected) return;
        const element = document.createElement('div'); content.replaceChildren(element);
        const controller = bindEditor(element, { key: `note:${key}`, document: saved,
          onFinish: value => api(endpoint + '/finish', { method: 'POST', body: { base_revision: value.revision } }),
          save: (value, revision) => api(endpoint, { method: 'PUT', body: { base_revision: revision, body: value.body, workstream_id: value.workstream_id ?? null } }) });
        workspaceUI.noteEditors.set(key, { element, controller }); edit.textContent = 'Done editing';
      } catch (error) { alertErr(error); }
    };
  }
}
