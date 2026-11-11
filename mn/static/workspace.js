// Workspace presentation is scoped; the authoritative TODO document is never filtered for save.
const workspaceUI = { streams: [], scope: null, key: null, archive: false, editors: [], noteEditors: new Map(), epoch: 0 };
function combinedOverview(document) {
  if (document.combinedOverview) return document;
  const summary = [...new Set([document.explanation, document.summary].filter(text => text !== ''))].join('\n\n');
  return { ...document, summary, combinedOverview: true };
}
function lastUpdatedLabel(stamp) {
  return Number.isFinite(stamp) ? 'Last updated ' + new Date(stamp * 1000).toLocaleDateString(undefined, { year: 'numeric', month: 'short', day: 'numeric' }) : '';
}
const streamLabel = id => workspaceUI.streams.find(stream => stream.id === id)?.name || 'Other';
function streamOptions(selected, inherit = false) {
  return (inherit ? `<option value="" ${selected == null ? 'selected' : ''}>Inherit meeting workstream</option>` : '')
    + workspaceUI.streams.map(stream => `<option value="${esc(stream.id)}" ${stream.id === selected ? 'selected' : ''}>${esc(stream.name)}${stream.archived ? ' (archived)' : ''}</option>`).join('');
}
function streamArchived(id) { return !!workspaceUI.streams.find(stream => stream.id === id)?.archived_effective; }
// TODOs in archived workstreams are hidden everywhere except that workstream's own (archived) page.
function taskInScope(task) {
  if (!workspaceUI.scope) return !task.workstream_archived;
  if (!workspaceUI.scope.has(task.workstream_id || 'other')) return false;
  return !task.workstream_archived || streamArchived(workspaceUI.key);
}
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
// A narrow chat bridge: finish acknowledges saves/projections, never reloads editor content.
window.MNWorkspaceChat = {
  target(ref, title) {
    const owner = workspaceUI.chatEditor;
    const controller = owner && (owner.ref === ref || (owner.meetingId && (ref.startsWith('transcript:' + owner.meetingId + ':') || ref.startsWith('summary:' + owner.meetingId + ':')))) ? owner.controller : null;
    const session = controller?.session;
    const metadata = async () => api('/api/chat/target?ref=' + encodeURIComponent(ref));
    return { ref, title, metadata,
      async prepare() {
          const sessionGeneration = session?.generation;
        const selection = controller && owner.ref === ref && controller.editor.state.selection;
        const passage = selection && selection.from !== selection.to
          ? controller.editor.state.doc.textBetween(selection.from, selection.to, '\n') : '';
        if (session && (session.generation !== sessionGeneration || !await session.finish() || session.generation !== sessionGeneration || session.dirty || session.saving || session.conflict || session.disposed))
          throw new Error('Save or resolve the editor draft first. Your chat text is retained; retry when saved.');
        const generation = session?.generation || 0;
        const value = await metadata();
        if (session && (session.disposed || session.dirty || session.saving || session.conflict || session.generation !== generation
            || (owner.ref === ref && value.revision !== session.remote.revision)))
          throw new Error('Editor changed while preparing chat. Retry after saving.');
        return { ref: value.ref, revision: value.revision, content_hash: value.content_hash,
          editor_generation: generation, selection: passage };
      }
    };
  },
  // Step 5: reflect a server-applied agent revision in the mounted editor for the
  // SAME ref only, via the editor's guarded adopt (never over local edits).
  async applied({ ref, revisionBefore, revisionAfter, generation }) {
    const owner = workspaceUI.chatEditor;
    if (!owner || owner.ref !== ref || !owner.controller.adopt) return 'not-mounted';
    if (owner.controller.session.remote.revision >= revisionAfter) return 'current';
    const endpoint = ref.startsWith('page:') ? '/api/note-pages/' + encodeURIComponent(ref.slice(5))
      : '/api/meetings/' + encodeURIComponent(ref.slice(9)) + '/document';
    const latest = await api(endpoint);
    if (workspaceUI.chatEditor !== owner) return 'not-mounted';
    return owner.controller.adopt(latest, { generation, revisionBefore }) ? 'reloaded' : 'kept-local';
  }
};
function disposeEditors() { workspaceUI.chatEditor = null; clearTimeout(workspaceUI.overviewTimer); for (const editor of workspaceUI.editors) editor.destroy(); workspaceUI.editors = []; workspaceUI.noteEditors.clear(); }
function bindEditor(element, options) {
  const result = MNEditor.mount(element, { ...options,
    ...(/^(page:|meeting-document:)/.test(options.key) ? { searchRefs: q => api('/api/context-refs/search?q=' + encodeURIComponent(q)) } : {}) });
  workspaceUI.editors.push(result); return result;
}
function workspaceTree(selected) {
  const link = stream => `<a href="#/w/${esc(stream.id)}" ${stream.id === selected ? 'aria-current="page"' : ''}>${esc(stream.name)}</a>`;
  const branch = (parent, archived) => workspaceUI.streams.filter(stream => stream.parent_id === parent && !!stream.archived_effective === archived).map(stream =>
    `<li>${link(stream)}<ul>${branch(stream.id, archived)}</ul></li>`).join('');
  // Archived workstreams (and their children) move to a collapsed section with Restore.
  const roots = workspaceUI.streams.filter(stream => stream.archived);
  const archivedList = roots.map(stream => `<li>${link(stream)} <button class="restore-stream" data-id="${esc(stream.id)}">Restore</button><ul>${branch(stream.id, true)}</ul></li>`).join('');
  return `<aside class="workstream-tree card"><h2>Workstreams</h2><ul>${branch(null, false)}</ul><button id="createStream">+ Workstream</button>`
    + (roots.length ? `<details class="archived-streams" ${streamArchived(selected) ? 'open' : ''}><summary>Archived (${roots.length})</summary><ul>${archivedList}</ul></details>` : '')
    + `</aside>`;
}
async function restoreStream(id) {
  const latest = (await api(`/api/workstreams/${encodeURIComponent(id)}`)).workstream;
  await api(`/api/workstreams/${encodeURIComponent(id)}`, { method: 'PUT', body: { base_revision: latest.revision, fields: { archived: false } } });
}
async function createStream(parent = null) {
  const name = prompt('Workstream name'); if (!name?.trim()) return;
  const result = await api('/api/workstreams', { method: 'POST', body: { name, parent_id: parent } });
  location.hash = `#/w/${result.id}`;
}
async function workspaceHome(key = null, archive = false) {
  const epoch = ++workspaceUI.epoch;
  disposeEditors(); await loadStreams(); if (epoch !== workspaceUI.epoch) return;
  key ||= workspaceUI.streams.find(stream => !stream.archived_effective)?.id || 'other';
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
    <div class="overview-fields"><label class="overview-status">Current status<textarea id="overviewStatus" rows="1" maxlength="400"></textarea></label>
    <label>Summary<textarea id="overviewSummary" rows="3"></textarea></label></div>
    <div id="overviewSave" class="compact-save"></div><div class="row"><span id="overviewState" class="muted" role="status"></span><button id="updateStatus">Refresh status</button><button id="updateOverview">Refresh summary</button></div><div id="overviewSources" class="muted"></div></section>
    <div id="pageBulk" class="bulk-bar card" role="region" aria-label="Selected notes and documents" hidden><span id="pageBulkCount"></span>
      <label>Move to <select id="pageBulkStream">${streamOptions(null)}</select></label><button id="pageBulkMove" class="primary">Move</button><button id="pageBulkClear" class="linkish">Clear selection</button></div>
    <section class="card" id="deliverablesCard" hidden><h2>Deliverables</h2><div id="workspaceDeliverables"></div></section>
    <div id="workspaceTodos"></div>
    <section class="card"><h2>Connections</h2><p class="muted">Hover to highlight; click a node to centre it, or a bubble to see everything in it.</p><div id="workstreamGraph"></div></section>
    <section class="card"><h2>Linked resources</h2><div id="linkedResources" role="region" aria-label="Linked resources"></div></section>
    <section class="card"><div class="row"><h2>Notes</h2><div class="actions"><button id="newPage">+ Note</button><button id="newDocument">+ Document</button><button id="newPresentation">+ Presentation</button><button id="newMeeting">+ Meeting</button></div></div><div id="workspaceNotes"></div></section>
    </section></div>`;
  workstreamResources(key, $('#linkedResources'), epoch).catch(() => { if ($('#linkedResources')) $('#linkedResources').textContent = 'Resources unavailable. Reload to retry.'; });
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
  view.querySelectorAll('.restore-stream').forEach(button => button.onclick = () =>
    restoreStream(button.dataset.id).then(() => workspaceHome(key)).catch(alertErr));
  $('#childStream').onclick = () => createStream(key).catch(alertErr);
  if ($('#renameStream')) $('#renameStream').onclick = () => { const name = prompt('New name', stream.name); if (name) mutate({ name }).catch(alertErr); };
  if ($('#archiveStream')) $('#archiveStream').onclick = () => {
    if (!stream.archived && !confirm(`Archive “${stream.name}”${data.descendant_ids.length > 1 ? ' and its child workstreams' : ''}? Its TODOs will be hidden and it moves to the Archived section. You can restore it any time.`)) return;
    mutate({ archived: !stream.archived }).catch(alertErr);
  };
  if ($('#streamParent')) $('#streamParent').onchange = event => mutate({ parent_id: event.target.value || null }).catch(alertErr);
  $('#newPage').onclick = async () => {
    try { const page = await api('/api/note-pages', { method: 'POST', body: { workstream_id: key, title: 'Untitled note', body: MNEditor.empty() } }); location.hash = `#/p/${page.id}`; }
    catch (error) { alertErr(error); }
  };
  const createDocument = async presentation => {
    const goal = prompt(presentation ? 'What should this presentation get across?' : 'What is this document trying to communicate?');
    if (goal === null || !goal.trim()) return;
    const button = $(presentation ? '#newPresentation' : '#newDocument'); button.disabled = true;
    try {
      // Finish pending editor saves first so a failed save never leaves a stray empty Document.
      if (!await MNEditor.finishAll()) throw new Error('Save or resolve your note draft before creating a Document.');
      const title = goal.trim().replace(/\s+/g, ' ').slice(0, 80);
      const page = await api('/api/note-pages', { method: 'POST', body: { workstream_id: key, title, body: MNEditor.empty(), deliverable: true, presentation } });
      let started = null;
      try { started = await api('/api/chat/authoring/start', { method: 'POST', body: { ref: 'page:' + page.id, request_id: crypto.randomUUID(), goal: goal.trim().slice(0, 2000) } }); }
      catch (error) { alertErr(new Error('Document created, but the authoring agent did not start: ' + error.message + ' Start it from the chat panel.')); }
      location.hash = `#/p/${page.id}`;
      if (started) window.MNChat?.open();
    } catch (error) { alertErr(error); } finally { button.disabled = false; }
  };
  $('#newDocument').onclick = () => createDocument(false);
  $('#newPresentation').onclick = () => createDocument(true);
  $('#newMeeting').onclick = async () => {
    const title = prompt('Meeting title (optional)'); if (title === null) return;
    const button = $('#newMeeting'); button.disabled = true;
    try { const result = await api('/api/meetings', { method: 'POST', body: { title, workstream_id: key, start_recording: true, join: false } }); await openNotes(result.id); }
    catch (error) { alertErr(error); } finally { button.disabled = false; }
  };
  const pageRow = page => `<div class="workspace-entry selectable"><input type="checkbox" class="page-select" data-id="${esc(page.id)}" aria-label="Select ${esc(page.title)}"><a href="#/p/${esc(page.id)}">${esc(page.title)}</a><span class="muted">${page.presentation ? 'Presentation' : page.deliverable ? 'Document' : 'Note'} · ${esc(page.workstream_name)} · ${esc(lastUpdatedLabel(page.updated_at))}</span></div>`;
  const deliverables = data.pages.filter(page => page.deliverable);
  $('#deliverablesCard').hidden = !deliverables.length;
  $('#workspaceDeliverables').innerHTML = deliverables.map(pageRow).join('');
  const entries = [...data.pages.filter(page => !page.pinned && !page.deliverable).map(page => ({ time: page.updated_at || page.created_at || 0, html: pageRow(page) })),
    ...data.meetings.map(meeting => ({ time: meeting.rec_started_at || meeting.start_ts || meeting.created_at || 0,
      html: `<div class="workspace-entry${meeting.unread ? ' unread' : ''}"><a href="#/m/${esc(meeting.id)}">${meeting.unread ? '<span class="unread-dot" aria-label="Unread"></span>' : ''}${esc(meeting.title)}</a><span class="muted">Meeting · ${esc(meeting.workstream_name)} · ${esc(meeting.status)} · ${esc(lastUpdatedLabel(meeting.notes_updated_at ?? meeting.rec_started_at ?? meeting.start_ts ?? meeting.created_at))}</span></div>` }))].sort((a, b) => b.time - a.time);
  const pinned = data.pages.filter(page => page.pinned && !page.deliverable).map(pageRow).join('');
  $('#workspaceNotes').innerHTML = (pinned ? `<div class="pinned-notes"><h3>Pinned</h3>${pinned}</div>` : '') + (entries.map(entry => entry.html).join('') || (!pinned ? '<p class="muted">No notes yet.</p>' : ''));
  bindPageBulk(data, key);
  $('#workspaceTodos').append(todo.el); await todoLoad(); todoRenderItems(); todoRenderSuggested();
}
// Multi-select Notes/Documents and move them to another workstream (one revisioned PUT each).
function bindPageBulk(data, key) {
  const bar = $('#pageBulk'); if (!bar) return;
  const boxes = () => [...view.querySelectorAll('.page-select')];
  const selected = () => [...new Set(boxes().filter(box => box.checked).map(box => box.dataset.id))];
  const refresh = () => {
    const ids = selected(); bar.hidden = !ids.length;
    $('#pageBulkCount').textContent = `${ids.length} selected`;
    for (const box of boxes()) box.checked = ids.includes(box.dataset.id);
  };
  bar.parentElement.addEventListener('change', event => {
    if (!event.target.classList?.contains('page-select')) return;
    for (const box of boxes()) if (box.dataset.id === event.target.dataset.id) box.checked = event.target.checked;
    refresh();
  });
  $('#pageBulkStream').value = key;
  $('#pageBulkClear').onclick = () => { for (const box of boxes()) box.checked = false; refresh(); };
  $('#pageBulkMove').onclick = async () => {
    const target = $('#pageBulkStream').value, ids = selected();
    const button = $('#pageBulkMove'); button.disabled = true;
    const failed = [];
    for (const id of ids) {
      const endpoint = `/api/note-pages/${encodeURIComponent(id)}`;
      try {
        if (!await MNEditor.finishAll()) throw new Error('Unsaved edits');
        const latest = await api(endpoint);
        if (latest.workstream_id !== target)
          await api(endpoint, { method: 'PUT', body: { base_revision: latest.revision, fields: { workstream_id: target } } });
      } catch (error) { failed.push((data.pages.find(page => page.id === id)?.title || id) + ': ' + error.message); }
    }
    button.disabled = false;
    if (failed.length) alertErr(new Error(`Moved ${ids.length - failed.length} of ${ids.length}. Not moved: ${failed.join('; ')}`));
    await workspaceHome(key);
  };
  refresh();
}

