// Meeting Notes UI. All server/LLM text is escaped before it touches innerHTML.
const $ = (s, el = document) => el.querySelector(s);
const view = $("#view");
let timer = null;

const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const fmtTs = (sec) => {
  sec = Math.max(0, Math.floor(sec || 0));
  const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), s = sec % 60;
  const p = (n) => String(n).padStart(2, "0");
  return h ? `${h}:${p(m)}:${p(s)}` : `${p(m)}:${p(s)}`;
};
const fmtDate = (ts) => (ts ? new Date(ts * 1000).toLocaleString([], { weekday: "short", month: "short", day: "numeric", hour: "numeric", minute: "2-digit" }) : "");
// Bright primary only for meetings starting within 2 h or that started under 1 h ago; later ones are muted.
const startCls = (ts) => { const d = (ts || 0) - Date.now() / 1000; return d <= 7200 && d >= -3600 ? "primary" : "primary later"; };

async function request(path, opts = {}) {
  const r = await fetch(path, { headers: { "Content-Type": "application/json" }, ...opts, body: opts.body ? JSON.stringify(opts.body) : undefined });
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw Object.assign(new Error(data.detail || r.statusText), { status: r.status, data });
  return data;
}

// Bound the whole response, including JSON decoding; a timed-out POST is not cancelled server-side.
async function boundedRequest(path, opts = {}) {
  const controller = new AbortController();
  let timeout;
  try {
    return await Promise.race([request(path, { ...opts, signal: controller.signal }), new Promise((_, reject) => {
      timeout = setTimeout(() => { controller.abort(); reject(new Error('Request status unavailable')); }, 10000);
    })]);
  } finally { clearTimeout(timeout); }
}

// Independent of route/editor timers. Only verified global state changes the tab indicator.
const recordingTab = { flight: null, revision: 0, timer: null, mutations: 0 };
function recordingSchedule() {
  clearTimeout(recordingTab.timer);
  if (document.visibilityState === 'visible' && !recordingTab.mutations)
    recordingTab.timer = setTimeout(pollRecording, 5000);
}
function invalidateRecording() {
  recordingTab.revision++;
  recordingTab.flight = null;
  clearTimeout(recordingTab.timer);
}
function globalState() {
  if (recordingTab.flight) return recordingTab.flight;
  const revision = recordingTab.revision;
  const flight = boundedRequest('/api/state').then(state => {
    if (revision !== recordingTab.revision) {
      if (document.visibilityState === 'visible') return globalState();
      throw new Error('State request superseded');
    }
    const active = state?.recording;
    if (!recordingTab.mutations && (active === null || active === false || (typeof active === 'string' && active.length))) {
      document.title = active ? 'Recording - Meeting Notes' : 'Meeting Notes';
      $('#appFavicon').setAttribute('href', active ? '/static/recording.svg' : '/static/notes.svg');
      $('#recBadge').classList.toggle('hidden', !active);
      if (active) $('#recBadge').setAttribute('href', '#/m/' + encodeURIComponent(active));
      if (view.dataset.meeting && workspaceUI.meetingTiming)
        workspaceUI.meetingTiming.recording = active === view.dataset.meeting;
    }
    homePanel?.receive(state);
    return state;
  }).finally(() => {
    if (recordingTab.flight === flight) { recordingTab.flight = null; recordingSchedule(); }
  });
  recordingTab.flight = flight;
  return flight;
}
function pollRecording() {
  if (document.visibilityState === 'visible' && !recordingTab.mutations) globalState().catch(() => {});
}
async function api(path, opts = {}) {
  if (path === '/api/state') return globalState();
  const mutation = opts.method === 'POST' && (path === '/api/meetings' || /\/meetings\/[^/]+\/(start|stop)$/.test(path));
  if (mutation) { recordingTab.mutations++; invalidateRecording(); }
  try { return await (mutation ? boundedRequest(path, opts) : request(path, opts)); }
  finally {
    if (mutation) { recordingTab.mutations--; invalidateRecording(); pollRecording(); }
  }
}
document.addEventListener('visibilitychange', () => {
  if (document.visibilityState === 'visible') { invalidateRecording(); pollRecording(); }
  else { invalidateRecording(); }
});

