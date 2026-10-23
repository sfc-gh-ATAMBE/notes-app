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

async function api(path, opts = {}) {
  const r = await fetch(path, { headers: { "Content-Type": "application/json" }, ...opts, body: opts.body ? JSON.stringify(opts.body) : undefined });
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(data.detail || r.statusText);
  return data;
}

// Minimal, safe markdown: escape first, then add a few formatting rules.
function md(src, names) {
  const nameRx = names && names.length ? new RegExp(`\\b(${names.map((n) => n.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")).join("|")})\\b`, "gi") : null;
  const inline = (t) => {
    t = esc(t)
      .replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>")
      .replace(/`([^`]+)`/g, "<code>$1</code>")
      .replace(/\((\d{1,2}:\d{2}(?::\d{2})?)\)/g, (m, ts) => `(<span class="ts" data-ts="${ts}">${ts}</span>)`);
    return nameRx ? t.replace(nameRx, "<mark>$1</mark>") : t;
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
  open: new Set(), saveTimer: null, el: document.createElement("section"),
  get dirty() { return this.ver !== this.savedVer; },
};
const newId = () => (crypto.randomUUID ? crypto.randomUUID() : Date.now().toString(36) + Math.random().toString(36).slice(2, 10));

todo.el.className = "card todo";
todo.el.innerHTML = `
  <div class="row"><h2>TODO</h2><span class="grow"></span><span class="todo-status muted"></span><button class="todo-save">Save</button></div>
  <div class="sugg"></div>
  <div class="items"></div>
  <button class="todo-add linkish">+ Add item</button>`;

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

async function todoSave() {
  clearTimeout(todo.saveTimer);
  if (!todo.dirty) return;
  if (todo.saving) { todo.saveTimer = setTimeout(todoSave, 500); return; }
  const sent = todo.ver;
  todo.saving = true; todoStatus();
  try {
    await api("/api/todos", { method: "PUT", body: { items: todo.items.map(({ id, title, body, done }) => ({ id, title, body, done: !!done })) } });
    todo.savedVer = sent; todo.failed = false;
  } catch (e) {
    todo.failed = true;
    todo.saveTimer = setTimeout(todoSave, 5000);
  }
  todo.saving = false; todoStatus();
}

function todoRenderItems(focusId, focusEnd = true) {
  const box = $(".items", todo.el);
  box.innerHTML = todo.items.map((t) => `
    <div class="todo-item${t.done ? " done" : ""}" data-id="${esc(t.id)}">
      <button class="tgl${t.body ? " has-body" : ""}" title="Details">${todo.open.has(t.id) ? "▾" : "▸"}</button>
      <input type="checkbox" class="chk" ${t.done ? "checked" : ""}>
      <input class="tt" placeholder="To do…">
      <button class="del" title="Delete">×</button>
      <div class="tb${todo.open.has(t.id) ? "" : " hidden"}"><textarea class="body" placeholder="Details, links, sub-steps…"></textarea></div>
    </div>`).join("") || `<div class="muted empty">Nothing here yet. Click “Add item” or save a suggestion.</div>`;
  box.querySelectorAll(".todo-item").forEach((row) => {
    const t = todo.items.find((x) => x.id === row.dataset.id);
    $(".tt", row).value = t.title;  // set as values, never as HTML
    $(".body", row).value = t.body;
  });
  if (focusId) {
    const inp = $(`.todo-item[data-id="${CSS.escape(focusId)}"] .tt`, box);
    if (inp) { inp.focus(); const n = focusEnd ? inp.value.length : 0; inp.setSelectionRange(n, n); }
  }
}

function todoRenderSuggested() {
  const box = $(".sugg", todo.el);
  box.innerHTML = todo.suggested.length ? `<div class="muted">Suggested from your meetings (your action items):</div>` + todo.suggested.map((t) => `
    <div class="sugg-item" data-id="${esc(t.id)}">
      <div><div>${esc(t.title)}</div><div class="muted">${esc(t.body)}${t.meeting_id ? ` · <a href="#/m/${esc(t.meeting_id)}">open meeting</a>` : ""}</div></div>
      <div class="actions"><button class="primary s-accept">Save</button><button class="s-dismiss">Dismiss</button></div>
    </div>`).join("") : "";
}

function todoInsertAfter(idx) {
  const t = { id: newId(), title: "", body: "", done: false };
  todo.items.splice(idx + 1, 0, t);
  todoRenderItems(t.id);
  todoEdited();
}

async function todoLoad() {
  const d = await api("/api/todos");
  if (!todo.loaded) { todo.items = d.items; todo.loaded = true; todoRenderItems(); }
  todo.suggested = d.suggested;
  todoRenderSuggested();
  todoStatus();
}

(function wireTodo() {
  const el = todo.el;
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
    if (!e.target.classList.contains("chk")) return;
    const [row, i] = itemOf(e);
    todo.items[i].done = e.target.checked;
    row.classList.toggle("done", e.target.checked);
    todoEdited();
  });
  el.addEventListener("click", async (e) => {
    const b = e.target.closest("button"); if (!b) return;
    if (b.classList.contains("todo-save")) return todoSave();
    if (b.classList.contains("todo-add")) return todoInsertAfter(todo.items.length - 1);
    const hit = itemOf(e);
    if (hit && b.classList.contains("tgl")) {
      const [row, i] = hit, id = todo.items[i].id;
      todo.open.has(id) ? todo.open.delete(id) : todo.open.add(id);
      $(".tb", row).classList.toggle("hidden", !todo.open.has(id));
      b.textContent = todo.open.has(id) ? "▾" : "▸";
      if (todo.open.has(id)) $(".body", row).focus();
      return;
    }
    if (hit && b.classList.contains("del")) {
      todo.items.splice(hit[1], 1); todoRenderItems(); todoEdited(); return;
    }
    const s = e.target.closest(".sugg-item"); if (!s) return;
    const sid = s.dataset.id, accept = b.classList.contains("s-accept");
    b.disabled = true;
    try {
      await api(`/api/todos/${encodeURIComponent(sid)}/${accept ? "accept" : "dismiss"}`, { method: "POST" });
      const t = todo.suggested.find((x) => x.id === sid);
      todo.suggested = todo.suggested.filter((x) => x.id !== sid);
      if (accept && t) {
        // Insert above any trailing blank rows, so the empty "To do…" line stays at the bottom.
        let at = todo.items.length;
        while (at > 0 && !todo.items[at - 1].title.trim() && !todo.items[at - 1].body.trim()) at--;
        todo.items.splice(at, 0, { id: t.id, title: t.title, body: t.body, done: false });
        todoRenderItems();
        todoEdited();  // persist the new order
      }
      todoRenderSuggested();
    } catch (err) { b.disabled = false; alertErr(err); }
  });
  el.addEventListener("keydown", (e) => {
    if (!e.target.classList.contains("tt")) return;
    const [, i] = itemOf(e);
    const t = todo.items[i];
    if (e.key === "Enter" && !e.isComposing) { e.preventDefault(); todoInsertAfter(i); }
    else if (e.key === "Backspace" && !e.target.value && !t.body) {
      e.preventDefault();
      todo.items.splice(i, 1);
      todoRenderItems(todo.items[Math.max(0, i - 1)]?.id);
      todoEdited();
    } else if (e.key === "ArrowUp" && i > 0) { e.preventDefault(); $(`.todo-item[data-id="${CSS.escape(todo.items[i - 1].id)}"] .tt`, el).focus(); }
    else if (e.key === "ArrowDown" && i < todo.items.length - 1) { e.preventDefault(); $(`.todo-item[data-id="${CSS.escape(todo.items[i + 1].id)}"] .tt`, el).focus(); }
  });
})();

window.addEventListener("keydown", (e) => {
  if ((e.metaKey || e.ctrlKey) && e.key === "s" && todo.loaded) { e.preventDefault(); todoSave(); }
});
window.addEventListener("beforeunload", (e) => {
  if (todo.dirty || todo.saving) { todoSave(); e.preventDefault(); e.returnValue = ""; }
});

// ---------------------------------------------------------------- home
async function home() {
  if (!view.contains(todo.el)) {
    view.innerHTML = '<div id="homeRest"></div>';
    view.prepend(todo.el);  // kept across refreshes so typing is never interrupted
  }
  todoLoad().catch(() => {});
  const s = await api("/api/state");
  $("#recBadge").classList.toggle("hidden", !s.recording);
  const up = s.upcoming.map((e) => `
    <div class="card row">
      <div><div>${esc(e.title)}</div><div class="muted">${esc(fmtDate(e.start_ts))}${e.location ? " · " + esc(e.location) : ""}</div></div>
      <div class="actions">
        <button data-ev='${esc(JSON.stringify(e))}' data-join="0" class="${e.join_url ? "" : "primary"}">Take notes</button>
        ${e.join_url ? `<button class="primary" data-ev='${esc(JSON.stringify(e))}' data-join="1">Join &amp; take notes</button>` : ""}
      </div>
    </div>`).join("");
  const past = s.meetings.map((m) => `
    <a href="#/m/${esc(m.id)}"><div class="card row">
      <div><div>${esc(m.title)}</div><div class="muted">${esc(fmtDate(m.rec_started_at || m.start_ts))}${m.transcript_source ? " · " + esc(m.transcript_source) + " transcript" : ""}</div></div>
      <span class="pill ${esc(m.status)}">${m.status === "processing" ? `processing ${progressPct(m.progress)}%` : esc(m.status)}</span>
    </div></a>`).join("");
  $("#homeRest").innerHTML = `
    ${s.recording ? `<div class="card row"><span class="rec">● Recording in progress</span><a href="#/m/${esc(s.recording)}">Open notes →</a></div>` : ""}
    <div class="card row">
      <input id="adhoc" class="text" placeholder="Meeting title (optional — generated from the discussion if blank)">
      <button id="adhocBtn" class="primary">${s.recording ? "Stop current &amp; record new" : "Record now"}</button>
    </div>
    <h2>Upcoming</h2>
    ${s.calendar_error ? `<div class="card muted">${esc(s.calendar_error)}</div>` : up || `<div class="muted">No upcoming meetings.</div>`}
    <h2>Meetings</h2>
    <div class="list">${past || `<div class="muted">No meetings yet.</div>`}</div>`;
  $("#adhocBtn").onclick = async () => {
    const { id } = await api("/api/meetings", { method: "POST", body: { title: $("#adhoc").value } }).catch(alertErr);
    if (id) location.hash = `#/m/${id}`;
  };
  view.querySelectorAll("button[data-ev]").forEach((b) => (b.onclick = async () => {
    const e = JSON.parse(b.dataset.ev);
    const { id } = await api("/api/meetings", { method: "POST", body: { title: e.title, cal_uid: e.uid, start_ts: e.start_ts, end_ts: e.end_ts, attendees: e.attendees, location: e.location || "", join: b.dataset.join === "1" } }).catch(alertErr);
    if (id) location.hash = `#/m/${id}`;
  }));
  timer = setTimeout(home, s.meetings.some((m) => m.status === "processing") ? 4000 : 15000);
}