async function notePage(key) {
  const epoch = ++workspaceUI.epoch; disposeEditors(); await loadStreams();
  const endpoint = `/api/note-pages/${encodeURIComponent(key)}`;
  const document = await api(endpoint); if (epoch !== workspaceUI.epoch) return;
  workspaceUI.scope = null;
  view.dataset.tab = 'note-page';
  view.innerHTML = `<section class="card"><div class="row"><a id="noteBack" href="#/w/${esc(document.workstream_id)}">Workstream</a>
    <div class="actions"><label><input id="pageDeliverable" type="checkbox"> Deliverable</label><label title="Shown as landscape slides; each heading starts a new slide"><input id="pagePresentation" type="checkbox"> Presentation</label><button id="pagePresent" class="primary" hidden>Present</button><label><input id="pagePinned" type="checkbox"> Pinned</label></div></div>
    <p id="pageUpdated" class="muted"></p>
    <label>Title <input id="pageTitle" class="text"></label><label>Pin order <input id="pinOrder" type="number" min="0" max="100000"></label>
    <label>Workstream <select id="pageAssignment">${streamOptions(document.workstream_id)}</select></label><section id="pageDeck" class="deck" aria-label="Google Slides deck" hidden></section><div id="pageEditor"></div>
    <section id="documentEndnotes" class="document-endnotes" data-ref="page:${esc(key)}" aria-label="Endnotes and sources consulted" hidden></section>
    <button id="pageExport">Download Markdown</button><button id="pagePublish">Publish to Google Docs</button><div id="pagePublishPanel" class="publish-panel" hidden></div><div id="pageReferences"></div></section>`;
  referencePanel($('#pageReferences'), 'page:' + key);
  const updatedLabel = $('#pageUpdated');
  const controller = bindEditor($('#pageEditor'), { key: `page:${key}`, document,
    save: (value, revision) => api(endpoint, { method: 'PUT', body: { base_revision: revision, fields: { title: value.title, body: value.body, workstream_id: value.workstream_id, pinned: !!value.pinned, deliverable: !!value.deliverable, presentation: !!value.presentation, pin_order: value.pin_order } } }),
    onFinish: value => api(endpoint + '/finish', { method: 'POST', body: { base_revision: value.revision } }),
    onReload: value => applyMetadata(value),
    changed: session => {
      updatedLabel.textContent = lastUpdatedLabel(session.remote.updated_at);
      // Unsaved typing holds a server lease so a chat agent apply is refused (Step 5).
      if (session.dirty && !session.activityFlight && session.activityRevision !== session.remote.revision + ':' + Math.floor(Date.now() / 30000)) {
        session.activityRevision = session.remote.revision + ':' + Math.floor(Date.now() / 30000);
        session.activityFlight = api(`/api/chat/pages/${encodeURIComponent(key)}/activity`, { method: 'POST', body: { base_revision: session.remote.revision } })
          .catch(() => {}).finally(() => { session.activityFlight = null; });
      }
    } });
  const session = controller.session;
  workspaceUI.chatEditor = { ref: 'page:' + key, controller };
  // Drafts retained before this flag existed must not clear an existing classification.
  session.document.deliverable ??= document.deliverable;
  session.document.presentation ??= document.presentation;
  const applyMetadata = value => {
    $('#pageAssignment').value = value.workstream_id;
    $('#pageDeliverable').checked = !!value.deliverable;
    $('#pagePresentation').checked = !!value.presentation;
    $('#pagePresent').hidden = !value.presentation;
    $('#pageTitle').value = value.title; $('#pagePinned').checked = !!value.pinned; $('#pinOrder').value = value.pin_order;
  };
  applyMetadata(session.document);
  $('#pageTitle').closest('section').onkeydown = event => {
    if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === 's') {
      event.preventDefault(); event.stopPropagation(); session.finish();
    }
  };
  $('#pageAssignment').onchange = event => session.edit({ workstream_id: event.target.value });
  $('#pageTitle').oninput = event => session.edit({ title: event.target.value });
  $('#pageDeliverable').onchange = event => session.edit({ deliverable: event.target.checked });
  $('#pagePresentation').onchange = event => {
    session.edit(event.target.checked ? { presentation: true, deliverable: true } : { presentation: false });
    $('#pagePresent').hidden = !event.target.checked; if (event.target.checked) $('#pageDeliverable').checked = true;
  };
  // Presentations: the Google Slides deck is the master copy once linked; the outline seeds it.
  let deckPanel = null;
  const showDeck = on => {
    $('#pageDeck').hidden = !on;
    if (on && !deckPanel && window.MNDeck) deckPanel = window.MNDeck.mount($('#pageDeck'), key, api, esc, linked => {
      $('#pageEditor').hidden = linked; $('#pagePresent').hidden = linked || !$('#pagePresentation').checked;
    });
  };
  showDeck(!!document.presentation);
  $('#pagePresentation').addEventListener('change', event => showDeck(event.target.checked));
  $('#pagePresent').onclick = () => window.MNSlides.open(session.document.body, session.document.title || 'Presentation', MNEditor.render);
  $('#pagePinned').onchange = event => session.edit({ pinned: event.target.checked });
  $('#pinOrder').onchange = event => { if (event.target.validity.valid) session.edit({ pin_order: Number(event.target.value) }); };
  $('#noteBack').onclick = async event => {
    event.preventDefault();
    if (await session.finish()) location.hash = `#/w/${session.document.workstream_id}`;
  };
  // Step 7: explicit publish; flushes via the same DraftSession finish first.
  if (window.MNPublish) MNPublish.attach({ document: documentGlobal(), button: $('#pagePublish'), panel: $('#pagePublishPanel'), ref: 'page:' + key, finish: () => session.finish(), request: api });
  $('#pageExport').onclick = async () => {
    if ((session.dirty || session.saving) && !await session.save()) return;
    try {
      const data = await api(endpoint + '/export');
      const link = documentGlobal().createElement('a'); const url = URL.createObjectURL(new Blob([data.markdown], { type: 'text/markdown' }));
      link.href = url; link.download = `note-page-${key}.md`; link.click(); URL.revokeObjectURL(url);
    } catch (error) { alertErr(error); }
  };
}
async function referencePanel(element, ref) {
  element.setAttribute('aria-label', 'Document links and backlinks');
  const title = document.createElement('h3'); title.textContent = 'Links and backlinks';
  const refresh = document.createElement('button'); refresh.type = 'button'; refresh.textContent = 'Refresh links';
  const content = document.createElement('div'); content.setAttribute('role', 'status'); element.replaceChildren(title, refresh, content);
  let sequence = 0;
  const load = async () => {
    const request = ++sequence; content.textContent = 'Loading links...';
    try {
      const data = await api('/api/context-refs/resolve?ref=' + encodeURIComponent(ref));
      if (request !== sequence || !element.isConnected) return;
      content.replaceChildren();
      for (const [label, entries, field] of [['Links', data.links, 'target'], ['Backlinks', data.backlinks, 'source']]) {
        const heading = document.createElement('strong'); heading.textContent = label; content.append(heading);
        const list = document.createElement('ul');
        for (const entry of entries) {
          const resource = entry[field], row = document.createElement('li');
          const link = document.createElement('a'); link.href = resource.href;
          link.textContent = `${resource.title}${resource.availability === 'missing' ? ' (missing)' : resource.archived ? ' (archived)' : ''}`;
          row.append(link); list.append(row);
        }
        if (!entries.length) { const row = document.createElement('li'); row.textContent = 'None'; list.append(row); }
        content.append(list);
      }
    } catch { if (request === sequence && element.isConnected) content.textContent = 'Could not load links. Refresh to retry.'; }
  };
  refresh.onclick = load; load();
}