// Rich inline text stored as a markdown subset: **bold**, *italic*, ++underline++, [text](url).
// Escape first, then apply rules; links must be http(s) or mailto, and open in a new tab.
const SAFE_URL = /^(https?:\/\/|mailto:)/i;
function rich(t) {
  const links = [];
  t = String(t || "").replace(/\[([^\]\n]+)\]\(([^)\s]+)\)/g, (m, text, url) => {
    if (!SAFE_URL.test(url)) return m;
    links.push([text, url]);
    return `\u0000${links.length - 1}\u0000`;
  });
  t = esc(t)
    .replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>")
    .replace(/\+\+(.+?)\+\+/g, "<u>$1</u>")
    .replace(/(^|[^*\w])\*(?!\s)([^*\n]+?)\*(?!\w)/g, "$1<em>$2</em>")
    .replace(/(^|[\s(])(https?:\/\/[^\s<]+[^\s<.,;:!?)'"])/g, (m, pre, url) => `${pre}<a href="${url}" target="_blank" rel="noopener noreferrer">${url}</a>`);
  return t.replace(/\u0000(\d+)\u0000/g, (m, i) => {
    const [text, url] = links[+i];
    return `<a href="${esc(url)}" target="_blank" rel="noopener noreferrer">${rich(text)}</a>`;
  });
}

// Editor DOM -> the markdown subset above (anything else is reduced to plain text).
function domToRich(node) {
  let out = "";
  for (const n of node.childNodes) {
    if (n.nodeType === Node.TEXT_NODE) { out += n.textContent.replace(/\u00a0/g, " "); continue; }
    if (n.nodeType !== Node.ELEMENT_NODE) continue;
    const tag = n.tagName, inner = domToRich(n);
    const bold = tag === "B" || tag === "STRONG" || /font-weight:\s*(bold|[6-9]00)/.test(n.getAttribute("style") || "");
    if (tag === "BR") out += "\n";
    else if (tag === "A" && SAFE_URL.test(n.getAttribute("href") || "")) out += inner === n.getAttribute("href") ? inner : `[${inner}](${n.getAttribute("href")})`;
    else if (bold) out += inner.trim() ? `**${inner}**` : inner;
    else if (tag === "I" || tag === "EM") out += inner.trim() ? `*${inner}*` : inner;
    else if (tag === "U") out += inner.trim() ? `++${inner}++` : inner;
    else if (tag === "DIV" || tag === "P") out += (out && !out.endsWith("\n") ? "\n" : "") + inner;
    else out += inner;
  }
  return out;
}

// Minimal, safe markdown: escape first, then add a few formatting rules.
function md(src, names) {
  const nameRx = names && names.length ? new RegExp(`\\b(${names.map((n) => n.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")).join("|")})\\b`, "gi") : null;
  const inline = (t) => {
    t = rich(t)
      .replace(/`([^`]+)`/g, "<code>$1</code>")
      .replace(/\((\d{1,2}:\d{2}(?::\d{2})?)\)/g, (m, ts) => `(<span class="ts" data-ts="${ts}">${ts}</span>)`);
    return nameRx ? t.replace(/(<[^>]+>)|([^<]+)/g, (m, tag, txt) => tag || txt.replace(nameRx, "<mark>$1</mark>")) : t;
  };
  let html = "", inList = false;
  for (const line of String(src || "").split("\n")) {
    const li = line.match(/^\s*[-*]\s+(\[( |x)\]\s+)?(.*)$/);
    if (li) {
      if (!inList) { html += "<ul>"; inList = true; }
      const box = li[1] ? `<input type="checkbox" disabled ${li[2] === "x" ? "checked" : ""}> ` : "";
      html += `<li>${box}${inline(li[3])}</li>`;
      continue;
    }
    if (inList) { html += "</ul>"; inList = false; }
    const h = line.match(/^#{1,4}\s+(.*)$/);
    if (h) html += `<h2>${inline(h[1])}</h2>`;
    else if (line.trim()) html += `<p>${inline(line)}</p>`;
  }
  return html + (inList ? "</ul>" : "");
}

// True while the user is editing text anywhere on the page (don't re-render under them).
const typing = () => { const a = document.activeElement; return !!a && (a.tagName === "TEXTAREA" || a.tagName === "INPUT" || a.isContentEditable); };

const tsToSec = (ts) => ts.split(":").map(Number).reduce((a, b) => a * 60 + b, 0);

// Map the server's processing stage text to an overall percentage.
function progressPct(stage) {
  const s = stage || "Queued";
  const frac = (s.match(/(\d+)\/(\d+)/) || []).slice(1).map(Number);
  const within = frac.length === 2 && frac[1] ? (frac[0] - 1) / frac[1] : 0;
  if (s.startsWith("Transcribing")) return Math.round(5 + 75 * within);
  if (s.startsWith("Summarizing section")) return Math.round(80 + 8 * within);
  if (s.startsWith("Writing summary")) return 88;
  if (s.startsWith("Generating title")) return 96;
  return 2;
}

function progressBar(m) {
  const pct = progressPct(m.progress);
  const since = m.rec_stopped_at ? Math.max(0, Date.now() / 1000 - m.rec_stopped_at) : 0;
  return `<div class="card">
    <div class="row"><strong>Processing</strong><span class="muted">${esc(m.progress || "Queued")} · ${fmtTs(since)} elapsed</span></div>
    <div class="bar"><div class="fill" style="width:${pct}%"></div></div>
    <div class="muted">${pct}% — the transcript and summary appear here when done; this page refreshes automatically.</div>
  </div>`;
}

// ---------------------------------------------------------------- todo
// The TODO list behaves like a small document: edits stay in memory, autosave shortly after
// typing stops (or on Save / Cmd+S), and closing the window with unsaved edits asks first.
const todo = {
  items: [], suggested: [], loaded: false, ver: 0, savedVer: 0, saving: false, failed: false,
  version: null, base: [],  // server version and items as of the last load/save (for merging)
  open: new Set(), saveTimer: null, el: document.createElement("section"),
  get dirty() { return this.ver !== this.savedVer; },
};
const newId = () => (crypto.randomUUID ? crypto.randomUUID() : Date.now().toString(36) + Math.random().toString(36).slice(2, 10));
const snap = (items) => items.map(({ id, title, body, done, in_progress, snoozed_until, done_at, updated_at,
                                    source, source_requester, source_url, source_message_key, source_task_index, meeting_id, meeting_title, evidence, evidence_json, workstream_id, due_date }) =>
  ({ id, title, body, done: !!done, in_progress: !!in_progress, snoozed_until: snoozed_until || null,
     done_at: done ? done_at || updated_at || null : null, due_date: due_date || null, source, source_requester, source_url, source_message_key, source_task_index, meeting_id, meeting_title, evidence, evidence_json, workstream_id: workstream_id || 'other' }));
// Build ordinal days from local calendar components, never elapsed hours across DST.
function calendarDay(year, month, day) {
  const date = new Date(0);
  date.setUTCFullYear(year, month - 1, day); date.setUTCHours(0, 0, 0, 0);
  return date.getTime() / 86400000;
}
function deadlineLabel(value, now = new Date()) {
  if (!value) return "";
  const [year, month, day] = value.split("-").map(Number);
  const days = calendarDay(year, month, day) - calendarDay(now.getFullYear(), now.getMonth() + 1, now.getDate());
  if (days < 0) return `Overdue ${-days} day${days === -1 ? "" : "s"}`;
  if (days === 0) return "Due today";
  if (days === 1) return "Due tomorrow";
  if (days < 14) return `Due in ${days} days`;
  return `Due ${value}`;
}
const localDateString = (now = new Date()) => `${String(now.getFullYear()).padStart(4, "0")}-${String(now.getMonth() + 1).padStart(2, "0")}-${String(now.getDate()).padStart(2, "0")}`;
const deadlineBucket = (t) => t.due_date || "";
const canReorder = (a, b) => !!a && !!b && !a.done && !b.done && !isSnoozed(a) && !isSnoozed(b)
  && deadlineBucket(a) === deadlineBucket(b);
const urgencyOrder = (items) => [...items].sort((a, b) => (a.due_date || "9999-99-99").localeCompare(b.due_date || "9999-99-99"));
function startTodo(items, index) {
  const task = items[index];
  task.in_progress = !task.in_progress;
  if (!task.in_progress) return;
  task.snoozed_until = null;
  items.splice(index, 1);
  let at = index;
  items.forEach((other, position) => {
    if (canReorder(task, other) && (other.title.trim() || other.body.trim())) at = position + 1;
  });
  items.splice(at, 0, task);
}
const WEEK_S = 7 * 86400;
const isSnoozed = (t) => !t.done && t.snoozed_until && t.snoozed_until * 1000 > Date.now();
// Other tabs of this app: tell them when something changed so they can refresh.
const tabs = "BroadcastChannel" in window ? new BroadcastChannel("meeting-notes") : null;
const announce = (msg) => tabs && tabs.postMessage(msg);

todo.el.className = "card todo";
todo.el.innerHTML = `
  <div class="row"><h2>TODO</h2><span class="grow"></span><span class="todo-status muted"></span><button class="todo-save">Save</button><details class="overflow-menu"><summary aria-label="TODO actions">…</summary><div class="menu-panel"><a class="todo-archive" href="#/archive">Completed TODOs</a></div></details></div>
  <div class="slack-status muted"></div>
  <div class="sugg"></div>
  <div class="todo-scroll-shell"><div class="items"></div></div>
  <a class="todo-see-more" href="#/tasks">See more</a><button class="todo-add linkish">+ Add item</button>`;

function todoStatus() {
  const st = $(".todo-status", todo.el), btn = $(".todo-save", todo.el);
  st.classList.toggle("err", todo.failed);
  st.textContent = todo.failed ? "Save failed. Retrying…" : todo.saving ? "Saving…" : todo.dirty ? "Unsaved changes" : todo.loaded ? "All changes saved" : "";
  btn.disabled = !todo.dirty || todo.saving;
}

function todoEdited() {
  todo.ver++;
  todoStatus();
  clearTimeout(todo.saveTimer);
  todo.saveTimer = setTimeout(todoSave, 1500);
}

function todoSave() {
  if (todo.saveFlight) return todo.saveFlight;
  todo.saveFlight = todoSaveOnce().finally(() => { todo.saveFlight = null; });
  return todo.saveFlight;
}

// A planning/approval barrier must include edits made during an in-flight save
// and the full-array conflict merge, not just the first request's acknowledgement.
async function todoAwaitSaved() {
  if (!todo.loaded) await todoLoad();
  for (let attempt = 0; attempt < 10; attempt++) {
    if (todo.saveFlight) await todo.saveFlight;
    if (!todo.dirty && !todo.saving) return true;
    await todoSave();
    if (todo.failed) throw new Error('Task save failed. No plan or execution request was sent.');
  }
  throw new Error('Tasks are still changing. Save them before planning or execution.');
}

async function todoSaveOnce() {
  clearTimeout(todo.saveTimer);
  if (!todo.dirty) return;
  if (todo.saving) { todo.saveTimer = setTimeout(todoSave, 500); return; }
  const sent = todo.ver;
  const items = snap(todo.items);
  todo.saving = true; todoStatus();
  try {
    const r = await api("/api/todos", { method: "PUT", body: { items, base_version: todo.version } });
    todo.version = r.version; todo.base = items;
    todo.savedVer = sent; todo.failed = false;
    announce({ type: "todos" });
  } catch (e) {
    if (e.status === 409 && e.data?.conflict) {
      // Another tab saved first: fold our edits into its list, then save the merge.
      const server = snap(e.data.items);
      todo.items = todoMerge(todo.base, todo.items, server);
      todo.base = server; todo.version = e.data.version;
      todoRenderKeepFocus();
      todo.saveTimer = setTimeout(todoSave, 0);
    } else {
      todo.failed = true;
      todo.saveTimer = setTimeout(todoSave, 5000);
    }
  }
  todo.saving = false; todoStatus(); taskUI?.syncTask?.();
}

// Three-way merge of the TODO list by item id. Our edits win over the other tab's only for the
// items we actually changed, so nobody's edits are silently lost.
function todoMerge(base, local, server) {
  const same = (a, b) => a && b && a.title === b.title && a.body === b.body && !!a.done === !!b.done
    && !!a.in_progress === !!b.in_progress && (a.snoozed_until || null) === (b.snoozed_until || null)
    && (a.done_at || null) === (b.done_at || null) && (a.due_date || null) === (b.due_date || null)
    && (a.workstream_id || 'other') === (b.workstream_id || 'other');
  const B = new Map(base.map((t) => [t.id, t])), L = new Map(local.map((t) => [t.id, t]));
  const S = new Set(server.map((t) => t.id));
  const out = [];
  for (const s of server) {
    const l = L.get(s.id), b = B.get(s.id);
    if (!l) { if (!(b && same(b, s))) out.push(s); continue; }  // we deleted it: keep only if they changed it
    // Merge editable fields individually so a local deadline does not erase remote text/provenance.
    const merged = { ...s };
    if (b) for (const key of ["title", "body", "done", "in_progress", "snoozed_until", "done_at", "due_date", "workstream_id"]) {
      const norm = (value) => ["done", "in_progress"].includes(key) ? !!value : value ?? null;
      if (norm(l[key]) !== norm(b[key])) merged[key] = l[key];
    }
    out.push(b ? merged : { ...l, evidence: s.evidence, evidence_json: s.evidence_json });
  }
  // Our new items (and ones we edited that the other tab deleted) go after their previous neighbour.
  local.forEach((l, i) => {
    if (S.has(l.id)) return;
    const b = B.get(l.id);
    if (b && same(l, b)) return;  // they deleted it and we didn't touch it
    const prev = i > 0 ? out.findIndex((x) => x.id === local[i - 1].id) : -1;
    out.splice(prev + 1, 0, l);
  });
  return out;
}

// Re-render the list without losing the cursor (used when another tab's changes arrive).
function todoRenderKeepFocus() {
  const box = $('.items', todo.el), scrollTop = box.scrollTop, scrollLeft = box.scrollLeft;
  const a = document.activeElement, row = a?.closest?.(".todo-item");
  const id = row?.dataset.id, cls = a?.classList?.length ? '.' + CSS.escape(a.classList[0]) : '.tt';
  const sel = id ? [a.selectionStart, a.selectionEnd] : null;
  todoRenderItems();
  if (id) {
    const el = a.isConnected ? a : $(`.todo-item[data-id="${CSS.escape(id)}"] ${cls}`, todo.el);
    if (el) { el.focus({ preventScroll: true }); try { el.setSelectionRange(...sel); } catch { /* Non-text control. */ } }
  }
  box.scrollTop = scrollTop; box.scrollLeft = scrollLeft; todoScrollUpdate();
}

// Refresh from the same full-array base used for CAS; merge only local dirty fields.
async function todoRefresh() {
  if (!todo.loaded) return;
  const d = await api("/api/todos").catch(() => null);
  if (!d) return;
  todoSlackStatus(d.slack_poll);
  todo.suggested = d.suggested; todoRenderSuggested();
  if (!todo.saving && d.version > todo.version) {
    todo.items = todo.dirty ? todoMerge(todo.base, todo.items, d.items) : d.items;
    todo.base = snap(d.items); todo.version = d.version;
    todoRenderKeepFocus();
  }
  todoStatus(); taskUI?.syncTask?.();
}

function todoRenderItems(focusId, focusEnd = true) {
  const box = $(".items", todo.el);
  const row = (t) => {
    const snz = isSnoozed(t);
    const until = snz ? new Date(t.snoozed_until * 1000).toLocaleDateString(undefined, { month: "short", day: "numeric" }) : "";
    return `
    <div class="todo-item${t.done ? " done" : ""}${t.in_progress && !t.done ? " wip" : ""}" data-id="${esc(t.id)}">
      <span class="drag" title="Drag within the same deadline (or undated items)">${!t.done && !snz ? "⋮⋮" : ""}</span>
      <button class="tgl${t.body ? " has-body" : ""}" title="Details" aria-label="TODO details" aria-expanded="${todo.open.has(t.id)}">${todo.open.has(t.id) ? "▾" : "▸"}</button>
      <input type="checkbox" class="chk" aria-label="${t.done ? 'Restore' : 'Complete'} TODO: ${esc(t.title)}" ${t.done ? "checked" : ""}>
      <input class="tt" placeholder="To do…" aria-label="TODO title">
      ${t.done ? "<span></span><span></span>" : `<button class="prog${t.in_progress ? " on" : ""}" title="${t.in_progress ? "Mark not started" : "Mark in progress"}">${t.in_progress ? "In progress" : "Start"}</button>
      ${preview ? '' : `<button class="snz" title="${snz ? 'Bring back now' : 'Hide for one week'}">${snz ? `Until ${esc(until)} ×` : 'Snooze 1w'}</button>`}`}
      <div class="task-actions"><a class="task-open" href="#/task/${encodeURIComponent(t.id)}" aria-label="Open task workspace: ${esc(t.title)}">Open</a>${taskEvidenceMenu(t)}<button class="del" title="Delete" aria-label="Delete TODO">×</button></div>
      <span class="due-label muted">${esc(streamLabel(t.workstream_id))}${t.due_date ? ` · <span class="${!t.done && t.due_date < localDateString() ? 'err' : ''}">${esc(deadlineLabel(t.due_date))}</span>` : ''}</span>
      <div class="tb${todo.open.has(t.id) ? "" : " hidden"}"><label>Workstream <select class="task-workstream">${streamOptions(t.workstream_id || 'other')}</select></label><div class="deadline-editor"><label>Deadline <input type="date" class="due-date" value="${esc(t.due_date || "")}"></label><button class="due-clear linkish" ${t.due_date ? "" : "disabled"}>Clear deadline</button></div><label>Description<textarea class="body" placeholder="What the task entails…"></textarea></label></div>
    </div>`;
  };
  const scoped = todo.items.filter(taskInScope);
  const preview = view.dataset.tab === 'home';
  todo.el.classList.toggle('todo-preview', preview);
  todo.el.querySelector('.slack-status').hidden = view.dataset.tab === 'home';
  $('.todo-see-more', todo.el).hidden = !preview;
  const ordered = urgencyOrder(scoped.filter((t) => !t.done && !isSnoozed(t)));
  // Blank (untitled) TODOs always sit below populated ones.
  const shown = [...ordered.filter((t) => (t.title || '').trim()), ...ordered.filter((t) => !(t.title || '').trim())];
  const snoozed = preview ? [] : scoped.filter(isSnoozed);
  const completed = scoped.filter((t) => t.done).sort((a, b) => (b.done_at || 0) - (a.done_at || 0));
  const wasOpen = $("details.snoozed", box)?.open;
  $('.todo-archive', todo.el).href = workspaceUI.key ? `#/w/${encodeURIComponent(workspaceUI.key)}/archive` : '#/archive';
  $('.todo-add', todo.el).hidden = !!workspaceUI.archive || preview;
  const rendered = workspaceUI.archive
    ? (completed.map(t => row(t).replace('<span></span><span></span>', `<span></span><span class="muted done-when">${t.done_at ? esc(fmtDate(t.done_at)) : ''}</span>`)).join('') || '<p class="muted">No completed TODOs.</p>')
    : (shown.map(row).join("") || `<div class="muted empty">Nothing here yet. Click “Add item” or save a suggestion.</div>`)
      + (snoozed.length ? `<details class="snoozed"${wasOpen ? " open" : ""}><summary class="muted">Snoozed (${snoozed.length})</summary>${snoozed.map(row).join("")}</details>` : "");
  const template = document.createElement('template'); template.innerHTML = rendered;
  const oldRows = new Map([...box.querySelectorAll(':scope > .todo-item')].map(row => [row.dataset.id, row]));
  const nodes = [...template.content.childNodes].map(next => {
    if (!next.matches?.('.todo-item')) return next;
    const old = oldRows.get(next.dataset.id), markup = next.outerHTML;
    if (old && old.todoMarkup === markup) return old;
    next.todoMarkup = markup; return next;
  });
  const retained = new Set(nodes);
  for (const child of [...box.childNodes]) if (!retained.has(child)) child.remove();
  let position = box.firstChild;
  for (const node of nodes) {
    if (node === position) position = position.nextSibling;
    else box.insertBefore(node, position);
  }
  while (position) { const next = position.nextSibling; position.remove(); position = next; }
  todoScrollMount();
  box.querySelectorAll(".todo-item").forEach((row) => {
    const t = todo.items.find((x) => x.id === row.dataset.id);
    if ($('.tt', row).value !== t.title) $('.tt', row).value = t.title;
    if ($('.body', row).value !== t.body) $('.body', row).value = t.body;
  });
  if (focusId) {
    const inp = $(`.todo-item[data-id="${CSS.escape(focusId)}"] .tt`, box);
    if (inp) { inp.focus(); const n = focusEnd ? inp.value.length : 0; inp.setSelectionRange(n, n); }
  }
}

let todoScrollCleanup = null;
function todoScrollUpdate() {
  const box = $('.items', todo.el);
  todo.el.classList.toggle('todo-more-below', view.dataset.tab === 'home' && box.scrollHeight - box.clientHeight - box.scrollTop > 2);
}
function todoScrollMount() {
  todoScrollCleanup?.(); todoScrollCleanup = null;
  const box = $('.items', todo.el), home = view.dataset.tab === 'home';
  box.tabIndex = home ? 0 : -1;
  box.setAttribute('aria-label', 'Open unsnoozed tasks');
  if (home) {
    box.addEventListener('scroll', todoScrollUpdate, { passive: true });
    window.addEventListener('resize', todoScrollUpdate);
    const observer = typeof ResizeObserver === 'function' ? new ResizeObserver(todoScrollUpdate) : null;
    observer?.observe(box); [...box.children].forEach(child => observer?.observe(child));
    todoScrollCleanup = () => { observer?.disconnect(); box.removeEventListener('scroll', todoScrollUpdate); window.removeEventListener('resize', todoScrollUpdate); };
  }
  todoScrollUpdate();
}

const AUTH_SESSION = 'meeting-notes:snowflake-auto';
const AUTH_SHARED = 'meeting-notes:snowflake-attempt';
const AUTH_COOLDOWN = 120000;
const signin = { states: {}, revision: 0, flight: null, posting: false, uncertain: false,
  attempted: false, paused: false, message: '', timer: null, listeners: new Set() };
function consumeAutoSignin() {
  signin.attempted = true;
  try { sessionStorage.setItem(AUTH_SESSION, '1'); } catch { /* In-memory guard remains. */ }
}
function authCurrentHome() {
  return document.visibilityState === 'visible' && view.dataset.tab === 'home' && !location.hash.match(/^#\/(?!$)/) && !!$('#homeSignin');
}
function authEmit() { for (const listener of signin.listeners) if (listener() === false) signin.listeners.delete(listener); }
function authBusy() { return signin.posting || Object.values(signin.states).some(state => state?.status === 'signing_in'); }
function authSchedule() {
  clearTimeout(signin.timer);
  if (document.visibilityState === 'visible' && (authCurrentHome() || $('.snow-signin', todo.el)?.isConnected))
    signin.timer = setTimeout(() => refreshSignin().catch(() => {}), authBusy() ? 1500 : 15000);
}
function refreshSignin() {
  if (document.visibilityState !== 'visible') return Promise.resolve(false);
  if (signin.flight) return signin.flight;
  const revision = signin.revision;
  const flight = boundedRequest('/api/signin/status').then(states => {
    if (revision !== signin.revision || signin.posting) return false;
    if (!states || !['idle', 'error', 'signing_in', 'signed_in'].includes(states.snowflake?.status))
      throw new Error('Unknown Snowflake status');
    signin.states = states;
    signin.uncertain = false; signin.message = '';
    if (states.snowflake.status !== 'idle') consumeAutoSignin();
    authEmit();
    return true;
  }).catch(() => {
    if (revision === signin.revision && !signin.posting) {
      signin.uncertain = true; signin.message = 'Sign-in status unavailable. Check status before retrying.';
      consumeAutoSignin(); authEmit();
    }
    return false;
  }).finally(() => {
    if (signin.flight === flight) { signin.flight = null; authSchedule(); }
  });
  signin.flight = flight;
  flight.then(verified => { if (verified) autoHomeSignin(); });
  return flight;
}
async function autoHomeSignin() {
  if (!authCurrentHome() || signin.attempted || signin.paused || signin.uncertain || authBusy()
      || signin.states.snowflake?.status !== 'idle') return;
  // No optimistic localStorage lock: without Web Locks automatic login is explicit-only.
  if (!navigator.locks?.request) return;
  try {
    if (sessionStorage.getItem(AUTH_SESSION)) { signin.attempted = true; return; }
    await navigator.locks.request(AUTH_SHARED, { ifAvailable: true }, async lock => {
      if (!lock || !authCurrentHome() || signin.attempted || signin.paused) return;
      const last = Number(localStorage.getItem(AUTH_SHARED));
      if (last && Date.now() - last < AUTH_COOLDOWN) { consumeAutoSignin(); return; }
      await performSignin('snowflake', true);
    });
  } catch { consumeAutoSignin(); authEmit(); }
}
async function performSignin(service, automatic = false) {
  if (signin.posting || document.visibilityState !== 'visible') return;
  consumeAutoSignin();
  signin.posting = true; signin.revision++; signin.flight = null;
  clearTimeout(signin.timer); authEmit();
  const revision = signin.revision;
  try {
    // Recheck under the shared lock, not the status observed before acquiring it.
    const states = await boundedRequest('/api/signin/status');
    if (revision !== signin.revision) return;
    if (!states || !['idle', 'error', 'signing_in', 'signed_in'].includes(states.snowflake?.status))
      throw new Error('Unknown status');
    signin.states = states; signin.uncertain = false;
    if (document.visibilityState !== 'visible') return;
    if (Object.values(states).some(state => state?.status === 'signing_in') || states[service]?.status === 'signed_in') return;
    if (automatic && (!authCurrentHome() || signin.paused || states.snowflake.status !== 'idle')) return;
    if (!['idle', 'error'].includes(states[service]?.status)) throw new Error('Unknown provider status');
    if (service === 'snowflake') {
      try { localStorage.setItem(AUTH_SHARED, String(Date.now())); } catch { if (automatic) return; }
      signinChannel?.postMessage({ type: 'attempt' });
    }
    signin.message = ''; signin.uncertain = true;
    authEmit();
    const result = await boundedRequest(service === 'snowflake' ? '/api/snowflake/signin' : `/api/signin/${service}`, { method: 'POST' });
    if (revision !== signin.revision) return;
    if (!['idle', 'error', 'signing_in', 'signed_in', 'busy'].includes(result?.status)) throw new Error('Unknown sign-in result');
    if (result.status !== 'busy') signin.states[service] = result;
    signin.uncertain = result.status === 'busy';
    signin.message = result.status === 'error' ? 'Sign-in failed. Retry sign-in.' : '';
  } catch {
    if (revision === signin.revision) {
      signin.uncertain = true;
      signin.message = 'Sign-in status unavailable. The backend may still be signing in. Check status before retrying.';
    }
  } finally {
    if (revision === signin.revision) {
      signin.posting = false; authEmit(); authSchedule();
      signinChannel?.postMessage({ type: 'status' });
    }
  }
}
async function startSignin(service) {
  if (signin.posting || document.visibilityState !== 'visible') return;
  if (signin.uncertain) { await refreshSignin(); return; }
  try {
    if (navigator.locks?.request) {
      await navigator.locks.request(AUTH_SHARED, { ifAvailable: true }, async lock => {
        if (lock) await performSignin(service);
        else { consumeAutoSignin(); refreshSignin(); }
      });
    } else await performSignin(service);
  } catch {
    consumeAutoSignin(); signin.uncertain = true;
    signin.message = 'Sign-in coordination unavailable. Check status before retrying.';
    authEmit(); authSchedule();
  }
}
window.MNChatAuth = async () => {
  consumeAutoSignin();
  return signin.uncertain ? refreshSignin() : startSignin('snowflake');
};
let signinChannel = null;
try {
  if (typeof BroadcastChannel !== 'undefined') signinChannel = new BroadcastChannel('meeting-notes-signin');
} catch { /* Storage events still reconcile tabs. */ }
function reconcileSignin() {
  consumeAutoSignin();
  if (!signin.posting) { signin.revision++; signin.flight = null; }
  if (document.visibilityState === 'visible') refreshSignin();
}
if (signinChannel) signinChannel.onmessage = event => { if (['attempt', 'status'].includes(event.data?.type)) reconcileSignin(); };
window.addEventListener('storage', event => { if (event.key === AUTH_SHARED) reconcileSignin(); });
document.addEventListener('visibilitychange', () => {
  clearTimeout(signin.timer);
  if (!signin.posting) { signin.revision++; signin.flight = null; }
  if (document.visibilityState === 'visible') refreshSignin();
});

function todoSlackStatus(state) {
  const box = $('.slack-status', todo.el);
  if (todo.signinBusy) return;
  box.replaceChildren();
  if (state?.status === 'needs_signin') {
    const text = document.createElement('span'); text.textContent = 'Slack suggestions paused.';
    const button = document.createElement('button'); button.className = 'snow-signin'; button.textContent = 'Sign in to Snowflake';
    button.onclick = () => signin.uncertain ? refreshSignin() : startSignin('snowflake');
    box.append(text, button);
    const draw = () => {
      if (!button.isConnected) return false;
      const status = signin.states.snowflake?.status;
      text.textContent = signin.message || (status === 'signed_in' ? 'Snowflake signed in.' : authBusy() ? 'Snowflake sign-in in progress.' : 'Slack suggestions paused.');
      button.hidden = status === 'signed_in' && !signin.uncertain;
      button.disabled = authBusy();
      button.textContent = signin.uncertain ? 'Check Snowflake status' : status === 'error' ? 'Retry Snowflake sign-in' : 'Sign in to Snowflake';
    };
    signin.listeners.add(draw); draw();
    if (!authCurrentHome()) refreshSignin();
  } else if (state?.status === 'disconnected') box.textContent = 'Slack disconnected. Run mn connect slack.';
  else if (state?.status === 'error') box.textContent = 'Slack suggestions unavailable; retrying.';
}

function slackProvenance(t) {
  if (t.source !== "slack") return "";
  let url = "";
  try {
    const parsed = new URL(t.source_url);
    if (parsed.protocol === "https:" && parsed.hostname.endsWith(".slack.com")
        && !parsed.username && !parsed.password && parsed.pathname.startsWith("/archives/")) url = parsed.href;
  } catch (e) { /* missing or invalid evidence link */ }
  return `<div class="muted">From Slack${t.source_requester ? `: ${esc(t.source_requester)}` : ""}${url ? ` · <a href="${esc(url)}" target="_blank" rel="noopener noreferrer">open request</a>` : ""}</div>`;
}

function taskEvidenceMenu(t) {
  const proof = t.evidence || {};
  const fields = [['quote', 'Source quote'], ['ownership_quote', 'Ownership evidence'],
    ['deadline_quote', 'Deadline evidence'], ['timestamp', 'Source timestamp'],
    ['requester', 'Requester'], ['meeting_title', 'Meeting'], ['legacy_body', 'Original legacy description']];
  const text = fields.filter(([key]) => typeof proof[key] === 'string' && proof[key])
    .map(([key, label]) => `<div><strong>${label}</strong><p>${esc(proof[key])}</p></div>`).join('');
  const meeting = t.meeting_id ? `<a href="#/m/${encodeURIComponent(t.meeting_id)}">Open meeting</a>` : '';
  return `<details class="overflow-menu task-evidence-menu"><summary aria-label="Evidence options for ${esc(t.title)}">…</summary><div class="menu-panel"><button class="evidence-view" aria-expanded="false">Evidence</button><div class="task-evidence" hidden>${text}${meeting}${slackProvenance(t)}${!text && !meeting && t.source !== 'slack' ? '<p class="muted">No source evidence.</p>' : ''}</div></div></details>`;
}

function todoRenderSuggested() {
  const box = $(".sugg", todo.el);
  box.innerHTML = !workspaceUI.archive && view.dataset.tab !== 'home' && todo.suggested.filter(taskInScope).length ? `<div class="muted">Suggested for review (meetings and Slack):</div>` + todo.suggested.filter(taskInScope).map((t) => `
    <div class="sugg-item" data-id="${esc(t.id)}">
      <div><div>${esc(t.title)}</div>${t.due_date ? `<div class="muted">${esc(deadlineLabel(t.due_date))}</div>` : ""}<div class="muted">${esc(t.body)}</div></div>
      <div class="actions">${taskEvidenceMenu(t)}<button class="primary s-accept">Save</button><button class="s-dismiss">Dismiss</button></div>
    </div>`).join("") : "";
}

function todoInsertAfter(idx) {
  const t = { id: newId(), title: "", body: "", done: false, in_progress: false, snoozed_until: null, done_at: null, due_date: null, workstream_id: workspaceUI.scope ? [...workspaceUI.scope][0] : 'other' };
  todo.items.splice(idx + 1, 0, t);
  todoRenderItems(t.id);
  todoEdited();
}

async function todoLoad() {
  const d = await api("/api/todos");
  if (!todo.loaded) { todo.items = d.items; todo.base = snap(d.items); todo.version = d.version; todo.loaded = true; todoRenderItems(); }
  todoSlackStatus(d.slack_poll);
  todo.suggested = d.suggested;
  todoRenderSuggested();
  todoStatus();
}

(function wireTodo() {
  const el = todo.el;
  el.addEventListener('toggle', event => {
    const menu = event.target;
    if (!menu.matches?.('.task-evidence-menu') || menu.open) return;
    menu.querySelector('.task-evidence').hidden = true;
    menu.querySelector('.evidence-view').setAttribute('aria-expanded', 'false');
  }, true);
  // Drag to reorder (open items only), by the grip so text stays selectable.
  let dragId = null;
  const clearMarks = () => el.querySelectorAll(".drop-before,.drop-after").forEach((r) => r.classList.remove("drop-before", "drop-after"));
  el.addEventListener("pointerdown", (e) => {
    const g = e.target.closest(".drag"); if (!g || !g.textContent) return;
    g.closest(".todo-item").draggable = true;
  });
  el.addEventListener("dragstart", (e) => {
    const row = e.target.closest?.(".todo-item"); if (!row || !row.draggable) return;
    dragId = row.dataset.id; row.classList.add("dragging");
    e.dataTransfer.effectAllowed = "move"; e.dataTransfer.setData("text/plain", "");
  });
  el.addEventListener("dragover", (e) => {
    const row = e.target.closest(".items > .todo-item"); if (!dragId || !row || row.dataset.id === dragId) return;
    clearMarks();
    if (!canReorder(todo.items.find((t) => t.id === dragId), todo.items.find((t) => t.id === row.dataset.id))) return;
    e.preventDefault();
    const r = row.getBoundingClientRect(), after = e.clientY > r.top + r.height / 2;
    clearMarks(); row.classList.add(after ? "drop-after" : "drop-before");
  });
  el.addEventListener("drop", (e) => {
    const row = e.target.closest(".items > .todo-item"); if (!dragId || !row) return;
    if (row.dataset.id === dragId || !canReorder(todo.items.find((t) => t.id === dragId), todo.items.find((t) => t.id === row.dataset.id))) return;
    e.preventDefault();
    const after = row.classList.contains("drop-after");
    const from = todo.items.findIndex((x) => x.id === dragId);
    const [moved] = todo.items.splice(from, 1);
    let to = todo.items.findIndex((x) => x.id === row.dataset.id);
    todo.items.splice(after ? to + 1 : to, 0, moved);
    dragId = null; todoRenderItems(); todoEdited();
  });
  el.addEventListener("dragend", (e) => {
    const row = e.target.closest?.(".todo-item");
    if (row) { row.draggable = false; row.classList.remove("dragging"); }
    dragId = null; clearMarks();
  });
  const itemOf = (e) => { const row = e.target.closest(".todo-item"); return row && [row, todo.items.findIndex((x) => x.id === row.dataset.id)]; };
  el.addEventListener("input", (e) => {
    const hit = itemOf(e); if (!hit) return;
    const [row, i] = hit;
    if (e.target.classList.contains("tt")) todo.items[i].title = e.target.value;
    else if (e.target.classList.contains("body")) {
      todo.items[i].body = e.target.value;
      $(".tgl", row).classList.toggle("has-body", !!e.target.value);
    } else return;
    todoEdited();
  });
  el.addEventListener("change", (e) => {
    if (e.target.classList.contains("task-workstream")) {
      const hit = itemOf(e); if (!hit) return;
      todo.items[hit[1]].workstream_id = e.target.value; todoEdited(); todoRenderKeepFocus(); return;
    }
    if (e.target.classList.contains("due-date")) {
      const hit = itemOf(e); if (!hit || !e.target.validity.valid) return;
      todo.items[hit[1]].due_date = e.target.value || null;
      todoEdited(); todoRenderKeepFocus(); return;
    }
    if (!e.target.classList.contains("chk")) return;
    const [row, i] = itemOf(e);
    const t = todo.items[i];
    t.done = e.target.checked;
    t.done_at = t.done ? Math.round(Date.now() / 1000) : null;
    if (t.done) t.in_progress = false;
    row.classList.toggle("done", t.done);
    setTimeout(() => { todoRenderItems(); }, 400);  // brief beat so the check registers, then it moves away
    todoEdited();
  });
  el.addEventListener("click", async (e) => {
    const b = e.target.closest("button"); if (!b) return;
    if (b.classList.contains('evidence-view')) {
      const panel = b.parentElement.querySelector('.task-evidence');
      panel.hidden = !panel.hidden; b.setAttribute('aria-expanded', String(!panel.hidden)); return;
    }
    if (b.classList.contains("todo-save")) return todoSave();
    if (b.classList.contains("todo-add")) return todoInsertAfter(todo.items.length - 1);
    const hit = itemOf(e);
    if (hit && b.classList.contains("tgl")) {
      const [row, i] = hit, id = todo.items[i].id;
      todo.open.has(id) ? todo.open.delete(id) : todo.open.add(id);
      $(".tb", row).classList.toggle("hidden", !todo.open.has(id));
      b.textContent = todo.open.has(id) ? "▾" : "▸";
      b.setAttribute('aria-expanded', String(todo.open.has(id)));
      if (todo.open.has(id)) $(".body", row).focus();
      return;
    }
    if (hit && b.classList.contains("due-clear")) {
      todo.items[hit[1]].due_date = null; todoRenderItems(); todoEdited(); return;
    }
    if (hit && b.classList.contains("del")) {
      todo.items.splice(hit[1], 1); todoRenderItems(); todoEdited(); return;
    }
    if (hit && b.classList.contains("prog")) {
      // Starting brings it back and moves it only within its urgency group.
      startTodo(todo.items, hit[1]);
      todoRenderItems(); todoEdited(); return;
    }
    if (hit && b.classList.contains("snz")) {
      const t = todo.items[hit[1]];
      t.snoozed_until = isSnoozed(t) ? null : Math.round(Date.now() / 1000) + WEEK_S;
      todoRenderItems(); todoEdited(); return;
    }
    const s = e.target.closest(".sugg-item"); if (!s) return;
    const sid = s.dataset.id, accept = b.classList.contains("s-accept");
    if (!accept && !b.classList.contains('s-dismiss')) return;
    b.disabled = true;
    try {
      const r = await api(`/api/todos/${encodeURIComponent(sid)}/${accept ? "accept" : "dismiss"}`, { method: "POST" });
      const t = todo.suggested.find((x) => x.id === sid);
      todo.suggested = todo.suggested.filter((x) => x.id !== sid);
      if (accept && t) {
        const item = { ...t, done: false, in_progress: false, snoozed_until: null, done_at: null };
        // If nobody else saved in between, the server list is exactly our base plus this item.
        if (r.version === todo.version + 1) { todo.base = [...todo.base, item]; todo.version = r.version; }
        // Insert above any trailing blank rows, so the empty "To do…" line stays at the bottom.
        let at = todo.items.length;
        while (at > 0 && !todo.items[at - 1].title.trim() && !todo.items[at - 1].body.trim()) at--;
        todo.items.splice(at, 0, item);
        todoRenderItems();
        todoEdited();  // persist the new order
      }
      todoRenderSuggested();
      announce({ type: "todos" });
    } catch (err) { b.disabled = false; alertErr(err); }
  });
  el.addEventListener("keydown", (e) => {
    if (e.key === 'Escape') {
      const menu = e.target.closest('.task-evidence-menu');
      if (menu) {
        e.preventDefault(); menu.open = false;
        menu.querySelector('.task-evidence').hidden = true;
        menu.querySelector('.evidence-view').setAttribute('aria-expanded', 'false');
        menu.querySelector('summary').focus(); return;
      }
    }
    if (!e.target.classList.contains("tt")) return;
    const [, i] = itemOf(e);
    const t = todo.items[i];
    if (e.key === "Enter" && !e.isComposing) { e.preventDefault(); todoInsertAfter(i); }
    else if (e.key === "Backspace" && !e.target.value && !t.body) {
      e.preventDefault();
      todo.items.splice(i, 1);
      todoRenderItems(todo.items[Math.max(0, i - 1)]?.id);
      todoEdited();
    } else if (e.key === "ArrowUp" || e.key === "ArrowDown") {
      const inputs = [...el.querySelectorAll(".items > .todo-item .tt")];
      const index = inputs.indexOf(e.target), target = inputs[index + (e.key === "ArrowUp" ? -1 : 1)];
      if (target) { e.preventDefault(); target.focus(); }
    }
  });
})();

window.addEventListener("keydown", (e) => {
  if ((e.metaKey || e.ctrlKey) && e.key === "s") { e.preventDefault(); if (todo.loaded) todoSave(); MNEditor.flush(); }
});
const noteItems = (notes) => notes.map((n) => `<li><span class="ts" data-ts="${fmtTs(n.offset_s)}">${fmtTs(n.offset_s)}</span>${rich(n.text).replace(/\n/g, "<br>")}</li>`).join("");

// Another tab changed something: refresh just that part, never the box you're typing in.
if (tabs) tabs.onmessage = async ({ data: msg }) => {
  if (msg?.type === 'document' && location.hash === `#/m/${encodeURIComponent(msg.mid)}`) {
    const controller = workspaceUI.meetingDocument;
    if (!controller || controller.session.dirty || controller.session.saving || typing()) return;
    const latest = await api(`/api/meetings/${encodeURIComponent(msg.mid)}/document`).catch(() => null);
    if (!latest || controller !== workspaceUI.meetingDocument || controller.session.dirty || controller.session.saving || typing()) return;
    controller.session.remote = latest; controller.session.document = structuredClone(latest);
    controller.editor.commands.setContent(latest.body, { emitUpdate: false }); controller.session.changed(); return;
  }
  if (msg?.type === "todos") return todoRefresh();
};
// A tab that was in the background (or asleep) may have missed messages: catch up when shown.
document.addEventListener("visibilitychange", () => { if (document.visibilityState === "visible") todoRefresh(); });

window.addEventListener("beforeunload", (e) => {
  if (todo.dirty || todo.saving || MNEditor.pending()) { todoSave(); MNEditor.flush(); e.preventDefault(); e.returnValue = ""; }
});

// ---------------------------------------------------------------- home
function mountHomeSignin() {
  const box = $('#homeSignin'), epoch = workspaceUI.epoch;
  if (!box) return;
  const labels = { snowflake: 'Snowflake', calendar: 'Calendar', slack: 'Slack', drive: 'Drive', gmail: 'Gmail', zoom: 'Zoom' };
  const hints = { snowflake: 'Snowflake Cortex AI and knowledge updates', calendar: 'Your calendar', slack: 'Slack requests and context', drive: 'Google Drive context', gmail: 'Email context for meeting prep', zoom: 'Zoom meeting details' };
  box.innerHTML = `<div class="home-snowflake"><span class="snowflake-status muted" role="status" aria-live="polite">Checking Snowflake...</span><button class="home-snow-signin">Sign in to Snowflake</button><button class="signin-pause">Disable automatic sign-in</button></div><button class="signin-icon" aria-label="Sign-in options" aria-expanded="false" aria-controls="signinPanel" title="Sign in for Snowflake AI, Calendar, Slack, or Drive" hidden><svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="8" cy="8" r="4"/><path d="m11 11 9 9m-4-4 3-3m-6 0 3-3"/></svg></button>
    <div id="signinPanel" class="menu-panel" hidden><div class="signin-services"></div><p class="muted" role="status" aria-live="polite"></p><button class="signin-dismiss">Dismiss</button></div>`;
  const icon = $('.signin-icon', box), panel = $('#signinPanel', box), services = $('.signin-services', box), message = $('#signinPanel [role="status"]', box);
  let renderedState = '';
  const snowStatus = $('.snowflake-status', box), snowButton = $('.home-snow-signin', box), pause = $('.signin-pause', box);
  snowButton.onclick = () => signin.uncertain ? refreshSignin() : startSignin('snowflake');
  pause.onclick = () => { signin.paused = true; consumeAutoSignin(); authEmit(); };
  const current = () => epoch === workspaceUI.epoch && box.isConnected && view.dataset.tab === 'home';
  const close = () => { panel.hidden = true; icon.setAttribute('aria-expanded', 'false'); icon.focus(); };
  icon.onclick = () => { panel.hidden = !panel.hidden; icon.setAttribute('aria-expanded', String(!panel.hidden)); if (!panel.hidden) services.querySelector('button:not(:disabled)')?.focus(); };
  $('.signin-dismiss', box).onclick = close;
  box.onkeydown = event => { if (event.key === 'Escape') { event.preventDefault(); close(); } };
  const draw = states => {
    const busy = authBusy(), snow = states.snowflake?.status;
    $('.home-snowflake', box).hidden = !!states.snowflake?.not_needed && !signin.uncertain;
    snowStatus.textContent = signin.message || (signin.uncertain ? 'Snowflake status unavailable' : snow === 'signed_in' ? 'Snowflake signed in' : snow === 'signing_in' || signin.posting ? 'Snowflake signing in...' : snow === 'error' ? 'Snowflake sign-in failed. Retry sign-in.' : snow === 'idle' ? 'Snowflake signed out' : 'Checking Snowflake...');
    snowButton.hidden = snow === 'signed_in' && !signin.uncertain;
    snowButton.disabled = busy;
    snowButton.textContent = signin.uncertain ? 'Check Snowflake status' : snow === 'error' ? 'Retry Snowflake sign-in' : 'Sign in to Snowflake';
    pause.hidden = signin.attempted || signin.paused || snow === 'signed_in' || !navigator.locks?.request;
    pause.title = 'Prevents a future automatic attempt; does not cancel backend sign-in';
    const needed = Object.keys(labels).filter(service => service in states && states[service]?.status !== 'signed_in');
    icon.hidden = !needed.length;
    icon.classList.toggle('signing-in', busy);
    icon.setAttribute('aria-label', busy ? 'Sign-in in progress; view status' : 'Sign-in options');
    if (!needed.length) { panel.hidden = true; icon.setAttribute('aria-expanded', 'false'); }
    const signature = JSON.stringify([busy, signin.uncertain, needed.map(service => [service, states[service]?.status])]);
    if (signature === renderedState) return;
    renderedState = signature;
    services.replaceChildren();
    for (const service of needed) {
      const state = states[service]?.status;
      const button = document.createElement('button');
      button.textContent = `${labels[service]}${state === 'signing_in' ? ' - signing in...' : state === 'error' ? ' - retry sign-in' : ' - sign in'}`;
      button.title = hints[service]; button.disabled = busy;
      if (signin.uncertain) button.textContent = `${labels[service]} - check status`;
      button.onclick = () => { if (current()) signin.uncertain ? refreshSignin() : startSignin(service); };
      services.append(button);
    }
  };
  const listener = () => {
    if (!current()) return false;
    draw(signin.states); message.textContent = signin.message;
  };
  signin.listeners.add(listener); listener(); refreshSignin();
}

function calendarInsightsHtml(data) {
  if (!data) return '<section class="card calendar-insights" aria-label="Calendar insights"><p>Calendar insights unavailable. Waiting for a successful refresh.</p></section>';
  const stale = data.status !== "ready";
  if (!stale && !data.conflicts.length && !data.notices.length) return "";
  const source = (ev) => `${esc(ev.title)} (${ev.all_day ? "all day" : esc(fmtDate(ev.start_ts)) + " - " + esc(fmtDate(ev.end_ts))})`;
  return `<section class="card calendar-insights" aria-labelledby="calendarInsightHeading">
    <h2 id="calendarInsightHeading">Calendar &amp; location: ${esc(data.day)}</h2>
    ${stale ? `<p class="muted">${data.status === "stale" ? "Stale calendar data" : "Calendar insights unavailable"}. Last fetched: ${esc(fmtDate(data.freshness.fetched_at)) || "unknown"}. This is not an all-clear; waiting for a successful refresh.</p>` : ""}
    ${data.conflicts.length ? `<ul>${data.conflicts.map((conflict) => `<li><strong>${conflict.kind === "definite" ? "Overlap" : "Potential conflict (tentative / unanswered)"}</strong>: ${conflict.events.map(source).join(" and ")}</li>`).join("")}</ul>` : ""}
    ${data.notices.length ? `<ul>${data.notices.map((notice) => `<li><strong>${esc(notice.kind)}${notice.potential ? " (potential)" : ""}</strong>: ${notice.evidence.map(esc).join("; ")}<div class="muted">Source: ${source(notice.source)}</div></li>`).join("")}</ul>` : ""}
  </section>`;
}

// Home refreshes only calendar panels, never the mounted task/auth shell.
let homePanel = null;
let upcomingUndo = null;
// Tabs: home = TODO + Upcoming; todos = full TODO list (with Completed) + meeting notes; upcoming = calendar.
async function home(tab = "home") {
  const epoch = workspaceUI.epoch;
  workspaceUI.scope = null; workspaceUI.key = null; workspaceUI.archive = false;
  document.querySelectorAll("#tabs a").forEach((a) => a.classList.toggle("active", a.dataset.tab === tab));
  const wantTodo = tab !== "upcoming", full = tab === "tasks";
  const mounting = view.dataset.tab !== tab || !view.querySelector("#homeRest") || (wantTodo && !view.contains(todo.el));
  if (mounting) {
    view.dataset.tab = tab;
    view.classList.toggle('task-page', full);
    view.innerHTML = (tab === 'home' ? '<div class="row home-heading"><h2>Home</h2><div id="homeSignin"></div></div>' : '') + '<div class="home-grid"><div id="homeTasks"></div><aside id="homeRest"></aside></div><div id="calendarInsights"></div>';
    if (tab === 'home') mountHomeSignin();
    if (wantTodo) $('#homeTasks').append(todo.el);
    $('#homeRest').innerHTML = `<div id="homeConnection" class="muted" role="status">Loading calendar...</div><button id="homeRetry">Retry calendar</button><div id="homeUpcoming"></div><div id="homeRecording"></div><div id="homeCaptures"></div><div class="card row adhoc-card" ${full ? 'hidden' : ''}><input id="adhoc" class="text" placeholder="Meeting title (optional — generated from the discussion if blank)"><button id="adhocBtn" class="primary">Record now</button></div>`;
    $('#adhocBtn').onclick = async () => {
      const title = $('#adhoc').value;
      try {
        const { id } = await api('/api/meetings', { method: 'POST', body: { title } });
        if (id && epoch === workspaceUI.epoch && view.dataset.tab === tab) location.hash = `#/m/${id}`;
      } catch (error) { alertErr(error); }
    };
  }
  if (todo.full !== full || mounting) {
    todo.full = full;
    if (todo.loaded) { todoRenderKeepFocus(); todoRenderSuggested(); }
  }
  if (wantTodo) todoLoad().catch(() => {});
  if (!workspaceUI.streams.length) loadStreams().catch(() => {});
  if (homePanel?.epoch === epoch && homePanel.tab === tab) return homePanel.refresh();
  const current = () => homePanel === panel && epoch === workspaceUI.epoch && view.dataset.tab === tab;
  const panel = {
    epoch, tab, flight: null, delay: 15000,
    receive(state) {
      if (!current()) return;
      renderHomeState(state, full);
      panel.delay = state.meetings.some(meeting => meeting.status === 'processing' || meeting.status === 'capturing') ? 4000 : 15000;
      $('#homeConnection').textContent = '';
      $('#homeRetry').hidden = true;
    },
    refresh() {
      if (!current()) return;
      if (panel.flight) return panel.flight;
      clearTimeout(timer);
      $('#homeRetry').disabled = true;
      panel.flight = Promise.all([
        api('/api/state').then(state => panel.receive(state)).catch(() => {
          if (!current()) return;
          $('#homeConnection').textContent = 'Calendar connection unavailable. Tasks and sign-in remain available. Retry or wait for refresh.';
          $('#homeRetry').hidden = false;
        }),
        boundedRequest('/api/calendar/insights').catch(() => null).then(insights => {
          if (!current()) return;
          $("#calendarInsights").innerHTML = full ? '' : `<details class="compact-insights"><summary>Calendar insights</summary>${calendarInsightsHtml(insights)}</details>`;
        }),
      ]).finally(() => {
        panel.flight = null;
        if (!current()) return;
        $('#homeRetry').disabled = false;
        timer = setTimeout(() => panel.refresh(), panel.delay);
      });
      return panel.flight;
    },
  };
  homePanel = panel;
  $('#homeRetry').onclick = () => panel.refresh();
  return panel.refresh();
}

function renderHomeState(s, full) {
  const responseLabels = { owned: 'Your event', accepted: 'Accepted', tentative: 'Tentative', unanswered: 'Not answered', declined: 'Declined', unknown: 'RSVP unknown' };
  const up = s.upcoming.map((e) => {
    const cls = startCls(e.start_ts);
    return `
    <div class="card row upcoming-card">
      <div class="meeting-copy"><div class="meeting-title">${esc(e.title)}</div><div class="muted">${esc(fmtDate(e.start_ts))}${e.location ? " · " + esc(e.location) : ""}</div><div class="muted">${esc(responseLabels[e.response_state] || 'RSVP unknown')}</div></div>
      <div class="actions">
        ${e.dismissible === true ? `<button data-hide="${esc(e.occurrence_key)}" data-version="${esc(e.occurrence_version)}" aria-label="Hide this occurrence: ${esc(e.title)}">Hide locally</button>` : ''}
        <button data-ev='${esc(JSON.stringify(e))}' data-join="0" class="${e.join_url ? "" : cls}">Take notes</button>
        ${e.join_url ? `<button class="${cls}" data-ev='${esc(JSON.stringify(e))}' data-join="1">Join &amp; take notes</button>` : ""}
      </div>
    </div>`;
  }).join("");
  const upHtml = `<h2>Upcoming</h2>
    ${s.calendar_error ? `<div class="card muted">${esc(s.calendar_error)}</div>` : up || `<div class="muted">No upcoming meetings.</div>`}`;
  const hidden = s.hidden_upcoming || [];
  const hiddenPanel = $('#homeUpcoming details'), hiddenOpen = hiddenPanel?.open;
  const focused = document.activeElement?.dataset;
  $('#homeUpcoming').innerHTML = full ? '' : upHtml + `<p id="upcomingNotice" role="status"></p>`
    + (upcomingUndo ? `<button data-restore="${esc(upcomingUndo)}">Undo last hide</button>` : '')
    + `<details${hiddenOpen ? ' open' : ''}><summary>Hidden locally (${hidden.length})</summary><p class="muted">Only this list changes. Calendar, reminders and recording inputs are unchanged.</p>${hidden.map(e => `<div class="card row"><span>${esc(e.title)} · ${esc(fmtDate(e.start_ts))}</span><button data-restore="${esc(e.occurrence_key)}">Restore occurrence</button></div>`).join('')}</details>`;
  if (!full) {
    for (const button of $('#homeUpcoming').querySelectorAll('[data-hide], [data-restore]')) button.onclick = async () => {
      const key = button.dataset.hide || button.dataset.restore, hiding = !!button.dataset.hide, panel = homePanel;
      button.disabled = true;
      try {
        await boundedRequest('/api/upcoming/' + encodeURIComponent(key) + (hiding ? '/hide' : '/restore'),
          { method: 'POST', ...(hiding ? { body: { occurrence_version: button.dataset.version } } : {}) });
        if (homePanel !== panel) return;
        upcomingUndo = hiding ? key : upcomingUndo === key ? null : upcomingUndo;
        await panel.refresh();
        if (homePanel !== panel) return;
        $('#homeUpcoming [data-restore]')?.focus({ preventScroll: true });
      } catch (error) {
        if (homePanel !== panel) return;
        await panel.refresh();
        if (homePanel !== panel) return;
        $('#upcomingNotice').textContent = error.status === 409 ? 'Occurrence changed. Refreshed; accepted and owned events cannot be hidden.' : 'Local visibility change failed: ' + error.message;
      } finally { if (button.isConnected) button.disabled = false; }
    };
    const matching = [...$('#homeUpcoming').querySelectorAll('button')].find(button =>
      (focused?.hide && button.dataset.hide === focused.hide) || (focused?.restore && button.dataset.restore === focused.restore));
    matching?.focus({ preventScroll: true });
  }
  $("#homeRecording").innerHTML = s.recording ? `<div class="card row"><span class="rec">● Recording in progress</span><a href="#/m/${esc(s.recording)}">Open notes →</a></div>` : '';
  if (!full) renderCaptures(s.meetings || []);
  $("#adhocBtn").textContent = s.recording ? 'Stop current & record new' : 'Record now';
  view.querySelectorAll("button[data-ev]").forEach((b) => (b.onclick = async () => {
    const e = JSON.parse(b.dataset.ev);
    b.disabled = true;
    const requestedFrom = location.hash;
    try {
      const result = await api("/api/meetings", { method: "POST", body: { title: e.title, cal_uid: e.uid, start_ts: e.start_ts, end_ts: e.end_ts, attendees: e.attendees, location: e.location || "", join: b.dataset.join === "1" } });
      if (location.hash !== requestedFrom) throw new Error("Notes navigation changed; meeting was not joined.");
      await openNotes(result.id, result.join_token);
    } catch (err) { alertErr(err); }
    finally { b.disabled = false; }
  }));
}

// Captured sessions: a "capture from URL" form plus recent captures (unread first). The form is
// mounted once so periodic refreshes never clear what's being typed; only the list re-renders.
function renderCaptures(meetings) {
  const box = $('#homeCaptures');
  if (!box) return;
  if (!box.querySelector('#captureForm')) {
    box.innerHTML = `<div class="card capture-card"><div class="row"><strong>Captured sessions</strong><span class="muted" id="captureUnread"></span></div>
      <details id="captureNew"><summary>Capture from URL</summary>
        <form id="captureForm" class="capture-form">
          <input class="text" name="url" type="url" required placeholder="Page URL (agenda, session or video page)">
          <input class="text" name="target" placeholder="Session name to open (optional)">
          <input class="text" name="passcode" type="password" autocomplete="off" placeholder="Passcode (optional, not stored)">
          <input class="text" name="description" placeholder="Description / context (optional)">
          <div class="row"><button class="primary" type="submit">Capture</button><span class="muted" id="captureNotice" role="status"></span></div>
        </form></details><div id="captureList"></div></div>`;
    $('#captureForm').onsubmit = async (ev) => {
      ev.preventDefault();
      const f = ev.target, btn = f.querySelector('button'), val = (n) => f.elements[n].value.trim() || null;
      btn.disabled = true;
      try {
        await api('/api/capture-url', { method: 'POST', body: { url: val('url'), target: val('target'), passcode: val('passcode'), description: val('description') } });
        f.reset();
        $('#captureNotice').textContent = 'Queued. It will appear below and be marked unread when ready.';
        homePanel?.refresh();
      } catch (error) { $('#captureNotice').textContent = 'Could not queue: ' + error.message; }
      finally { btn.disabled = false; }
    };
  }
  const captured = meetings.filter(m => m.captured)
    .sort((a, b) => (b.unread - a.unread) || ((b.rec_started_at || b.created_at || 0) - (a.rec_started_at || a.created_at || 0)))
    .slice(0, 12);
  const unread = meetings.filter(m => m.unread).length;
  $('#captureUnread').textContent = unread ? `${unread} unread` : '';
  $('#captureList').innerHTML = captured.map(m => {
    const busy = m.status === 'capturing' || m.status === 'processing';
    const state = busy ? (m.progress || m.status) : m.status === 'error' ? 'Failed' : '';
    return `<div class="capture-row${m.unread ? ' unread' : ''}">${m.unread ? '<span class="unread-dot" aria-label="Unread"></span>' : ''}<a href="#/m/${esc(m.id)}">${esc(m.title)}</a><span class="muted">${esc(fmtDate(m.rec_started_at || m.created_at))}${state ? ' · ' + esc(state) : ''}</span></div>`;
  }).join('') || '<div class="muted">No captured sessions yet.</div>';
}

async function todoArchive() {
  ++workspaceUI.epoch; disposeEditors(); await loadStreams();
  workspaceUI.scope = null; workspaceUI.key = null; workspaceUI.archive = true;
  view.dataset.tab = 'todo-archive';
  view.innerHTML = '<section class="card"><a href="#/">Back to Home</a><h2>Completed TODOs</h2></section><div id="workspaceTodos"></div>';
  $('#workspaceTodos').append(todo.el); await todoLoad(); todoRenderItems(); todoRenderSuggested();
}

function alertErr(e) { alert(e.message); }

// Background block: prep bullets built before the meeting. Editable in place (saved on blur); each line is
// one bullet. Rebuilding keeps the user's edits server-side.
const PREP_STATUS = { building: "gathering context…", ready: "", empty: "no prior context found",
  needs_signin: "context gathered; sign in to Snowflake to write it up", error: "couldn't prepare" };
async function loadPrep(mid, poll = 0, startTs = 0) {
  const card = $("#prepCard");
  if (!card) return;
  const base = `/api/meetings/${encodeURIComponent(mid)}/prep`;
  let d;
  try { d = await api(base); } catch (e) { return; }
  if (!document.body.contains(card)) return;  // navigated away
  if (!d.prep && startTs && startTs * 1000 < Date.now()) { card.remove(); return; }  // past meeting, never prepared
  const p = d.prep, status = p ? p.status : "none";
  const editing = document.activeElement && document.activeElement.id === "prepText";
  if (editing) return;
  $("#prepStatus").textContent = p ? (PREP_STATUS[status] ?? status) + (p.error ? ` (${p.error})` : "")
    : "prepared ~15 min before the meeting";
  const lines = (p && p.bullets ? p.bullets.split("\n") : []).map((l) => l.replace(/^\s*[-*]\s+/, "")).filter(Boolean);
  const srcs = p ? p.sources : [];
  const srcName = { meeting: "Past meeting", slack: "Slack", drive: "Drive" };
  const btn = status === "needs_signin" || (!d.signed_in && status !== "building")
    ? `<button id="prepGo" data-signin="1">Sign in to prepare</button>`
    : status === "building" ? "" : `<button id="prepGo">${p ? "Refresh" : "Prepare now"}</button>`;
  $("#prepBody").innerHTML = `
    ${lines.length || (p && p.status === "ready") ? `<div id="prepText" class="rt prep-list" contenteditable="true" role="textbox" aria-multiline="true"
      data-placeholder="Add background bullets, one per line">${lines.map((l) => `<div>${rich(l)}</div>`).join("")}</div>` : ""}
    <div class="row" style="margin-top:6px">
      ${srcs.length ? `<details class="muted"><summary>${srcs.length} source${srcs.length > 1 ? "s" : ""}</summary><ul>${srcs.map((s) =>
        `<li>${esc(srcName[s.source] || s.source)}: ${s.url && (SAFE_URL.test(s.url) || s.url.startsWith("#/"))
          ? `<a href="${esc(s.url)}" ${s.url.startsWith("#") ? "" : 'target="_blank" rel="noopener noreferrer"'}>${esc(s.title)}</a>` : esc(s.title)}</li>`).join("")}</ul></details>` : "<span></span>"}
      <span>${btn}</span>
    </div>`;
  const t = $("#prepText");
  if (t) t.onblur = () => {
    const text = domToRich(t).split("\n").map((l) => l.trim()).filter(Boolean).map((l) => "- " + l).join("\n");
    if (text !== (p && p.bullets || "")) api(base, { method: "PUT", body: { bullets: text } }).catch(alertErr);
  };
  const go = $("#prepGo");
  if (go) go.onclick = () => {
    go.disabled = true;
    api(`${base}?signin=${go.dataset.signin ? "true" : "false"}`, { method: "POST" })
      .then(() => setTimeout(() => loadPrep(mid, 1, startTs), 1500)).catch((e) => { go.disabled = false; alertErr(e); });
  };
  if (status === "building" && poll < 120) setTimeout(() => loadPrep(mid, poll + 1, startTs), 3000);
}

// ---------------------------------------------------------------- meeting
// Two animation frames provide a paint opportunity, not a guessed elapsed-time delay.
async function renderNotesThenJoin(mid, token) {
  clearTimeout(timer);
  await meeting(mid);
  const joinedHash = location.hash;
  if (!token) return;
  const note = $("#note");
  await new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve)));
  if (location.hash !== joinedHash || !note || $("#note") !== note
      || !note.isConnected || document.visibilityState !== "visible") {
    throw new Error("Notes are no longer ready; meeting was not joined.");
  }
  note.focus();
  await api(`/api/meetings/${encodeURIComponent(mid)}/notes-ready`, { method: "POST", body: { join_token: token } });
}