function alertErr(e) { alert(e.message); }

// ---------------------------------------------------------------- meeting
async function meeting(mid) {
  const d = await api(`/api/meetings/${encodeURIComponent(mid)}`);
  const m = d.meeting;
  $("#recBadge").classList.toggle("hidden", !d.recording);
  const names = [...d.my_names].sort((a, b) => b.length - a.length);
  const sources = Object.keys(d.summaries);
  const preferred = sources.includes(m.transcript_source) ? m.transcript_source : sources[0];
  const elapsed = d.recording && m.rec_started_at ? Date.now() / 1000 - m.rec_started_at : 0;

  view.innerHTML = `
    <div class="row">
      <div><h2 style="margin:0">${esc(m.title)}</h2>
        <div class="muted">${esc(fmtDate(m.rec_started_at || m.start_ts))} · ${esc(m.attendees || "")}</div></div>
      <div>
        <span class="pill ${esc(m.status)}">${esc(m.status)}</span>
        ${d.recording ? `<span class="rec" id="clock">● ${fmtTs(elapsed)}</span> <span class="muted" id="silence"></span> <button class="danger" id="stop">Stop &amp; summarize</button>`
          : m.status === "scheduled" ? `${d.recorder.meeting_id ? `<span class="muted">Stops the current recording →</span> ` : ""}<button id="start" class="${d.join_url ? "" : "primary"}">Take notes</button>${d.join_url ? ` <button class="primary" id="startJoin">Join &amp; take notes</button>` : ""}` : ""}
      </div>
    </div>
    ${m.status === "processing" ? progressBar(m) : ""}
    ${m.error ? `<div class="card err">${esc(m.error)}</div>` : ""}
    <div class="grid" style="margin-top:16px">
      <div>
        <div class="card">
          <div class="row"><strong>My notes</strong><span class="muted">timestamped to the recording</span></div>
          <ul class="notes">${d.notes.map((n) => `<li><span class="ts" data-ts="${fmtTs(n.offset_s)}">${fmtTs(n.offset_s)}</span>${esc(n.text)}</li>`).join("")}</ul>
          <textarea id="note" placeholder="Type a note, ⌘↩ to add"></textarea>
        </div>
        ${sources.length ? `<div class="card">
          <div class="row tabs"><strong>Summary</strong><span>${sources.map((s) => `<button data-src="${esc(s)}">${esc(s === "zoom_native" ? "Zoom AI" : s)}</button>`).join(" ")}</span></div>
          <div class="md" id="summary"></div></div>` : ""}
        ${d.segments.length ? `<div class="card">
          <strong>Ask this meeting</strong>
          <div class="row" style="margin-top:8px"><input id="question" class="text" placeholder="e.g. What did we decide about the budget?"><button id="askBtn">Ask</button></div>
          <div class="answer md" id="answer"></div></div>` : ""}
        <div class="card muted">Files: ${esc(d.folder)}
          <div style="margin-top:8px">${m.status !== "recording" && m.status !== "scheduled" ? `<button id="reprocess">Re-transcribe</button> <button id="zoom">Check Zoom transcript</button>` : ""}</div></div>
      </div>
      <div class="card transcript">
        <div class="row"><strong>Transcript</strong><span class="muted">${esc(m.transcript_source || "")}${d.segments.some((s) => s.mentions_me) ? " · highlighted = mentions you" : ""}</span></div>
        ${d.segments.map((s) => `<div class="seg ${s.mentions_me ? "me-mention" : ""}" data-start="${s.start_s}"><span class="ts" data-ts="${fmtTs(s.start_s)}">${fmtTs(s.start_s)}</span><span class="spk">${esc(s.speaker)}:</span>${esc(s.text)}</div>`).join("") || `<div class="muted">No transcript yet.</div>`}
      </div>
    </div>`;

  const showSummary = (src) => {
    $("#summary").innerHTML = md(d.summaries[src].markdown, names);
    view.querySelectorAll(".tabs button").forEach((b) => b.classList.toggle("active", b.dataset.src === src));
  };
  if (sources.length) {
    showSummary(preferred);
    view.querySelectorAll(".tabs button").forEach((b) => (b.onclick = () => showSummary(b.dataset.src)));
  }

  const act = (id, path, body) => { const b = $(id); if (b) b.onclick = () => api(`/api/meetings/${encodeURIComponent(mid)}/${path}`, { method: "POST", body }).then(() => meeting(mid)).catch(alertErr); };
  act("#start", "start", { join: false }); act("#startJoin", "start", { join: true });
  act("#stop", "stop"); act("#reprocess", "reprocess"); act("#zoom", "zoom");

  const note = $("#note");
  note.onkeydown = async (e) => {
    if (e.key === "Enter" && (e.metaKey || e.ctrlKey) && note.value.trim()) {
      await api(`/api/meetings/${encodeURIComponent(mid)}/notes`, { method: "POST", body: { text: note.value } }).catch(alertErr);
      sessionStorage.removeItem("draft:" + mid);
      meeting(mid).then(() => $("#note").focus());
    }
  };
  note.value = sessionStorage.getItem("draft:" + mid) || "";
  note.oninput = () => sessionStorage.setItem("draft:" + mid, note.value);
  // Keep the notes box at whatever height the user dragged it to, across re-renders.
  const savedH = localStorage.getItem("noteHeight");
  if (savedH) note.style.height = savedH;
  new ResizeObserver(() => { if (note.offsetHeight) localStorage.setItem("noteHeight", note.offsetHeight + "px"); }).observe(note);

  const askBtn = $("#askBtn");
  if (askBtn) askBtn.onclick = async () => {
    askBtn.disabled = true; $("#answer").textContent = "Thinking…";
    try { $("#answer").innerHTML = md((await api(`/api/meetings/${encodeURIComponent(mid)}/ask`, { method: "POST", body: { question: $("#question").value } })).answer, names); }
    catch (e) { $("#answer").textContent = e.message; }
    askBtn.disabled = false;
  };

  if (d.recording) {
    const clock = $("#clock");
    // The server's speech meter is the source of truth: re-sync the silence clock every 5 s
    // without re-rendering, so it stays right while the page itself isn't refreshing (e.g. while typing notes).
    let silentAt = Date.now() / 1000 - (d.recorder.silent_s || 0);
    let syncing = false;
    const tick = setInterval(async () => {
      if (!document.body.contains(clock)) return clearInterval(tick);
      clock.textContent = "● " + fmtTs(Date.now() / 1000 - m.rec_started_at);
      if (!syncing && Math.floor(Date.now() / 1000) % 5 === 0) {
        syncing = true;
        try {
          const r = (await api("/api/state")).recorder;
          if (r.meeting_id === mid) silentAt = Date.now() / 1000 - (r.silent_s || 0);
          else { clearInterval(tick); return meeting(mid); }  // stopped or switched: show the new state
        } catch (e) { /* keep the last known value */ }
        syncing = false;
      }
      const silent = Date.now() / 1000 - silentAt;
      $("#silence").textContent = silent >= 60 ? `no speech for ${Math.floor(silent / 60)} min` : "";
    }, 1000);
  }
  // Keep refreshing while processing, unless the user is typing.
  if (m.status === "processing") timer = setTimeout(() => { if (document.activeElement?.tagName !== "TEXTAREA" && document.activeElement?.tagName !== "INPUT") meeting(mid); else timer = setTimeout(() => meeting(mid), 5000); }, 5000);
}