async function openContextRef(ref) {
  const destination = location.hash;
  const data = await api('/api/context-refs/resolve?ref=' + encodeURIComponent(ref));
  if (location.hash !== destination) return;
  const resource = data.resource;
  if (['resource', 'client', 'concept', 'person', 'workstream'].includes(resource.kind) && resource.availability !== 'missing') {
    const kind = resource.kind === 'workstream' ? 'w' : resource.kind;
    history.replaceState(null, '', '#/' + kind + '/' + encodeURIComponent(resource.ref.split(':')[1]));
    renderedHash = location.hash; route(); return;
  }
  if (resource.kind === 'todo' && resource.availability !== 'missing') {
    history.replaceState(null, '', '#/task/' + encodeURIComponent(resource.ref.split(':')[1]));
    renderedHash = location.hash; route(); return;
  }
  if (resource.historical && resource.historical_body) {
    view.replaceChildren();
    const label = document.createElement('p'); label.textContent = 'Immutable historical block - revision ' + resource.historical_revision;
    view.append(label, MNEditor.render(resource.historical_body));
    window.dispatchEvent(new CustomEvent('mn:route-success', { detail: { target: null } }));
    const link = document.createElement('a'); link.href = '#/m/' + encodeURIComponent(resource.ref.split(':')[1]); link.textContent = 'Open current document and history'; view.append(link); return;
  }
  if (!resource.navigation_url || resource.availability === 'missing') {
    view.textContent = `Unavailable reference: ${resource.title}. The historical reference is retained.`; return;
  }
  if (/^#\/(?:m|p|w)\//.test(resource.navigation_url) || resource.navigation_url === '#/tasks') {
    history.replaceState(null, '', resource.navigation_url); renderedHash = location.hash; route();
  } else {
    view.replaceChildren();
    const label = document.createElement('p'); label.textContent = 'Retained Slack evidence only; a complete thread has not been fetched.';
    const link = document.createElement('a'); link.textContent = 'Open retained Slack source';
    if (MNEditor.safeUrl(resource.navigation_url) && resource.navigation_url.startsWith('https://')) {
      link.href = resource.navigation_url; link.target = '_blank'; link.rel = 'noopener noreferrer';
    }
    view.append(label, link);
  }
}

const documentGlobal = () => window.document;