async function openNotes(mid, token) {
  if (!await MNEditor.finishAll()) throw new Error('Save or resolve your note draft before navigating.');
  disposeEditors(); delete view.dataset.meeting; workspaceUI.epoch++;
  history.pushState(null, "", `#/m/${encodeURIComponent(mid)}`);
  renderedHash = location.hash;
  const chatHash = location.hash;
  if (typeof window !== 'undefined') window.dispatchEvent(new CustomEvent('mn:route-pending'));
  await renderNotesThenJoin(mid, token);
  if (typeof window !== 'undefined' && window.MNChat && location.hash === chatHash)
    window.dispatchEvent(new CustomEvent('mn:route-success', { detail: { target: window.MNWorkspaceChat.target('document:' + mid, mid) } }));
}

async function startNotes(mid, join, resume = false) {
  const requestedFrom = location.hash;
  const result = await api(`/api/meetings/${encodeURIComponent(mid)}/start`, { method: "POST", body: { join, resume } });
  if (location.hash !== requestedFrom) throw new Error("Notes navigation changed; meeting was not joined.");
  await openNotes(mid, result.join_token);
}

const speakerLabel = (s) => {
  if (['context_inferred', 'diarized', 'user_named', 'platform_mapped'].includes(s.speaker_provenance)) return s.speaker || 'Unknown';
  const channel = s.audio_channel || (['zoom', 'meet'].includes(s.source) ? 'platform' : s.speaker === 'Others' ? 'system' : 'mic');
  return channel === 'mic' ? 'Microphone (identity unknown)' : channel === 'system' ? 'System audio (identity unknown)' : s.speaker || 'Unknown';
};
const SPEAKER_EVIDENCE = {
  platform_display_name: 'Platform-reported display name; account identity and confidence unverified.',
  context_inferred: 'Microphone attributed to you from calendar context; change it under Speakers.',
  diarized: 'One distinct voice; name it under Speakers.',
  user_named: 'Named by you.',
  platform_mapped: 'Zoom display name matched to this voice by timing.',
};
const speakerEvidence = (s) => SPEAKER_EVIDENCE[s.speaker_provenance] || 'Capture channel is not a recognized speaker identity.';