// Click any timestamp to jump to that point in the transcript.
view.addEventListener("click", (e) => {
  const t = e.target.closest(".ts");
  if (!t) return;
  const sec = tsToSec(t.dataset.ts);
  const segs = [...view.querySelectorAll(".seg")];
  const target = segs.reduce((best, s) => (Math.abs(+s.dataset.start - sec) < Math.abs(+best?.dataset.start - sec) || !best ? s : best), null);
  if (target) { target.scrollIntoView({ block: "center", behavior: "smooth" }); target.classList.add("flash"); setTimeout(() => target.classList.remove("flash"), 1500); }
});

// ---------------------------------------------------------------- search
async function search(q) {
  const rows = await api(`/api/search?q=${encodeURIComponent(q)}`);
  view.innerHTML = `<h2>Results for “${esc(q)}”</h2>` + (rows.map((r) => `
    <a href="#/m/${esc(r.meeting_id)}" style="color:inherit;text-decoration:none"><div class="card">
      <div class="row"><strong>${esc(r.title)}</strong><span class="muted">${esc(fmtDate(r.rec_started_at || r.start_ts))} · ${esc(r.kind)}${r.ref && r.kind !== "summary" ? " @ " + fmtTs(+r.ref) : ""}</span></div>
      <div>${r.speaker ? `<strong>${esc(r.speaker)}:</strong> ` : ""}${esc(r.snippet).replace(/\[(.+?)\]/g, "<mark>$1</mark>")}</div>
    </div></a>`).join("") || `<div class="muted">No matches.</div>`);
}

$("#searchForm").onsubmit = (e) => { e.preventDefault(); const q = $("#q").value.trim(); if (q) location.hash = `#/search/${encodeURIComponent(q)}`; };

function route() {
  clearTimeout(timer);
  const h = location.hash;
  let m;
  if ((m = h.match(/^#\/m\/(.+)$/))) meeting(decodeURIComponent(m[1])).catch((e) => (view.textContent = e.message));
  else if ((m = h.match(/^#\/search\/(.+)$/))) search(decodeURIComponent(m[1])).catch((e) => (view.textContent = e.message));
  else home().catch((e) => (view.textContent = e.message));
}
window.addEventListener("hashchange", route);
route();