// Task state is not part of the replace-all TODO array. Textarea plan drafts use
// the shared retained-draft protocol; polling never remounts the fields/undo stack.
let taskUI = null;
function disposeTaskWorkspace() {
  if (!taskUI) return;
  taskUI.disposed = true; clearTimeout(taskUI.timer); taskUI.untrack?.(); taskUI = null;
}
const taskActiveRuns = new Set(['requested', 'starting', 'running', 'awaiting_approval', 'cancelling']);
const taskActiveJobs = new Set(['queued', 'running']);
function taskLink(resource, label) {
  const link = document.createElement('a'); link.textContent = label || resource.title || resource.ref;
  const href = resource.href;
  if (MNEditor.internalRef(href)) link.href = href;
  else if (MNEditor.safeUrl(href) && /^https?:/.test(href)) {
    link.href = href; link.target = '_blank'; link.rel = 'noopener noreferrer';
  }
  return link;
}
function taskPlanDocument(state) {
  return { revision: state.revision, snapshot_hash: state.snapshot_hash,
    planText: state.plan ? JSON.stringify(state.plan.plan, null, 2) : '', feedback: '' };
}
async function taskWorkspace(id) {
  // Async verification starts quickly; status and every task request stay bounded.
  const api = boundedRequest;
  const epoch = ++workspaceUI.epoch; disposeEditors(); disposeTaskWorkspace();
  const ui = taskUI = { id, epoch, disposed: false, busy: false, events: [], after: 0 };
  const alive = () => taskUI === ui && !ui.disposed && epoch === workspaceUI.epoch;
  const endpoint = '/api/todos/' + encodeURIComponent(id);
  view.dataset.tab = 'task'; view.innerHTML = '<section class="card" role="status">Loading task workspace...</section>';
  try {
    await todoAwaitSaved(); await todoRefresh(); if (!alive()) return;
    const [detail, manifest, plan, job, availability] = await Promise.all([
      api(endpoint + '/detail'), api(endpoint + '/context'), api(endpoint + '/plan'),
      api(endpoint + '/plan/generation'), api('/api/task-execution/availability')]);
    if (!alive()) return;
    Object.assign(ui, { detail, manifest, plan, job, availability, attachments: detail.attached_context });
  } catch (error) {
    if (alive()) {
      view.innerHTML = '<section class="card"><a href="#/tasks">Back to TODOs</a><p role="alert"></p><button>Retry task workspace</button></section>';
      $('p', view).textContent = error.message; $('button', view).onclick = () => taskWorkspace(id);
    }
    return;
  }
  view.innerHTML = `<section class="card task-workspace" aria-label="Task workspace">
    <div class="row"><a href="#/tasks">Back to TODOs</a><h2 tabindex="-1" id="taskHeading"></h2></div>
    <nav class="task-stages" aria-label="Task workflow"><a href="#contextHeading" data-stage="contextHeading">1 Prepare</a><a href="#planHeading" data-stage="planHeading">2 Review</a><a href="#runHeading" data-stage="runHeading">3 Run</a><a href="#resultsHeading" data-stage="resultsHeading">4 Results</a></nav>
    <div class="task-next"><p id="taskNextState" role="status"></p><button id="taskNext" class="primary">Next action</button></div>
    <p id="taskError" role="alert"></p>
    <label>Title<input id="taskTitle" class="text" maxlength="500"></label>
    <label>Description<textarea id="taskDescription" rows="3"></textarea></label>
    <div class="row"><button id="taskSave">Save task</button><span id="taskSaveState" role="status"></span></div>
    <details id="taskEvidence"><summary>Retained evidence (server-owned)</summary><pre></pre></details>
    <section aria-labelledby="contextHeading"><h3 id="contextHeading" tabindex="-1">Prepare</h3>
      <h4>Origins (immutable)</h4><ul id="taskOrigins"></ul>
      <h4>Attached context</h4><ul id="taskAttachments"></ul><button id="taskAttach">Attach local context</button>
      <div id="taskPicker" hidden role="group" aria-label="Context link picker"><label>Search notes and meetings<input type="search" maxlength="200"></label><button id="pickerClose">Close picker</button><p role="status"></p><div class="picker-results"></div></div>
      <div id="attachmentConflict" hidden><p role="alert">Context changed elsewhere. Your proposed attachments are retained.</p><button id="attachmentReload">Reload server attachments</button><button id="attachmentKeep">Keep proposed attachments and retry</button></div>
      <h4>Backlinks (navigation only)</h4><ul id="taskBacklinks"></ul>
      <details><summary>Full readable context and resource links</summary><button id="taskReadable">Read task context manifest</button><ul id="taskResources"></ul><p id="taskCoverage"></p></details>
      <div id="taskResource" hidden><h4>Readable resource</h4><p role="status"></p><pre tabindex="0"></pre><button id="resourceClose">Close readable resource</button></div>
      <p id="contextPreparationStatus" role="status">Checking preparation coverage...</p>
      <details id="contextScope"><summary>Source scope and preparation coverage</summary>
        <p class="muted">Select attached sources for authenticated reads before planning. Discovery does not grant neighbor bodies. New sources during execution require refresh and reapproval.</p>
        <label><input type="checkbox" id="contextDrive"> Read selected Google Drive sources</label>
        <label><input type="checkbox" id="contextSlack"> Read selected linked Slack threads</label>
        <div id="contextSources"></div><div class="row"><button id="scopeSave">Save source scope</button>
        <button id="contextPrepare">Prepare / pin context</button><button id="contextResume">Resume bounded retrieval</button></div>
        <ul id="contextPreparationCoverage"></ul>
      </details>
      <button id="contextRefresh">Refresh context and plan status</button>
    </section>
    <section aria-labelledby="planHeading"><h3 id="planHeading" tabindex="-1">Review</h3><p id="taskPlanState" role="status"></p>
      <div id="taskPlanReview" aria-label="Readable plan"></div>
      <details id="planAdvanced"><summary>Advanced: edit exact plan JSON</summary>
      <p class="muted">Structured JSON: goal, steps, proposed_reads, proposed_changes, outputs, dependencies, questions, citations, outward_actions. Citations require current resource hashes. Generation uses bounded excerpts, not complete source coverage.</p>
      <label>Editable plan JSON<textarea id="taskPlan" rows="12" spellcheck="false" aria-describedby="taskPlanSaveState"></textarea></label></details>
      <label>Feedback for replanning<textarea id="taskFeedback" rows="2" maxlength="4000"></textarea></label>
      <p id="taskPlanSaveState" role="status"></p>
      <div class="row task-controls"><button id="planGenerate">Plan it</button><button id="planSave">Save plan</button><button id="planApprove">Approve saved plan</button><button id="planDiscard">Discard plan</button></div>
      <div id="planConflict" hidden><p>Conflict: local draft retained. Review the latest context before retrying; stale citations must be updated explicitly.</p><button id="planReload">Reload server (discard local draft)</button><button id="planKeep">Keep draft against latest context</button></div>
    </section>
    <section aria-labelledby="runHeading"><h3 id="runHeading" tabindex="-1">Run</h3><p id="executionReason" role="status"></p>
      <p class="muted">Local drafting/planning only: bounded .md, .txt, .json and .csv outputs. No shell, network actions, uploads, sends or automatic note edits. Verify may open sign-in only when you click it; readiness expires after one hour or server restart. Execute may open sign-in only when you explicitly allow it for that run. Consent covers one initial attempt, never a restart or retry. Each exact draft needs its own approval. Task completion remains manual.</p>
      <label><input id="runAllowLogin" type="checkbox"> Allow browser sign-in for this run if needed</label>
      <div class="row"><button id="runtimeVerify">Verify / start runtime (may open sign-in)</button><button id="runtimeVerifyCancel" hidden>Cancel verification</button><button id="taskExecute" aria-describedby="executionReason">Execute</button><button id="runCancel" hidden>Cancel run</button></div>
      <p id="runtimeVerifyState" role="status"></p><p id="runState" role="status"></p><div id="runPermissions"></div>
    </section><section aria-labelledby="resultsHeading"><h3 id="resultsHeading" tabindex="-1">Results</h3><p id="resultSummary">No run yet. Outputs require saved receipts; completion stays manual.</p><section aria-label="Local draft outputs"><h4>Saved outputs</h4><ul id="runDeliverables"></ul><pre id="draftRead" hidden tabindex="0" aria-label="Exact local draft content"></pre></section><details id="runDiagnostics"><summary>Advanced: events and exact receipts</summary><pre id="runOutput" tabindex="0" aria-label="Run output and events"></pre></details>
    </section></section>`;
  const root = $('.task-workspace', view), field = selector => $(selector, root);
  const showError = error => { if (alive()) field('#taskError').textContent = error.message || String(error); };
  const action = async callback => {
    if (ui.busy || !alive()) return;
    ui.busy = true; field('#taskError').textContent = ''; controls();
    try { await callback(); } catch (error) { showError(error); }
    finally { ui.busy = false; if (alive()) controls(); }
  };
  const applyDraft = () => {
    // Do not reset native textarea undo/selection after save or polling.
    for (const [selector, value] of [['#taskPlan', ui.session.document.planText]]) {
      if (field(selector).value !== value) field(selector).value = value;
    }
  };
  ui.session = new MNEditor.DraftSession({ key: 'task-plan:' + id, autosave: false, document: taskPlanDocument(ui.plan),
    save: async (draft, revision) => {
      await todoAwaitSaved();
      if (!alive()) throw new Error('Task workspace closed. Plan draft retained.');
      let parsed; try { parsed = JSON.parse(draft.planText); } catch { throw new Error('Plan must be valid JSON. Draft retained.'); }
      try {
        const result = await api(endpoint + '/plan', { method: 'PUT', body: {
          base_revision: revision, expected_snapshot_hash: draft.snapshot_hash, plan: parsed } });
        ui.plan = result;
        return { ...taskPlanDocument(result), planText: draft.planText, feedback: draft.feedback };
      } catch (error) {
        if (error.status === 409 && error.data?.document?.snapshot_hash) {
          ui.plan = error.data.document; error.data.document = taskPlanDocument(ui.plan);
        }
        throw error;
      }
    }, changed: () => { if (alive()) controls(); } });
  ui.untrack = MNEditor.track(ui.session);
  if (ui.session.recovered && ui.session.document.snapshot_hash !== ui.plan.snapshot_hash) ui.session.conflict = taskPlanDocument(ui.plan);
  applyDraft();
  function controls() {
    const session = ui.session, busy = ui.busy || session.saving;
    field('#taskHeading').textContent = ui.detail.task.title;
    field('#taskPlanState').textContent = `Plan: ${ui.plan.state}${ui.plan.plan ? ' - saved revision ' + ui.plan.plan.revision : ''}. Generation: ${ui.job.state}${ui.job.error ? ' - ' + ui.job.error : ''}`;
    field('#taskPlanSaveState').textContent = session.conflict ? 'Conflict - draft retained.' : session.error ? session.error : session.saving ? 'Saving plan...' : session.dirty ? 'Unsaved local draft (retained)' : 'Saved plan acknowledged';
    field('#planConflict').hidden = !session.conflict;
    field('#planSave').disabled = busy || !!session.conflict || !session.dirty;
    field('#planApprove').disabled = busy || !!session.conflict || !ui.plan.plan || !ui.plan.fresh || taskActiveJobs.has(ui.job.state);
    field('#planGenerate').disabled = busy || !!session.conflict || taskActiveJobs.has(ui.job.state);
    field('#planGenerate').textContent = ui.plan.plan ? 'Replan with feedback' : 'Plan it';
    field('#planDiscard').disabled = busy || !ui.plan.plan;
    field('#planReload').disabled = field('#planKeep').disabled = busy;
    const expired = ui.availability.expires_at && Date.now() >= ui.availability.expires_at * 1000;
    field('#executionReason').textContent = expired || ui.availability.expired ? 'Runtime proof expired. Explicit verification retry required.' : ui.availability.available === true ? 'Runtime ready for local drafting; fresh plan approval required. Expires ' + new Date(ui.availability.expires_at * 1000).toLocaleTimeString() : ui.availability.reason || 'Execution availability could not be verified; execution disabled.';
    const verifying = ui.verification?.state === 'running';
    field('#runtimeVerify').disabled = busy || verifying || taskActiveRuns.has(ui.run?.state);
    field('#runtimeVerifyCancel').hidden = !verifying;
    field('#runtimeVerifyCancel').disabled = busy;
    field('#runtimeVerifyState').textContent = verifying ? 'Verifying synthetic runtime; complete any sign-in. No private task submitted.' : ui.verification ? 'Verification: ' + ui.verification.state + (ui.verification.result?.reason ? ' - ' + ui.verification.result.reason : '') : '';
    const loginRequired = ui.availability.auth_requirements?.run_specific_consent_required === true;
    if (!expired && ui.availability.available === true && loginRequired) field('#executionReason').textContent += ' Browser sign-in may be needed; select the run-specific consent checkbox to Execute.';
    field('#runAllowLogin').disabled = busy || verifying || taskActiveRuns.has(ui.run?.state);
    field('#taskExecute').disabled = busy || verifying || expired || (loginRequired && !field('#runAllowLogin').checked) || ui.availability.available !== true || !ui.plan.ready || session.dirty || !!session.conflict || todo.dirty || todo.saving || taskActiveRuns.has(ui.run?.state) || !!ui.attachmentConflict;
    for (const selector of ['#scopeSave', '#contextPrepare', '#contextResume']) {
      field(selector).disabled = busy || taskActiveRuns.has(ui.run?.state) || taskActiveJobs.has(ui.job.state)
        || (selector === '#contextResume' && (!ui.preparation?.package || !ui.preparation?.fresh));
    }
    field('#contextScope').querySelectorAll('input').forEach(input => { input.disabled = busy || taskActiveRuns.has(ui.run?.state); });
    field('#taskSave').disabled = ui.busy; field('#taskAttach').disabled = ui.busy || !!ui.attachmentConflict;
    field('#taskAttachments').querySelectorAll('button').forEach(button => { button.disabled = ui.busy || !!ui.attachmentConflict; });
    field('#taskSaveState').textContent = todo.failed ? 'Task save failed' : todo.saving ? 'Saving task...' : todo.dirty ? 'Unsaved task changes' : 'Task saves acknowledged';
    if (ui.run) renderRun();
    renderPlanReview(); nextAction();
  }
  function renderPlanReview() {
    const panel = field('#taskPlanReview');
    const signature = ui.session.document.planText;
    if (panel.dataset.planText === signature) return;
    panel.dataset.planText = signature; panel.replaceChildren();
    let plan;
    try { plan = signature ? JSON.parse(signature) : null; } catch {
      panel.textContent = 'Plan JSON is invalid. Open Advanced to repair the retained draft before review.'; return;
    }
    if (!plan || typeof plan !== 'object') { panel.textContent = 'Prepare context, then generate a plan to review.'; return; }
    const goal = document.createElement('p'); goal.textContent = typeof plan.goal === 'string' ? plan.goal : 'No goal'; panel.append(goal);
    for (const [key, label] of [['steps', 'Steps'], ['proposed_reads', 'Sources to read'], ['proposed_changes', 'Proposed changes'], ['outputs', 'Expected outputs'], ['dependencies', 'Dependencies'], ['questions', 'Open questions'], ['outward_actions', 'Outward actions'], ['citations', 'Source citations']]) {
      const group = document.createElement('section'), heading = document.createElement('h4'); heading.textContent = label; group.append(heading);
      const entries = Array.isArray(plan[key]) ? plan[key] : [];
      const list = document.createElement(key === 'steps' ? 'ol' : 'ul');
      for (const entry of entries) {
        const row = document.createElement('li');
        row.textContent = typeof entry === 'string' ? entry : key === 'citations' && entry?.ref ? entry.ref : JSON.stringify(entry);
        if (key === 'citations' && entry && typeof entry === 'object') {
          const detail = document.createElement('details'), summary = document.createElement('summary'), text = document.createElement('pre');
          summary.textContent = 'Exact citation'; text.textContent = JSON.stringify(entry, null, 2); detail.append(summary, text); row.append(detail);
        }
        list.append(row);
      }
      if (!entries.length) { const row = document.createElement('li'); row.textContent = 'None'; list.append(row); }
      group.append(list); panel.append(group);
    }
  }
  function nextAction() {
    let target, text;
    if (ui.session.conflict || ui.attachmentConflict) { target = ui.session.conflict ? '#planKeep' : '#attachmentKeep'; text = 'Resolve the retained conflict before continuing.'; }
    else if (taskActiveRuns.has(ui.run?.state)) { target = ui.run.state === 'awaiting_approval' ? '#runPermissions button' : '#runCancel'; text = ui.run.state === 'awaiting_approval' ? 'Review the exact pending operation below.' : 'Run in progress. You can cancel; completion remains manual.'; }
    else if (taskActiveJobs.has(ui.job.state)) { text = 'Preparing plan. Wait for the saved result.'; }
    else if (ui.run?.receipt && !ui.session.dirty && ui.plan.ready) { target = '#resultsHeading'; text = 'Review saved outputs and exact receipts. Mark the task complete manually in TODOs.'; }
    else if (ui.preparation?.scope.source_refs.length && !ui.preparation.fresh) { target = '#contextPrepare'; text = 'Prepare the selected source versions before planning.'; }
    else if (ui.session.dirty) { target = '#planSave'; text = 'Save your retained plan edits before approval.'; }
    else if (!ui.plan.plan) { target = '#planGenerate'; text = 'Choose source scope if needed, prepare context, then generate a plan.'; }
    else if (!ui.plan.fresh) { target = '#contextRefresh'; text = 'Plan context changed. Refresh and review before reapproval.'; }
    else if (!ui.plan.ready) { target = '#planApprove'; text = 'Review the saved plan and approve this exact revision.'; }
    else if (ui.availability.available !== true || (ui.availability.expires_at && ui.availability.expires_at * 1000 <= Date.now())) { target = '#runtimeVerify'; text = 'Verify runtime explicitly before running. This may open sign-in.'; }
    else if (ui.availability.auth_requirements?.run_specific_consent_required && !field('#runAllowLogin').checked) { target = '#runAllowLogin'; text = 'Choose browser sign-in consent for this run if you want to continue.'; }
    else { target = '#taskExecute'; text = 'Run the approved plan. Every exact operation retains its own approval.'; }
    const button = field('#taskNext'), original = target ? field(target) : null;
    field('#taskNextState').textContent = text;
    button.hidden = !original; button.disabled = !original || original.disabled;
    button.textContent = target === '#runAllowLogin' ? 'Review run consent' : target === '#resultsHeading' ? 'Review results' : original?.textContent || 'Next action';
    button.onclick = () => {
      if (!original || original.disabled) return;
      const disclosure = original.closest('details'); if (disclosure) disclosure.open = true;
      original.scrollIntoView?.({ block: 'center' }); original.focus({ preventScroll: true });
      if (!['#runAllowLogin', '#runPermissions button', '#planKeep', '#attachmentKeep', '#resultsHeading'].includes(target)) original.click();
    };
    for (const link of root.querySelectorAll('[data-stage]')) link.setAttribute('aria-current', link.dataset.stage === (taskActiveRuns.has(ui.run?.state) ? 'runHeading' : !ui.plan.plan ? 'contextHeading' : !ui.plan.ready ? 'planHeading' : ui.run?.receipt ? 'resultsHeading' : 'runHeading') ? 'step' : 'false');
  }
  for (const link of root.querySelectorAll('[data-stage]')) link.onclick = event => {
    event.preventDefault(); const heading = field('#' + link.dataset.stage); heading.scrollIntoView?.({ block: 'start' }); heading.focus({ preventScroll: true });
  };
  let draftReading = null;
  const draftEdit = () => {
    ui.session.edit({ planText: field('#taskPlan').value, feedback: field('#taskFeedback').value });
    // The session's explicit-save mode also covers in-flight completions.
  };
  field('#taskPlan').oninput = draftEdit;
  const feedbackKey = 'task-feedback:' + id;
  try { field('#taskFeedback').value = localStorage.getItem(feedbackKey) || ui.session.document.feedback || ''; } catch { /* retain in textarea */ }
  field('#taskFeedback').oninput = () => {
    try { localStorage.setItem(feedbackKey, field('#taskFeedback').value); }
    catch { showError(new Error('Feedback draft storage unavailable. Keep this page open.')); }
  };
  root.onkeydown = event => {
    if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === 's') {
      event.preventDefault(); event.stopPropagation(); action(async () => { await todoAwaitSaved(); if (ui.session.dirty) await ui.session.finish(); });
    }
  };
  ui.syncTask = () => {
    if (!alive()) return;
    const task = todo.items.find(item => item.id === id);
    if (!task) { showError(new Error('Task no longer exists in the full TODO list. Reload before editing.')); return; }
    ui.detail.task = structuredClone(task);
    for (const [selector, name] of [['#taskTitle', 'title'], ['#taskDescription', 'body']]) {
      if (field(selector).value !== task[name]) field(selector).value = task[name];
    }
    controls();
  };
  ui.syncTask();
  for (const [selector, name] of [['#taskTitle', 'title'], ['#taskDescription', 'body']]) field(selector).oninput = event => {
    const task = todo.items.find(item => item.id === id);
    if (!task) { showError(new Error('Task no longer exists in the full TODO list. Reload before editing.')); return; }
    task[name] = event.target.value; todoEdited(); controls();
  };
  field('#taskSave').onclick = () => action(async () => { await todoAwaitSaved(); await refresh(); });
  field('#taskEvidence pre').textContent = JSON.stringify(ui.detail.evidence || {}, null, 2);
  function listResources(selector, resources, removable = false) {
    const list = field(selector); list.replaceChildren();
    for (const resource of resources) {
      const row = document.createElement('li'); row.append(taskLink(resource));
      const status = document.createElement('span'); status.textContent = ` (${resource.availability || 'unresolved'}${resource.archived ? ', archived' : ''})`; row.append(status);
      if (removable) {
        const remove = document.createElement('button'); remove.textContent = 'Remove'; remove.disabled = ui.busy || !!ui.attachmentConflict;
        remove.setAttribute('aria-label', 'Remove attached context: ' + resource.title);
        remove.onclick = () => changeAttachments(ui.attachments.attachments.filter(item => item.ref !== resource.requested_ref)); row.append(remove);
      }
      list.append(row);
    }
    if (!resources.length) { const row = document.createElement('li'); row.textContent = 'None'; list.append(row); }
  }
  function renderContext() {
    listResources('#taskOrigins', ui.detail.origin);
    listResources('#taskBacklinks', ui.detail.backlinks.map(item => item.source));
    listResources('#taskAttachments', ui.attachments.attachments.map(item => {
      const resource = ui.manifest.resources.find(resource => resource.requested_ref === item.ref);
      return { ...resource, requested_ref: item.ref, ref: item.ref, href: '#/ref/' + item.ref, title: item.label || resource?.title || item.ref };
    }), true);
    const list = field('#taskResources'); list.replaceChildren();
    for (const resource of ui.manifest.resources) {
      const row = document.createElement('li'); row.append(taskLink(resource));
      const label = document.createElement('span'); label.textContent = ' - ' + resource.coverage; row.append(label);
      const read = document.createElement('button'); read.textContent = 'Read full resource';
      read.onclick = () => readResource(resource); row.append(read); list.append(row);
    }
    field('#taskCoverage').textContent = `${ui.manifest.coverage}. Omissions: ${JSON.stringify(ui.manifest.omissions)}. Slack evidence is not a complete thread.`;
    field('#attachmentConflict').hidden = !ui.attachmentConflict;
  }
  async function refresh() {
    await todoRefresh(); if (!alive()) return;
    const [detail, manifest, plan] = await Promise.all([api(endpoint + '/detail'), api(endpoint + '/context'), api(endpoint + '/plan')]);
    if (!alive()) return;
    ui.detail = detail; ui.manifest = manifest; ui.plan = plan;
    if (!ui.attachmentConflict) ui.attachments = detail.attached_context;
    const session = ui.session;
    if (session.dirty && (session.remote.revision !== plan.revision || session.document.snapshot_hash !== plan.snapshot_hash)) {
      session.conflict = taskPlanDocument(plan); session.retain();
    } else if (!session.dirty && !session.saving) {
      session.remote = taskPlanDocument(plan); session.document = structuredClone(session.remote); applyDraft();
    }
    ui.syncTask(); renderContext(); controls();
  }
  async function changeAttachments(attachments) {
    return action(async () => {
      await todoAwaitSaved();
      try {
        ui.attachments = await api(endpoint + '/context', { method: 'PUT', body: { base_revision: ui.attachments.revision, attachments } });
        ui.attachmentConflict = null; localStorage.removeItem(attachmentKey); await refresh();
      } catch (error) {
        if (error.status === 409 && error.data?.document?.attachments) {
          ui.attachmentConflict = { proposed: attachments, server: error.data.document };
          try { localStorage.setItem(attachmentKey, JSON.stringify(attachments)); } catch { /* draft remains in memory */ }
          renderContext();
        }
        throw error;
      }
    });
  }
  const attachmentKey = 'task-attachments:' + id;
  try {
    const proposed = JSON.parse(localStorage.getItem(attachmentKey));
    if (Array.isArray(proposed)) ui.attachmentConflict = { proposed, server: ui.attachments };
  } catch { /* invalid local recovery never changes server origins */ }
  field('#attachmentReload').onclick = () => action(async () => {
    if (!confirm('Discard proposed local attachment changes?')) return;
    localStorage.removeItem(attachmentKey); ui.attachmentConflict = null; await refresh();
  });
  field('#attachmentKeep').onclick = () => {
    const { proposed, server } = ui.attachmentConflict; ui.attachments = server; changeAttachments(proposed);
  };
  let pickerSequence = 0;
  const picker = field('#taskPicker'), pickerInput = $('input', picker);
  const closePicker = () => { pickerSequence++; picker.hidden = true; field('#taskAttach').focus(); };
  field('#pickerClose').onclick = closePicker;
  picker.onkeydown = event => {
    if (event.key === 'Escape') { event.preventDefault(); closePicker(); }
    if (['ArrowDown', 'ArrowUp'].includes(event.key)) {
      const choices = [...picker.querySelectorAll('.picker-results button')];
      if (choices.length) { event.preventDefault(); const at = choices.indexOf(document.activeElement); choices[(at + (event.key === 'ArrowDown' ? 1 : -1) + choices.length) % choices.length].focus(); }
    }
  };
  const searchPicker = async () => {
    const sequence = ++pickerSequence, results = $('.picker-results', picker), status = $('[role="status"]', picker);
    status.textContent = 'Searching...'; results.replaceChildren();
    try {
      const resources = await api('/api/context-refs/search?q=' + encodeURIComponent(pickerInput.value));
      if (!alive() || sequence !== pickerSequence || picker.hidden) return;
      status.textContent = resources.length ? '' : 'No matching local context.';
      for (const resource of resources) {
        if (!MNEditor.internalRef(resource.href) || resource.availability === 'missing') continue;
        const button = document.createElement('button'); button.textContent = resource.title + (resource.archived ? ' (archived)' : '');
        button.disabled = ui.attachments.attachments.some(item => item.ref === resource.ref);
        button.onclick = async () => { await changeAttachments([...ui.attachments.attachments, { ref: resource.ref, label: '' }]); if (alive() && !ui.attachmentConflict) closePicker(); };
        results.append(button);
      }
    } catch { if (alive() && sequence === pickerSequence) status.textContent = 'Search failed. Change the query to retry.'; }
  };
  pickerInput.oninput = searchPicker;
  field('#taskAttach').onclick = () => { picker.hidden = false; pickerInput.focus(); searchPicker(); };
  let readSequence = 0;
  const readable = field('#taskResource'), readStatus = $('[role="status"]', readable), readText = $('pre', readable);
  field('#resourceClose').onclick = () => { readSequence++; readable.hidden = true; field('#contextRefresh').focus(); };
  async function readResource(resource) {
    const sequence = ++readSequence; readable.hidden = false; readStatus.textContent = 'Loading full resource...'; readText.textContent = '';
    let offset = 0, text = '', hash = resource.content_hash;
    try {
      do {
        const chunk = await api(endpoint + '/context/resource?ref=' + encodeURIComponent(resource.requested_ref || resource.ref)
          + '&format=markdown&offset=' + offset + '&expected_hash=' + encodeURIComponent(hash));
        if (!alive() || sequence !== readSequence) return;
        if (chunk.offset !== offset || chunk.resource.content_hash !== hash || (chunk.next_offset != null && chunk.next_offset <= offset)) throw new Error('Invalid resource continuation');
        text += chunk.chunk; offset = chunk.next_offset;
      } while (offset != null);
      readText.textContent = text; readStatus.textContent = resource.coverage + ' - all text chunks retrieved.';
    } catch (error) {
      if (alive() && sequence === readSequence) { readText.textContent = ''; readStatus.textContent = error.status === 409 ? 'Resource changed during retrieval. Refresh context and read again; mixed chunks discarded.' : 'Full resource read failed: ' + error.message; }
    }
  }
  field('#taskReadable').onclick = async () => {
    const sequence = ++readSequence; readable.hidden = false; readText.textContent = ''; readStatus.textContent = 'Loading readable manifest...';
    try { const result = await api(endpoint + '/context/readable'); if (alive() && sequence === readSequence) { readText.textContent = result.markdown; readStatus.textContent = 'Manifest only; use full resource reads for complete text.'; } }
    catch (error) { if (alive() && sequence === readSequence) readStatus.textContent = error.message; }
  };
  async function preparationStatus() {
    const state = await api(endpoint + '/context/preparation');
    if (!alive()) return;
    ui.preparation = state;
    field('#contextDrive').checked = state.scope.providers.includes('drive');
    field('#contextSlack').checked = state.scope.providers.includes('slack');
    const sources = field('#contextSources'); sources.replaceChildren();
    for (const resource of ui.manifest.resources.filter(item => ['resource', 'slack'].includes(item.kind))) {
      const label = document.createElement('label'), input = document.createElement('input');
      input.type = 'checkbox'; input.value = resource.requested_ref; input.checked = state.scope.source_refs.includes(input.value);
      label.append(input, document.createTextNode(' ' + resource.title)); sources.append(label);
    }
    field('#contextPreparationStatus').textContent = state.package ? `Pinned version ${state.package.revision}: ${state.fresh ? 'fresh' : 'stale; refresh before approval'}. Graph enumeration ${state.package.graph_enumeration_complete ? 'exhausted' : 'bounded; remaining edges recorded'}.` : 'No pinned package. Preparation is explicit; no sign-in is opened.';
    const coverage = field('#contextPreparationCoverage'); coverage.replaceChildren();
    for (const item of state.package?.coverage || []) {
      const row = document.createElement('li'); row.textContent = `${item.ref}: ${item.status}${item.reason ? ' - ' + item.reason : ''}${item.remaining_cursor ? ' (remaining pages)' : ''}`; coverage.append(row);
    }
    field('#contextResume').disabled = !state.package || !state.fresh;
  }
  field('#scopeSave').onclick = () => action(async () => {
    await todoAwaitSaved();
    if (!ui.preparation) await preparationStatus();
    const providers = [field('#contextDrive').checked && 'drive', field('#contextSlack').checked && 'slack'].filter(Boolean);
    const source_refs = [...field('#contextSources').querySelectorAll('input:checked')].map(input => input.value);
    await api(endpoint + '/context/scope', { method: 'PUT', body: { base_revision: ui.preparation.scope.revision, providers, source_refs } });
    await refresh(); await preparationStatus();
  });
  const prepare = resume => action(async () => {
    await todoAwaitSaved(); if (!ui.preparation) await preparationStatus();
    field('#contextPreparationStatus').textContent = 'Gathering bounded source pages; no interactive sign-in. Versions pinned before planning.';
    await api(endpoint + '/context/prepare', { method: 'POST', body: {
      expected_manifest_hash: ui.manifest.manifest_hash, scope_revision: ui.preparation.scope.revision,
      resume_revision: resume ? ui.preparation.package.revision : null, pages: 8, seconds: 15 } });
    await refresh(); await preparationStatus();
  });
  field('#contextPrepare').onclick = () => prepare(false);
  field('#contextResume').onclick = () => prepare(true);
  await preparationStatus(); if (!alive()) return;
  field('#contextRefresh').onclick = () => action(async () => { await refresh(); await preparationStatus(); });
  field('#planSave').onclick = () => action(async () => { if (!await ui.session.finish()) throw new Error(ui.session.error || 'Resolve the plan draft conflict before saving.'); });
  field('#planReload').onclick = () => action(async () => {
    if (!confirm('Discard local plan draft and feedback?')) return;
    ui.session.conflict = taskPlanDocument(await api(endpoint + '/plan')); ui.session.reload(); applyDraft(); await refresh();
  });
  field('#planKeep').onclick = () => action(async () => {
    // Rebase is explicit. Do not auto-submit while the user is reviewing citations.
    ui.session.remote = ui.session.conflict; ui.session.document.revision = ui.session.remote.revision;
    ui.session.document.snapshot_hash = ui.session.remote.snapshot_hash; ui.session.conflict = null; ui.session.error = null; ui.session.retain(); controls();
  });
  const mutation = () => ({ base_revision: ui.plan.revision, expected_snapshot_hash: ui.plan.snapshot_hash });
  const planMutation = async (path, body) => {
    try { return await api(endpoint + path, { method: 'POST', body }); }
    catch (error) {
      if (error.status === 409) { await refresh(); if (ui.session.dirty) { ui.session.conflict = taskPlanDocument(ui.plan); ui.session.retain(); } }
      throw error;
    }
  };
  field('#planApprove').onclick = () => action(async () => {
    await todoAwaitSaved();
    if (!await ui.session.finish()) throw new Error('Plan draft was not acknowledged. Resolve it before approval.');
    if (!alive()) return;
    const saved = ui.plan;
    ui.plan = await planMutation('/plan/approve', { ...mutation(), plan_revision: saved.plan.revision, plan_hash: saved.plan.plan_hash });
    await refresh();
  });
  field('#planGenerate').onclick = () => action(async () => {
    await todoAwaitSaved();
    if (ui.session.dirty && ui.session.document.planText && !await ui.session.finish()) throw new Error('Save or resolve your plan draft before replanning.');
    if (!alive()) return;
    // Preserve feedback through generation and navigation, independent of plan JSON.
    const feedback = field('#taskFeedback').value;
    ui.job = await planMutation('/plan/generate', { ...mutation(), request_id: newId(), feedback });
    await refresh(); schedule();
  });
  field('#planDiscard').onclick = () => action(async () => {
    if (!confirm('Discard the saved plan? Local drafts remain retained until explicitly reloaded.')) return;
    await todoAwaitSaved(); ui.plan = await planMutation('/plan/discard', mutation()); await refresh();
  });
  const runKey = 'task-run:' + id;
  function renderRun() {
    const run = ui.run, active = taskActiveRuns.has(run.state);
    field('#runState').textContent = `Run: ${run.state}${run.error ? ' - ' + run.error : ''}${run.receipt ? ' - task completion remains manual' : ''}`;
    field('#runCancel').hidden = !active; field('#runCancel').disabled = ui.busy || run.state === 'cancelling';
    field('#resultSummary').textContent = `${(run.outputs || []).length} saved output receipt(s). Run ${run.state}. Task completion remains manual.`;
    const output = ui.events.map(event => `${event.sequence} ${event.kind}\n${JSON.stringify(event.payload, null, 2)}`).join('\n\n') + (run.receipt ? '\nReceipt:\n' + JSON.stringify(run.receipt, null, 2) : '');
    if (field('#runOutput').textContent !== output) field('#runOutput').textContent = output;
    const deliverables = field('#runDeliverables'); deliverables.replaceChildren();
    if (draftReading && !(run.outputs || []).some(output => output.id === draftReading)) {
      draftReading = null; field('#draftRead').textContent = ''; field('#draftRead').hidden = true;
    }
    for (const draft of run.outputs || []) {
      const row = document.createElement('li');
      const path = endpoint + '/runs/' + encodeURIComponent(run.id) + '/outputs/' + encodeURIComponent(draft.id);
      const label = document.createElement('span'); label.textContent = `${draft.filename} - revision ${draft.revision}, ${draft.bytes} bytes (plan ${draft.provenance.plan_revision}) `;
      const receipt = document.createElement('details'), summary = document.createElement('summary'), proof = document.createElement('pre');
      summary.textContent = 'Exact output receipt'; proof.textContent = JSON.stringify(draft, null, 2); receipt.append(summary, proof);
      const download = document.createElement('a'); download.href = path; download.download = draft.filename; download.textContent = 'Download';
      const read = document.createElement('button'); read.textContent = 'Read draft';
      read.onclick = () => action(async () => {
        const response = await fetch(path, { credentials: 'same-origin', signal: AbortSignal.timeout(15000) });
        if (!response.ok) throw new Error('Draft download failed or bytes changed');
        const text = await response.text();
        if (!alive()) return;
        draftReading = draft.id;
        field('#draftRead').hidden = false; field('#draftRead').textContent = text; field('#draftRead').focus();
      });
      row.append(label, download, ' ', read, receipt); deliverables.append(row);
    }
    if (!(run.outputs || []).length) deliverables.textContent = 'No saved draft receipts yet. A model response alone is not a saved deliverable.';
    const panel = field('#runPermissions'), focused = panel.contains(document.activeElement) ? document.activeElement.dataset.permissionAction : null;
    panel.replaceChildren();
    for (const permission of run.permissions || []) {
      const group = document.createElement('section'); group.setAttribute('aria-label', 'Runtime permission decision');
      const info = document.createElement('pre'); info.textContent = `${permission.state}\nOperation hash: ${permission.operation_hash}\n${JSON.stringify(permission.operation, null, 2)}\nDeadline: ${new Date(permission.deadline * 1000).toISOString()}`; group.append(info);
      if (permission.state === 'pending') for (const [decision, label] of [['deny', 'Deny'], ['approve_once', 'Approve this operation once']]) {
        const button = document.createElement('button'); button.textContent = label;
        button.dataset.permissionAction = permission.id + ':' + decision;
        button.disabled = ui.busy || run.state !== 'awaiting_approval' || permission.deadline * 1000 <= Date.now();
        button.onclick = () => action(async () => {
          ui.run = await api(endpoint + '/runs/' + encodeURIComponent(run.id) + '/permissions/' + encodeURIComponent(permission.id),
            { method: 'POST', body: { operation_hash: permission.operation_hash, decision } });
          await pollRun();
        }); group.append(button);
      }
      panel.append(group);
    }
    const replacement = [...panel.querySelectorAll('button')].find(button => button.dataset.permissionAction === focused && !button.disabled);
    if (replacement) replacement.focus();
  }
  async function pollRun() {
    if (!ui.run || !alive()) return;
    const path = endpoint + '/runs/' + encodeURIComponent(ui.run.id);
    const run = await api(path); if (!alive()) return; ui.run = run;
    let page;
    do {
      page = await api(path + '/events?after=' + ui.after + '&limit=100'); if (!alive()) return;
      for (const event of page.events) if (event.sequence > ui.after) ui.events.push(event);
      if (page.has_more && page.next_after <= ui.after) throw new Error('Invalid run event continuation');
      ui.after = page.next_after;
    } while (page.has_more);
    renderRun(); controls();
  }
  field('#runtimeVerify').onclick = () => action(async () => {
    ui.verification = await api('/api/task-execution/verify', { method: 'POST', body: { allow_login: true } });
    ui.availability = { available: false, reason: 'Verification in progress; no execution authority yet.' }; schedule();
  });
  field('#runtimeVerifyCancel').onclick = () => action(async () => {
    ui.verification = await api('/api/task-execution/verify/' + encodeURIComponent(ui.verification.id) + '/cancel', { method: 'POST' }); schedule();
  });
  field('#runAllowLogin').onchange = controls;
  field('#taskExecute').onclick = () => action(async () => {
    const allowLogin = field('#runAllowLogin').checked;
    await todoAwaitSaved(); if (!await ui.session.finish()) throw new Error('Plan save not acknowledged.');
    ui.availability = await api('/api/task-execution/availability');
    if (ui.availability.available !== true) throw new Error(ui.availability.reason || 'Execution unavailable');
    if (ui.availability.auth_requirements?.run_specific_consent_required && !allowLogin) throw new Error('Explicit browser sign-in consent required for this run.');
    const reviewedApproval = ui.plan.approval_id;
    await refresh(); if (!ui.plan.ready || ui.plan.approval_id !== reviewedApproval || ui.session.dirty || ui.session.conflict || ui.attachmentConflict) throw new Error('Fresh saved approval required; review changed context or approval before execution.');
    if (!alive()) return;
    field('#runAllowLogin').checked = false;
    ui.run = await api(endpoint + '/runs', { method: 'POST', body: { approval_id: ui.plan.approval_id, request_id: newId(), allow_login: allowLogin } });
    ui.events = []; ui.after = 0;
    try { localStorage.setItem(runKey, ui.run.id); } catch { showError(new Error('Run started but local recovery storage failed. Run ID: ' + ui.run.id)); }
    await pollRun(); schedule();
  });
  field('#runCancel').onclick = () => action(async () => {
    ui.run = await api(endpoint + '/runs/' + encodeURIComponent(ui.run.id) + '/cancel', { method: 'POST' });
    await pollRun(); schedule();
  });
  function schedule() { clearTimeout(ui.timer); if (alive()) ui.timer = setTimeout(poll, 1500); }
  async function poll() {
    if (!alive()) return;
    try {
      if (!ui.busy && !ui.session.saving) {
        const [availability, verification] = await Promise.all([api('/api/task-execution/availability'), api('/api/task-execution/verify')]);
        if (!alive()) return;
        ui.availability = availability; ui.verification = verification;
        // Remote source changes invalidate readiness even while the UI is idle.
        await refresh();
        if (taskActiveJobs.has(ui.job.state)) {
          ui.job = await api(endpoint + '/plan/generation?job_id=' + encodeURIComponent(ui.job.id));
          if (!alive()) return; await refresh();
        }
        if (ui.run && taskActiveRuns.has(ui.run.state)) await pollRun();
        if (!alive()) return; controls();
      }
    } catch (error) { showError(new Error('Status polling failed; retrying. ' + error.message)); }
    schedule();
  }
  renderContext(); controls(); field('#taskHeading').focus();
  try { const runId = localStorage.getItem(runKey); if (runId && /^[a-zA-Z0-9_-]{1,100}$/.test(runId)) { ui.run = { id: runId }; await pollRun(); } }
  catch (error) { showError(new Error('Could not restore the prior run: ' + error.message)); }
  if (alive()) schedule();
}
window.addEventListener('beforeunload', event => {
  if (taskUI?.session?.dirty) { taskUI.session.retain(); event.preventDefault(); event.returnValue = ''; }
});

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
function meetingDocumentControls(mid) {
  const endpoint = `/api/meetings/${encodeURIComponent(mid)}/document`;
  const panel = $('#documentReview'), epoch = workspaceUI.epoch;
  let sequence = 0;
  const alive = request => request === sequence && epoch === workspaceUI.epoch && panel.isConnected;
  const review = async (mode, before = null) => {
    const request = ++sequence;
    panel.hidden = false; panel.textContent = 'Loading immutable versions...';
    try {
      const result = await api(endpoint + (mode === 'history' ? '/history' + (before == null ? '' : '?before=' + before) : '/candidates' + (before == null ? '' : '?after=' + before)));
      if (!alive(request)) return;
      panel.replaceChildren();
      const close = document.createElement('button'); close.textContent = 'Close review';
      close.onclick = () => { sequence++; panel.hidden = true; }; panel.append(close);
      const entries = mode === 'history' ? result.revisions : result;
      if (!entries.length) panel.append('No versions available.');
      for (const item of entries) {
        const group = document.createElement('details'), label = document.createElement('summary');
        label.textContent = mode === 'history' ? `Revision ${item.revision} - ${item.kind}` : `Generated candidate ${item.generation} - ${item.coverage.authored_total ?? '?'} authored blocks`;
        const content = document.createElement('div'), action = document.createElement('button');
        action.textContent = mode === 'history' ? 'Restore as new revision' : 'Apply reviewed version';
        group.append(label, content, action); panel.append(group);
        let reviewed = null;
        group.ontoggle = async () => {
          if (!group.open || reviewed) return;
          try {
            reviewed = mode === 'history' ? await api(endpoint + '/history/' + item.revision) : item;
            if (!alive(request)) return;
            content.replaceChildren(MNEditor.render(reviewed.body));
            if (reviewed.coverage) { const proof = document.createElement('pre'); proof.textContent = JSON.stringify(reviewed.coverage, null, 2); content.append(proof); }
          } catch (error) { content.textContent = error.message; }
        };
        action.onclick = async () => {
          const controller = workspaceUI.meetingDocument, session = controller?.session;
          if (!reviewed || !session || session.dirty || session.saving || session.conflict) {
            alert('Open the version to review it, then save or resolve your editor draft first.'); return;
          }
          if (!confirm('Replace the current document with this reviewed version? Current text remains in immutable history.')) return;
          const generation = session.generation, revision = session.remote.revision;
          action.disabled = true;
          try {
            const current = await api(endpoint);
            if (!alive(request) || session.generation !== generation || session.dirty || current.revision !== revision) throw new Error('Editor changed. Review again before applying.');
            const result = await api(endpoint + (mode === 'history' ? '/restore' : '/candidates/' + item.id + '/apply'), {
              method: 'POST', body: { base_revision: revision, editor_epoch: current.editor_epoch,
                ...(mode === 'history' ? { revision: item.revision } : {}) } });
            if (!alive(request) || session.generation !== generation || session.dirty) {
              // In-flight edits are retained, never overwritten by the response.
              session.conflict = result; session.retain(); session.changed(); return;
            }
            session.remote = result; session.document = structuredClone(result);
            controller.editor.commands.setContent(result.body, { emitUpdate: false }); session.changed();
            announce({ type: 'document', mid }); panel.hidden = true;
          } catch (error) { alertErr(error); }
          finally { action.disabled = false; }
        };
      }
      if (mode === 'candidates' && entries.length === 20) {
        const more = document.createElement('button'); more.textContent = 'More generated candidates';
        more.onclick = () => review('candidates', entries.at(-1).generation); panel.append(more);
      }
      if (result.next_before != null) {
        const more = document.createElement('button'); more.textContent = 'Older revisions';
        more.onclick = () => review('history', result.next_before); panel.append(more);
      }
    } catch (error) { if (alive(request)) panel.textContent = error.message; }
  };
  $('#documentOriginals').onclick = async () => {
    const request = ++sequence; panel.hidden = false; panel.replaceChildren();
    let after = '';
    const load = async () => {
      const result = await api(endpoint + '/originals?after=' + encodeURIComponent(after));
      if (!alive(request)) return;
      for (const item of result.sources) {
        const group = document.createElement('details'), heading = document.createElement('summary'), content = document.createElement('pre');
        heading.textContent = item.kind + ' - ' + item.id; group.append(heading, content); panel.append(group);
        group.ontoggle = async () => {
          if (!group.open || content.textContent) return;
          const value = await api(endpoint + '/originals/' + encodeURIComponent(item.id)).catch(() => null);
          if (alive(request)) content.textContent = value ? JSON.stringify(value.payload, null, 2) : 'Original unavailable';
        };
      }
      after = result.next_after;
      more.hidden = !after;
    };
    const more = document.createElement('button'); more.textContent = 'More original resources';
    more.onclick = () => load().catch(alertErr); panel.append(more);
    await load().catch(alertErr);
  };
  $('#documentHistory').onclick = () => review('history');
  $('#documentCandidates').onclick = () => review('candidates');
  const regenerate = $('#documentRegenerate');
  if (regenerate) regenerate.onclick = async () => {
    const session = workspaceUI.meetingDocument?.session;
    if (!session || !await session.finish()) return;
    try { await api(endpoint + '/regenerate', { method: 'POST', body: { base_revision: session.remote.revision } });
      panel.hidden = false; panel.textContent = 'Generation queued. Review generated version when ready; the editor will not be replaced.';
    } catch (error) { alertErr(error); }
  };
}