// Speakers panel: who the mic is, and a name for each distinct voice (suggestions need a click).
async function speakerPanel(mid, editable) {
  const box = $("#speakerPanel");
  if (!box) return;
  const d = await api(`/api/meetings/${encodeURIComponent(mid)}/speakers`).catch(() => null);
  if (!d || !Array.isArray(d.speakers) || (!d.mic_owner && !d.speakers.length)) { box.innerHTML = ""; return; }
  const micText = { me: "you", room: "the room (several people)", unsure: "unsure" }[d.mic_owner] || "unknown";
  const opt = (v, label) => `<option value="${v}" ${(d.mic_override || "auto") === v ? "selected" : ""}>${label}</option>`;
  box.innerHTML = `<div class="card compact"><div class="row"><strong>Speakers</strong>
      <span class="muted">Mic is ${esc(micText)}${d.mic_reason ? ` · ${esc(d.mic_reason)}` : ""}</span>
      ${editable ? `<select id="micOwner" aria-label="Who is the microphone">${opt("auto", "Mic: automatic")}${opt("me", "Mic is me")}${opt("room", "Mic is the room")}</select>` : ""}</div>
    ${d.speakers.map((s) => `<div class="row speaker-row" data-cluster="${esc(s.cluster)}">
      <span>${esc(s.cluster.startsWith("mic") ? "Room" : "Remote")} speaker ${esc(s.cluster.split(":S")[1])} <span class="muted">(${Math.round(s.seconds)}s)</span></span>
      ${editable ? `<input class="speaker-name" value="${esc(s.name || "")}" placeholder="Name" maxlength="120" list="speakerSuggestions">
      ${s.suggestion && !s.name ? `<button class="speaker-accept" data-name="${esc(s.suggestion)}">Likely ${esc(s.suggestion)} (${esc(s.suggestion_score)}) — use</button>` : ""}
      ${s.name_source === "zoom" ? `<span class="muted">from Zoom</span>` : ""}` : esc(s.name || "")}</div>`).join("")}
    <details><summary class="muted">Remembered voices</summary><div id="voiceList" class="muted">Loading…</div></details>
    <datalist id="speakerSuggestions">${(d.name_hints || []).map((n) => `<option value="${esc(n)}">`).join("")}</datalist></div>`;
  const post = (path, body) => api(`/api/meetings/${encodeURIComponent(mid)}/${path}`, { method: "POST", body })
    .then(() => setTimeout(() => meeting(mid), 1500)).catch(alertErr);
  api("/api/voices").then(({ voices }) => {
    const list = $("#voiceList");
    if (!list) return;
    list.innerHTML = voices.length ? voices.map((v) => `<div class="row"><span>${esc(v.name)} · ${esc(v.seconds)}s of speech</span><button data-forget="${esc(v.name)}">Forget</button></div>`).join("")
      : "None yet. Naming a speaker with 20s+ of speech remembers their voice for suggestions.";
    for (const b of list.querySelectorAll("[data-forget]"))
      b.onclick = () => api(`/api/voices/${encodeURIComponent(b.dataset.forget)}`, { method: "DELETE" }).then(() => speakerPanel(mid, editable)).catch(alertErr);
  }).catch(() => {});
  const mic = $("#micOwner");
  if (mic) mic.onchange = () => post("mic", { owner: mic.value });
  for (const row of box.querySelectorAll(".speaker-row")) {
    const input = row.querySelector(".speaker-name"), accept = row.querySelector(".speaker-accept");
    if (input) input.onchange = () => post("speakers", { cluster: row.dataset.cluster, name: input.value });
    if (accept) accept.onclick = () => post("speakers", { cluster: row.dataset.cluster, name: accept.dataset.name });
  }
}
const segHtml = (s) => `<div class="seg" data-start="${s.start_s}"><span class="ts" data-ts="${fmtTs(s.start_s)}">${fmtTs(s.start_s)}</span><span class="spk" title="${esc(speakerEvidence(s))}">${esc(speakerLabel(s))}:</span>${esc(s.text)}</div>`;

// Live transcript while recording: committed segments are appended, the provisional tail
// (still being re-transcribed) is shown greyed out. Auto-scrolls unless you've scrolled up.
let liveES = null;
function liveTranscript(mid, after) {
  const box = $("#transcript");
  const atBottom = () => box.scrollHeight - box.scrollTop - box.clientHeight < 40;
  liveES = new EventSource(`/api/meetings/${encodeURIComponent(mid)}/live?after=${after}`);
  const es = liveES;
  es.onmessage = (ev) => {
    const p = JSON.parse(ev.data);
    const stick = atBottom();
    if (p.committed.length) {
      $("#noSegs")?.remove();
      $("#segs").insertAdjacentHTML("beforeend", p.committed.map(segHtml).join(""));
    }
    $("#prov").innerHTML = p.provisional.map((s) =>
      `<div class="seg provisional"><span class="ts">${fmtTs(s.start)}</span><span class="spk">${esc(speakerLabel(s))}:</span>${esc(s.text)}</div>`).join("");
    if (stick) box.scrollTop = box.scrollHeight;
  };
  es.addEventListener("end", () => es.close());
  // Don't let EventSource auto-reconnect with a stale ?after= (it would repeat segments): re-render instead.
  es.onerror = () => { es.close(); if (liveES === es) { liveES = null; timer = setTimeout(() => meeting(mid), 3000); } };
}