async function meetingEditors(mid, data) {
  const epoch = workspaceUI.epoch;
  await loadStreams();
  if (epoch !== workspaceUI.epoch || view.dataset.meeting !== mid) return;
  meetingAssignment(mid, data);
  const endpoint = `/api/meetings/${encodeURIComponent(mid)}/document`;
  const saved = data.document || await api(endpoint);
  const recovered = MNEditor.recoverMeetingDrafts(mid, saved);
  let recoveryPending = false;
  const controller = bindEditor($('#note'), { key: `meeting-document:${mid}`, document: saved,
    meeting: true, label: 'Meeting notes document', timingContext: () => workspaceUI.meetingTiming || { recording: false },
    save: async (value, revision) => {
      const result = await api(endpoint, { method: 'PUT', body: { base_revision: revision, body: value.body } });
      if (recoveryPending) { recovered.acknowledge(); recoveryPending = false; }
      announce({ type: 'document', mid }); return result;
    },
    changed: session => {
      if (session.dirty && !session.activityFlight && (!session.activityAt || Date.now() - session.activityAt > 20000)) {
        session.activityAt = Date.now();
        session.activityFlight = api(endpoint + '/activity', { method: 'POST', body: { base_revision: session.remote.revision } })
          .catch(() => {}).finally(() => { session.activityFlight = null; });
      }
    },
    onFinish: value => api(endpoint + '/finish', { method: 'POST', body: { base_revision: value.revision } }),
  });
  const references = document.createElement('div'); references.dataset.contextReferences = mid; $('#note').after(references);
  // Endnotes then Sources consulted render at the bottom of the document, filled by the chat module.
  const endnotes = document.createElement('section'); endnotes.id = 'documentEndnotes'; endnotes.className = 'document-endnotes';
  endnotes.dataset.ref = 'document:' + mid; endnotes.setAttribute('aria-label', 'Endnotes and sources consulted'); endnotes.hidden = true;
  $('#note').after(endnotes);
  referencePanel(references, 'meeting:' + mid);
  workspaceUI.meetingDocument = controller;
  workspaceUI.chatEditor = { ref: 'document:' + mid, meetingId: mid, controller };
  recoveryPending = !!controller.session.document.recoveredLegacy;
  if (recovered.changed && !controller.session.recovered) {
    recoveryPending = true;
    controller.editor.commands.setContent(recovered.body);
    controller.session.edit({ recoveredLegacy: true });
  }
  $('#note').onkeydown = event => { if ((event.metaKey || event.ctrlKey) && event.key === 'Enter') { event.preventDefault(); controller.session.finish(); } };
  $('#note').focus = () => controller.editor.commands.focus();
}