async function meeting(mid) {
  if (liveES) { liveES.close(); liveES = null; }
  const notesHash = location.hash;
  const d = await api(`/api/meetings/${encodeURIComponent(mid)}`);
  if (location.hash !== notesHash) throw new Error("Notes navigation changed; meeting was not joined.");
  const m = d.meeting;
  if (m.unread && m.status === 'done') api(`/api/meetings/${encodeURIComponent(mid)}/read`, { method: 'POST' }).catch(() => {});
  const persistentNote = view.dataset.meeting === mid ? $('#note') : null;
  const transcriptOpen = view.dataset.meeting === mid ? $('#transcript')?.open : d.recording;
  view.dataset.meeting = mid;
  const names = [...d.my_names].sort((a, b) => b.length - a.length);
  const sources = Object.keys(d.summaries);
  const preferred = sources.includes(m.transcript_source) ? m.transcript_source : sources[0];
  const elapsed = d.recording && m.rec_started_at ? Date.now() / 1000 - m.rec_started_at : 0;

  view.innerHTML = `
    <div class="row meeting-heading">
      <div class="meeting-copy"><h2 style="margin:0">${esc(m.title)}</h2>
        <div class="muted meeting-metadata"><span>${esc(fmtDate(m.rec_started_at || m.start_ts))} · ${esc(m.attendees || '')}</span><details><summary>See all</summary><div>${esc(m.attendees || 'No attendees')}</div></details></div></div>
      <div class="actions meeting-controls">
        <span class="pill ${esc(m.status)}">${esc(m.status)}</span>
        ${d.recording ? `<span class="rec" id="clock">● ${fmtTs(elapsed)}</span> <span class="muted" id="silence"></span> <button class="danger stop-icon" id="stop" title="Stop and summarize" aria-label="Stop and summarize"><svg viewBox="0 0 24 24" aria-hidden="true"><rect x="6" y="6" width="12" height="12" rx="1"/></svg></button>`
          : m.status === "scheduled" ? `${d.recorder.meeting_id ? `<span class="muted">Stops the current recording →</span> ` : ""}<button id="start" class="${d.join_url ? "" : startCls(m.start_ts)}">Take notes</button>${d.join_url ? ` <button class="${startCls(m.start_ts)}" id="startJoin">Join &amp; take notes</button>` : ""}`
        : ["done", "error"].includes(m.status) && d.audio_available ? `${d.recorder.meeting_id ? `<span class="muted">Stops the current recording →</span> ` : ""}<button id="resume" title="Continue recording; the transcript picks up where it left off">Resume recording</button>` : ""}
      </div>
    </div>
    <div id="meetingAssignment"></div>
    ${m.status === "processing" || m.status === "capturing" ? progressBar(m) : ""}
    ${m.error ? `<div class="card err">${esc(m.error)}</div>` : ""}
    ${m.cal_uid ? `<div class="card compact-background" id="prepCard"><div class="row"><strong>Background</strong><span class="muted" id="prepStatus">…</span></div><details open><summary>Background details</summary><div id="prepBody"></div></details></div>` : ''}
    <div class="grid" style="margin-top:16px">
      <div>
        <div class="card">
          <div class="row"><strong>Meeting document</strong><button id="documentHistory">History / restore</button><button id="documentOriginals">Original resources</button><button id="documentCandidates">Review generated version</button>${m.status === 'done' && d.segments.length ? '<button id="documentRegenerate">Regenerate for review</button>' : ''}</div>
          <div id="documentReview" hidden></div>
          <div id="note" tabindex="0"></div>
        </div>

        ${d.segments.length ? `<div class="card"><button id="askTranscript">Ask about the transcript</button></div>` : ""}
        <div class="card muted">
          <details class="meeting-actions"><summary aria-label="More meeting actions">…</summary><div>${m.status !== "recording" && m.status !== "scheduled" ? `${d.audio_available && m.status !== "processing" ? `<button id="reprocess">Re-transcribe</button> ` : `<span>${m.audio_deleted_at ? "Audio expired; transcript and notes are preserved." : "Audio unavailable or processing."}</span> `}<button id="zoom">Check Zoom transcript</button>` : ""}</div></details></div>
      </div>
      <details class="card transcript" id="transcript" ${transcriptOpen ? 'open' : ''}>
        <summary><strong>Transcript — show / hide</strong><span class="muted">${d.live ? "live" : esc(m.transcript_source || "")}</span></summary>
        <details><summary>Speaker evidence / provider access</summary><p class="muted">The microphone is attributed to you only when calendar context says you're alone; distinct voices are separated after the meeting and stay unnamed until you or Zoom names them. Remembered voices are only suggestions.</p><p class="muted">${esc(m.transcript_import_status || 'No post-meeting import checked.')}</p>${Object.values(d.transcript_capabilities || {}).map((item) => `<p class="muted">${esc(item.status)}: ${esc(item.reason)}</p>`).join('')}</details>
        <div id="speakerPanel"></div>
        <div id="segs">${d.segments.map(segHtml).join("") || `<div class="muted" id="noSegs">${d.live ? "Listening… text appears a few seconds after people speak." : "No transcript yet."}</div>`}</div>
        <div id="prov"></div>
      </details>
    </div>`;

  meetingDocumentControls(mid);
  if (!d.live) speakerPanel(mid, m.status === "done");

  const act = (id, path, body) => { const b = $(id); if (b) b.onclick = () => api(`/api/meetings/${encodeURIComponent(mid)}/${path}`, { method: "POST", body }).then(() => meeting(mid)).catch(alertErr); };
  for (const [selector, join] of [["#start", false], ["#startJoin", true]]) {
    const button = $(selector);
    if (button) button.onclick = async () => {
      button.disabled = true;
      try { await startNotes(mid, join); }
      catch (err) { alertErr(err); }
      finally { button.disabled = false; }
    };
  }
  const resume = $("#resume");
  if (resume) resume.onclick = async () => {
    if (!confirm("Resume recording this meeting? New audio is added to the existing transcript. Your edited notes are kept; a regenerated summary will be offered for review.")) return;
    resume.disabled = true;
    try { await startNotes(mid, false, true); }
    catch (err) { alertErr(err); }
    finally { resume.disabled = false; }
  };
  act("#stop", "stop"); act("#reprocess", "reprocess"); act("#zoom", "zoom");
  if (m.cal_uid) loadPrep(mid, 0, m.start_ts);

  workspaceUI.meetingTiming = { recording: d.recording, startedAt: m.rec_started_at };
  if (persistentNote) {
    $('#note').replaceWith(persistentNote);
    const references = document.createElement('div'); references.dataset.contextReferences = mid; persistentNote.after(references);
    referencePanel(references, 'meeting:' + mid);
    meetingAssignment(mid, d);
    const controller = workspaceUI.meetingDocument;
    if (controller && d.document && !controller.session.dirty && !controller.session.saving && !typing() && d.document.revision !== controller.session.remote.revision) {
      controller.session.remote = d.document; controller.session.document = structuredClone(d.document);
      controller.editor.commands.setContent(d.document.body, { emitUpdate: false });
    }
  } else {
    disposeEditors();
    await meetingEditors(mid, d);
  }

  const askTranscript = $('#askTranscript');
  if (askTranscript) askTranscript.onclick = () => {
    const source = m.transcript_source || d.segments[0]?.source || 'local';
    window.MNChat?.navigate(window.MNWorkspaceChat.target('transcript:' + mid + ':' + source, m.title + ' - transcript'));
    window.MNChat?.open();
  };

  if (d.recording) {
    if (d.live) liveTranscript(mid, d.segments.length ? Math.max(...d.segments.map((s) => s.idx)) : -1);
    const clock = $("#clock");
    // The server's speech meter is the source of truth: re-sync the silence clock every 5 s
    // without re-rendering, so it stays right while the page itself isn't refreshing (e.g. while typing notes).
    let silentAt = Date.now() / 1000 - (d.recorder.silent_s || 0);
    let syncing = false;
    // Recording ended elsewhere (auto-stop, other tab): drop the live controls now, and re-render
    // as soon as the notes editor is idle so in-progress typing is never clobbered.
    const ended = () => {
      clearInterval(tick);
      if (liveES) { liveES.close(); liveES = null; }
      workspaceUI.meetingTiming = { recording: false, startedAt: m.rec_started_at };
      $("#silence")?.remove(); $("#stop")?.remove();
      clock.replaceWith(Object.assign(document.createElement('span'), { className: 'muted', textContent: 'Recording ended' }));
      const rerender = () => {
        if (view.dataset.meeting !== mid || !location.hash.includes(encodeURIComponent(mid))) return;
        if (MNEditor.pending() || typing()) timer = setTimeout(rerender, 2000);
        else meeting(mid);
      };
      rerender();
    };
    const tick = setInterval(async () => {
      if (!document.body.contains(clock)) return clearInterval(tick);
      clock.textContent = "● " + fmtTs(Date.now() / 1000 - m.rec_started_at);
      if (!syncing && document.visibilityState === 'visible' && Math.floor(Date.now() / 1000) % 5 === 0) {
        syncing = true;
        try {
          const r = (await api("/api/state")).recorder;
          if (!document.body.contains(clock) || document.visibilityState !== 'visible') return;
          if (r.meeting_id === mid) silentAt = Date.now() / 1000 - (r.silent_s || 0);
          else return ended();
        } catch (e) { /* keep the last known value */ }
        syncing = false;
      }
      if (!document.body.contains(clock)) return clearInterval(tick);
      const silent = Date.now() / 1000 - silentAt;
      $("#silence").textContent = silent >= 60 ? `no speech for ${Math.floor(silent / 60)} min` : "";
    }, 1000);
  }
  // Keep refreshing while processing, unless the user is typing.
  if (m.status === "processing" || m.status === "capturing") timer = setTimeout(() => { if (!typing() && !MNEditor.pending()) meeting(mid); else timer = setTimeout(() => { if (!MNEditor.pending()) meeting(mid); }, 5000); }, 5000);
}

// Click any timestamp to jump to that point in the transcript.
view.addEventListener("click", (e) => {
  const t = e.target.closest(".ts");
  if (!t) return;
  const sec = tsToSec(t.dataset.ts);
  const segs = [...view.querySelectorAll(".seg")];
  const target = segs.reduce((best, s) => (Math.abs(+s.dataset.start - sec) < Math.abs(+best?.dataset.start - sec) || !best ? s : best), null);
  if (target) { $('#transcript').open = true; target.scrollIntoView({ block: "center", behavior: "smooth" }); target.classList.add("flash"); setTimeout(() => target.classList.remove("flash"), 1500); }
});

// ---------------------------------------------------------------- search
const SEARCH_LABELS = { meeting: 'Meeting', page: 'Note', document: 'Document', resource: 'Resource', linked: 'Linked doc', coco: 'CoCo chat' };
const SEARCH_KINDS = { notes: 'notes', transcript: 'transcript', page: '', document: '', resource: '', linked: '', title: '' };
async function search(q) {
  const data = await api(`/api/search?q=${encodeURIComponent(q)}`);
  const rows = data.results || [];
  const status = data.semantic === 'on'
    ? (data.pending ? `Semantic ranking on · ${data.pending} items still being indexed` : 'Semantic ranking on')
    : `Keyword ranking — sign in to Snowflake for semantic results${data.pending ? ` (${data.pending} items waiting to be indexed)` : ''}`;
  view.innerHTML = `<h2>Results for “${esc(q)}”</h2><div class="muted" style="margin-bottom:8px">${esc(status)}</div>` + (rows.map((r) => {
    const kind = SEARCH_KINDS[r.kind] ?? '';
    const where = kind === 'transcript' && r.anchor ? `transcript @ ${fmtTs(+r.anchor)}` : kind;
    const meta = [SEARCH_LABELS[r.scope] || r.scope, r.ts ? fmtDate(r.ts) : '', where, r.archived ? 'archived workstream' : ''].filter(Boolean).join(' · ');
    const safeUrl = r.external ? (/^https:\/\//.test(r.url) ? r.url : '#') : r.url;
    return `<a href="${esc(safeUrl)}"${r.external ? ' target="_blank" rel="noopener noreferrer"' : ''} style="color:inherit;text-decoration:none"><div class="card">
      <div class="row"><strong>${esc(r.title || 'Untitled')}</strong><span class="muted">${esc(meta)}</span></div>
      <div>${esc(r.snippet || '').replace(/\[(.+?)\]/g, "<mark>$1</mark>")}</div>
    </div></a>`;
  }).join("") || `<div class="muted">No matches.</div>`);
}

$("#searchForm").onsubmit = (e) => { e.preventDefault(); const q = $("#q").value.trim(); if (q) location.hash = `#/search/${encodeURIComponent(q)}`; };

function route() {
  if (typeof todoScrollCleanup === 'function') { todoScrollCleanup(); todoScrollCleanup = null; }
  homePanel = null;
  clearTimeout(timer);
  clearTimeout(signin.timer);
  todo.signinBusy = false;
  if (liveES) { liveES.close(); liveES = null; }
  disposeTaskWorkspace();
  if (typeof window !== 'undefined') window.dispatchEvent(new CustomEvent('mn:route-pending'));
  const h = location.hash, routeEpoch = navigationEpoch;
  const routeSuccess = () => {
    if (typeof window === 'undefined' || !window.MNChat) return;
    if (routeEpoch !== navigationEpoch || location.hash !== h) return;
    let ref = null;
    const page = h.match(/^#\/p\/([^/]+)$/), component = h.match(/^#\/m\/([^?]+)\?component=(summary|transcript)&source=(\w+)$/);
    if (page) ref = 'page:' + decodeURIComponent(page[1]);
    else if (component) ref = component[2] + ':' + decodeURIComponent(component[1]) + ':' + component[3];
    else if (view.dataset.meeting && /^#\/m\//.test(h)) ref = 'document:' + view.dataset.meeting;
    window.dispatchEvent(new CustomEvent('mn:route-success', { detail: { hash: h,
      target: ref ? window.MNWorkspaceChat.target(ref, view.querySelector('h2')?.textContent || workspaceUI.chatEditor?.controller.session.document.title || ref) : null } }));
  };
  let m;
  if (MNEditor.internalRef(h)) { openContextRef(MNEditor.internalRef(h)).catch(alertErr); }
  else if ((m = h.match(/^#\/m\/([A-Za-z0-9_-]+)\?component=(summary|transcript)&source=(local|zoom|zoom_native|live)$/))) {
    const [, mid, component, source] = m;
    meeting(mid).then(async () => {
      if (component === 'transcript') {
        const data = await api(`/api/meetings/${encodeURIComponent(mid)}/transcripts/${source}`);
        if (location.hash !== h) return;
        const panel = $('#transcript'); if (panel) {
          $('#segs').innerHTML = data.segments.map(segHtml).join('') || '<p>No transcript for this source.</p>';
          panel.open = true; panel.scrollIntoView?.({ block: 'center' });
        }
      }
      else {
        const data = await api(`/api/meetings/${encodeURIComponent(mid)}/summaries/${source}`);
        if (location.hash !== h) return;
        const panel = $('#documentReview'); panel.hidden = false;
        panel.textContent = 'Original generated resource (read-only): ' + source;
        panel.append(MNEditor.render(MNEditor.fromMarkdown(data.markdown)));
      }
    }).then(routeSuccess).catch(alertErr);
  }
  else if ((m = h.match(/^#\/m\/([^?]+)(?:\?(?:join=([A-Za-z0-9_-]+)|block=([A-Za-z0-9-]+)|t=([0-9.]+)))?$/))) {
    const mid = decodeURIComponent(m[1]), token = m[2];
    // Remove the one-shot token before any refresh; only this navigation may consume it.
    if (token) history.replaceState(null, "", `#/m/${encodeURIComponent(mid)}`);
    renderedHash = location.hash;
    const blockId = m[3], seekTs = m[4];
    renderNotesThenJoin(mid, token).then(() => {
      if (seekTs) {
        const segs = [...view.querySelectorAll('.seg')];
        const target = segs.reduce((best, el) => (!best || Math.abs(+el.dataset.start - +seekTs) < Math.abs(+best.dataset.start - +seekTs) ? el : best), null);
        if (target) { $('#transcript').open = true; target.scrollIntoView({ block: 'center' }); target.classList.add('flash'); setTimeout(() => target.classList.remove('flash'), 1500); }
      }
      if (blockId) {
        const block = view.querySelector(`[data-block-id="${CSS.escape(blockId)}"]`);
        if (block) block.scrollIntoView({ block: 'center' });
        else openContextRef('document:' + mid + ':' + blockId).catch(alertErr);
      }
    }).then(() => { if (routeEpoch !== navigationEpoch || typeof window === 'undefined' || !window.MNChat) return; if (token) window.dispatchEvent(new CustomEvent('mn:route-success', { detail: { target: window.MNWorkspaceChat.target('document:' + mid, mid) } })); else routeSuccess(); }).catch(alertErr);
  }
  else if ((m = h.match(/^#\/search\/(.+)$/))) search(decodeURIComponent(m[1])).then(routeSuccess).catch((e) => (view.textContent = e.message));
  else if ((m = h.match(/^#\/w\/([^/]+)\/archive$/))) workspaceHome(decodeURIComponent(m[1]), true).then(routeSuccess).catch(alertErr);
  else if (h === '#/archive') todoArchive().then(routeSuccess).catch(alertErr);
  else if ((m = h.match(/^#\/w\/([^/]+)$/))) workspaceHome(decodeURIComponent(m[1])).then(routeSuccess).catch(alertErr);
  else if ((m = h.match(/^#\/p\/([^/]+)$/))) notePage(decodeURIComponent(m[1])).then(routeSuccess).catch(alertErr);
  else if ((m = h.match(/^#\/n\/([^/]+)\/(\d+)$/))) {
    const mid = decodeURIComponent(m[1]), nid = m[2];
    history.replaceState(null, '', `#/m/${encodeURIComponent(mid)}`);
    renderedHash = location.hash;
    meeting(mid).then(async () => {
      const note = await api(`/api/meetings/${encodeURIComponent(mid)}/notes/${nid}`);
      const block = note.block_ids?.[0];
      if (block) view.querySelector(`[data-block-id="${CSS.escape(block)}"]`)?.scrollIntoView({ block: 'center' });
    }).then(() => { if (routeEpoch === navigationEpoch && typeof window !== 'undefined' && window.MNChat) window.dispatchEvent(new CustomEvent('mn:route-success', { detail: { target: window.MNWorkspaceChat.target('document:' + mid, mid) } })); }).catch(alertErr);
  }
  else if ((m = h.match(/^#\/task\/([A-Za-z0-9_-]+)$/))) taskWorkspace(m[1]).then(routeSuccess).catch(alertErr);
  else if ((m = h.match(/^#\/(resource|client|concept|person)\/([A-Za-z0-9_-]+)$/))) { disposeEditors(); graphNodeDetail(m[1] + ':' + m[2], view).then(routeSuccess).catch(alertErr); }
  else if (h === '#/graph') knowledgeGraph().then(routeSuccess).catch(alertErr);
  else if (h === '#/settings') {
    disposeEditors(); view.dataset.tab = 'settings';
    document.querySelectorAll('#tabs a').forEach((a) => a.classList.toggle('active', a.dataset.tab === 'settings'));
    window.MNSettings.settingsPage(view).then(routeSuccess).catch(alertErr);
  }
  else if (h === '#/tasks') home('tasks').then(routeSuccess).catch(alertErr);
  else if (h === "#/todos") workspaceHome().then(routeSuccess).catch(alertErr);
  else if (h === "#/upcoming") home("upcoming").then(routeSuccess).catch(alertErr);
  else home().then(routeSuccess).catch(alertErr);
}
let renderedHash = location.hash;
let navigationEpoch = 0;
window.addEventListener("hashchange", async () => {
  const epoch = ++navigationEpoch, destination = location.hash;
  const finished = await MNEditor.finishAll();
  if (epoch !== navigationEpoch) return;
  if (!finished) { history.replaceState(null, '', renderedHash || '#/'); return; }
  renderedHash = destination;
  disposeEditors(); delete view.dataset.meeting; workspaceUI.epoch++; route();
});
route();
pollRecording();

// Refresh calendar labels after midnight and snoozed TODOs when they expire.
let todoDay = localDateString();
setInterval(() => {
  const day = localDateString();
  if (todo.loaded && day !== todoDay && !typing()) {
    todoDay = day; todoRenderKeepFocus();
  }
  if (todo.loaded && todo.items.some((t) => t.snoozed_until && t.snoozed_until * 1000 <= Date.now()
      && $(`details.snoozed .todo-item[data-id="${CSS.escape(t.id)}"]`, todo.el))) todoRenderKeepFocus();
}, 600000);
