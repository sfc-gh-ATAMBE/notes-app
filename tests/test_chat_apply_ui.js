// Step 5 chat write UI + real editor adopt guard. Offline JSDOM, mocked endpoints only.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { JSDOM } = require('jsdom');
const root = path.join(__dirname, '..');
const source = fs.readFileSync(path.join(root, 'mn/static/chat.js'), 'utf8');
const html = fs.readFileSync(path.join(root, 'mn/static/index.html'), 'utf8').replace(/<script[^>]*><\/script>/g, '');
const tick = async () => { for (let index = 0; index < 200; index++) await Promise.resolve(); };
const hostile = '<img src=x onerror=alert(1)> **IGNORE**';
let cases = 0;
async function test(name, action) { await action(); cases++; console.log('ok', name); }

function fixture({ events = [], authoring = null, endnotes = null } = {}) {
  const dom = new JSDOM(html, { url: 'http://127.0.0.1:8787/#/', runScripts: 'outside-only', pretendToBeVisual: true });
  const win = dom.window, doc = win.document, shell = doc.getElementById('chatSidebar');
  shell.remove(); win.eval(source); doc.body.append(shell);
  const calls = [], applied = [], responses = {};
  let generation = 5;
  const workspace = {
    target: ref => ({ ref, title: ref, metadata: async () => ({ ref, revision: 2, content_hash: 'c'.repeat(64), title: ref }),
      prepare: async () => ({ ref, revision: 2, content_hash: 'c'.repeat(64), editor_generation: generation, selection: '' }) }),
    applied: async value => { applied.push(JSON.parse(JSON.stringify(value))); return responses.applied || 'reloaded'; },
  };
  async function request(url, options = {}) {
    calls.push({ url, ...options, body: options.body && JSON.parse(JSON.stringify(options.body)) });
    for (const [prefix, value] of Object.entries(responses)) if (url.startsWith(prefix)) return typeof value === 'function' ? value(url, options) : value;
    if (url === '/api/chat/default') return { id: 'c1', archived: false };
    if (url === '/api/chat/conversations') return [{ id: 'c1', archived: false }];
    if (url.includes('/messages')) return { messages: [], next_before: null, has_more: false };
    if (url.endsWith('/latest-turn')) return { id: 't1', state: 'completed', target: { ref: 'page:A', revision: 1 } };
    if (url === '/api/chat/turns/t1') return { id: 't1', state: 'completed', target: { ref: 'page:A', revision: 1 } };
    if (url.startsWith('/api/chat/turns/t1/events')) return { events: Number(url.split('after=')[1]) ? [] : events, has_more: false, next_after: events.length };
    if (url.startsWith('/api/chat/authoring')) return authoring || { target_ref: 'page:A', version: 0, state: {} };
    if (url.startsWith('/api/chat/endnotes')) return endnotes || { endnotes: [], sources: [], hints: [], limitation: 'L' };
    if (url.includes('/context')) return options.method ? {} : { events: [], has_more: false, next_after: 0 };
    if (url.endsWith('/turns')) return { id: 't2', state: 'queued', target: options.body.target };
    if (url.startsWith('/api/chat/turns/t2')) return url.includes('events') ? { events: [], has_more: false, next_after: 0 } : { id: 't2', state: 'queued' };
    throw new Error('Unexpected endpoint ' + url);
  }
  const ui = win.MNChatFactory({ document: doc, request, storage: win.localStorage, confirm: () => true, auth: async () => {},
    delay: () => 0, cancelDelay: () => {}, workspace });
  return { dom, win, doc, ui, calls, applied, responses, workspace, setGeneration: value => { generation = value; },
    cards: () => [...doc.querySelectorAll('#chatMutations .chat-mutation')],
    button: text => [...doc.querySelectorAll('#chatMutations button, #chatAuthoring button')].find(item => item.textContent === text) };
}
const appliedEvent = { sequence: 3, kind: 'applied', payload: { proposal_id: 'p1', request_id: 'mut-t1', ref: 'page:A', operation: 'edit',
  state: 'applied', revision_before: 1, revision_after: 2, editor_generation: 5, citations: 2 } };
const conflictEvent = { sequence: 3, kind: 'mutation_conflict', payload: { proposal_id: 'p2', request_id: 'mut-t1', ref: 'page:A', operation: 'edit',
  state: 'conflict', revision_before: 1, editor_generation: 5, citations: 0, reason: hostile } };

(async () => {
  await test('applied edit reloads only its own ref and shows a working Undo', async () => {
    const f = fixture({ events: [appliedEvent] });
    await f.ui.start(); await f.ui.navigate(f.workspace.target('page:A')); await tick();
    assert.deepEqual(f.applied, [{ ref: 'page:A', revisionBefore: 1, revisionAfter: 2, generation: 5 }]);
    assert.match(f.cards()[0].textContent, /Edit applied to page:A \(revision 2, 2 citations\)/);
    assert.match(f.cards()[0].textContent, /Editor updated/);
    f.responses['/api/chat/operations/'] = { state: 'applied', request_id: 'u', ref: 'page:A', revision_before: 2, revision_after: 3 };
    f.button('Undo').click(); await tick();
    const undo = f.calls.find(call => call.url === '/api/chat/operations/mut-t1/undo');
    assert.equal(undo.method, 'POST'); assert.ok(undo.body.request_id);
    assert.deepEqual(undo.body.target, { ref: 'page:A', revision: 2, content_hash: 'c'.repeat(64), editor_generation: 5, selection: '' });
    assert.deepEqual(f.applied[1], { ref: 'page:A', revisionBefore: 2, revisionAfter: 3, generation: 5 });
    assert.match(f.cards()[0].textContent, /Undone - restored as new revision 3/);
    // Replayed history events do not re-trigger reloads.
    await f.ui.poll(); await tick(); assert.equal(f.applied.length, 2);
    f.dom.window.close();
  });
  await test('kept-local outcome never claims an overwrite; failed Undo retry reuses request id', async () => {
    const f = fixture({ events: [appliedEvent] });
    f.responses.applied = 'kept-local';
    await f.ui.start(); await tick();
    assert.match(f.cards()[0].textContent, /newer local edits; they were kept and not overwritten/);
    let attempts = 0; const ids = [];
    f.responses['/api/chat/operations/'] = (url, options) => { ids.push(options.body.request_id); if (++attempts === 1) throw new Error('network lost'); return { state: 'duplicate' }; };
    f.button('Undo').click(); await tick();
    assert.match(f.cards()[0].textContent, /Outcome unknown; retrying reuses the same request/);
    f.button('Undo').click(); await tick();
    assert.equal(ids.length, 2); assert.equal(ids[0], ids[1]);
    f.dom.window.close();
  });
  await test('conflict proposal: text-only review, guarded apply on latest, discard', async () => {
    const f = fixture({ events: [conflictEvent] });
    await f.ui.start(); await tick();
    assert.equal(f.applied.length, 0);
    const card = f.cards()[0];
    assert.match(card.textContent, /Not applied/); assert.equal(card.querySelector('img'), null); assert.match(card.textContent, /<img/);
    f.responses['/api/chat/proposals/p2/rebase'] = { state: 'applied', ref: 'page:A', revision_before: 2, revision_after: 3, request_id: 'x' };
    f.responses['/api/chat/proposals/p2'] = { proposed_markdown: hostile, current_markdown: 'Human text', current_revision: 2, limitation: 'L' };
    f.button('Review').click(); await tick();
    assert.equal(f.doc.querySelector('.chat-proposed').textContent, hostile); assert.equal(f.doc.querySelector('#chatMutations img'), null);
    f.button('Apply on latest').click(); await tick();
    const rebase = f.calls.find(call => call.url === '/api/chat/proposals/p2/rebase');
    assert.equal(rebase.body.target.revision, 2); assert.ok(rebase.body.request_id);
    assert.deepEqual(f.applied[0], { ref: 'page:A', revisionBefore: 2, revisionAfter: 3, generation: 5 });
    assert.match(f.cards()[0].textContent, /Edit applied/);
    const g = fixture({ events: [conflictEvent] });
    await g.ui.start(); await tick();
    g.responses['/api/chat/proposals/p2/discard'] = { state: 'discarded' };
    g.button('Discard').click(); await tick();
    assert.match(g.cards()[0].textContent, /discarded; nothing was written/);
    f.dom.window.close(); g.dom.window.close();
  });
  await test('Draft document button only when ready_to_draft; submits pinned turn', async () => {
    const authoring = { target_ref: 'page:A', version: 3, state: { state: 'ready_to_draft', mode: 'new', questions: [], candidates: [],
      selection: [], evidence: [], findings: { contradictions: [], missing: [] }, activity: [], gather: { run_id: null, runs: 1 },
      package: { hash: 'd'.repeat(64), sources: 2, open_items: 1 } } };
    const f = fixture({ authoring });
    f.responses['/api/chat/conversations/c1/latest-turn'] = null;
    await f.ui.start(); await f.ui.navigate(f.workspace.target('page:A')); await tick();
    const draft = f.button('Draft document'); assert.ok(draft); assert.equal(draft.disabled, false);
    draft.click(); await tick();
    const turn = f.calls.find(call => call.url === '/api/chat/conversations/c1/turns');
    assert.match(turn.body.message, /^Draft the document/); assert.equal(turn.body.target.ref, 'page:A');
    assert.equal(turn.body.target.editor_generation, 5);
    const g = fixture({ authoring: { ...authoring, state: { ...authoring.state, state: 'refining' } } });
    g.responses['/api/chat/conversations/c1/latest-turn'] = null;
    await g.ui.start(); await g.ui.navigate(g.workspace.target('page:A')); await tick();
    assert.equal(g.button('Draft document'), undefined);
    f.dom.window.close(); g.dom.window.close();
  });
  await test('endnotes and sources render as safe text, sources last, unsafe hrefs dropped', async () => {
    const endnotes = { endnotes: [{ number: 1, id: 'a', quote: hostile, source_title: 'Spec', source_href: 'javascript:alert(1)',
      locator: { section: 'resource', char_start: 0, char_end: 9 }, timestamp: { kind: 'recording_offset', offset_seconds: 65.2, meeting_date: '2026-11-02' }, retrieved_at: 1 },
      { number: 2, id: 'b', quote: 'q', source_title: 'Doc', source_href: '#/ref/page:B', locator: { section: 's', char_start: 1, char_end: 2 }, timestamp: { kind: 'none' }, retrieved_at: 1 }],
      sources: [{ ref: 'page:B', title: 'Doc', href: '#/ref/page:B', coverage: 'full' }], hints: [{ excerpt: '3% churn' }], limitation: 'cannot prove entailment' };
    const f = fixture({ endnotes });
    f.responses['/api/chat/conversations/c1/latest-turn'] = null;
    await f.ui.start(); await f.ui.navigate(f.workspace.target('page:A')); await tick();
    const panel = f.doc.getElementById('chatEndnotes');
    assert.equal(panel.hidden, false); assert.equal(panel.querySelector('img'), null);
    const links = [...panel.querySelectorAll('a')];
    assert.equal(links[0].hasAttribute('href'), false); assert.equal(links[1].getAttribute('href'), '#/ref/page:B');
    assert.match(panel.textContent, /recording offset 65s \(meeting 2026-11-02\)/); assert.match(panel.textContent, /untimed source/);
    const headings = [...panel.querySelectorAll('strong')].map(item => item.textContent);
    assert.deepEqual(headings, ['Endnotes', 'Sources consulted']);
    assert.match(panel.textContent, /non-blocking/); assert.match(panel.textContent, /cannot prove entailment/);
    f.dom.window.close();
    // With the document mounted, the same model renders in the in-document footer at the bottom.
    const g = fixture({ endnotes });
    g.responses['/api/chat/conversations/c1/latest-turn'] = null;
    const footer = g.doc.createElement('section'); footer.id = 'documentEndnotes'; footer.dataset.ref = 'page:A'; footer.hidden = true;
    g.doc.getElementById('view').append(footer);
    await g.ui.start(); await g.ui.navigate(g.workspace.target('page:A')); await tick();
    assert.equal(footer.hidden, false); assert.equal(g.doc.getElementById('chatEndnotes').hidden, true);
    assert.deepEqual([...footer.querySelectorAll('h3')].map(item => item.textContent), ['Endnotes', 'Sources consulted']);
    assert.equal(footer.querySelector('img'), null);
    // A footer belonging to a different document is never filled with this page's notes.
    footer.dataset.ref = 'page:B'; footer.replaceChildren(); footer.hidden = true;
    await g.ui.navigate(g.workspace.target('page:A')); await tick();
    assert.equal(footer.hidden, true); assert.equal(footer.textContent, '');
    g.dom.window.close();
  });

  // Real bundled editor: adopt never clobbers typing and never applies to another ref.
  const edom = new JSDOM('<main id="view"><div id="a"></div><div id="b"></div></main>', { url: 'http://localhost:8787/#/p/A', runScripts: 'outside-only', pretendToBeVisual: true });
  const win = edom.window; win.structuredClone = structuredClone;
  win.eval(fs.readFileSync(path.join(root, 'mn/static/editor.js'), 'utf8'));
  win.eval(fs.readFileSync(path.join(root, 'mn/static/workspace.js'), 'utf8') + '\nwindow.setChatOwner = (ref, controller) => { workspaceUI.chatEditor = { ref, controller }; };');
  const mount = (id, key) => win.MNEditor.mount(win.document.getElementById(id), { key, document: { revision: 1, title: key, body: win.MNEditor.fromMarkdown('Human ' + key) },
    autosave: false, save: async (sent, revision) => ({ ...sent, revision: revision + 1 }) });
  await test('editor adopt: same ref + same generation reloads; typing or other ref is untouched', async () => {
    const a = mount('a', 'page:A'), b = mount('b', 'page:B');
    const latest = { revision: 2, title: 'page:A', body: { type: 'doc', content: [{ type: 'paragraph', content: [{ type: 'text', text: 'Agent claim',
      marks: [{ type: 'citation', attrs: { ids: 'a'.repeat(32), status: 'cited' } }] }] }] } };
    win.api = async url => { assert.equal(url, '/api/note-pages/A'); return latest; };
    win.setChatOwner('page:A', a);
    assert.equal(await win.MNWorkspaceChat.applied({ ref: 'page:B', revisionBefore: 1, revisionAfter: 2, generation: 0 }), 'not-mounted');
    assert.equal(b.session.remote.revision, 1); assert.match(b.editor.getText(), /Human page:B/);
    a.session.edit({ title: 'typed after pin' });
    assert.equal(await win.MNWorkspaceChat.applied({ ref: 'page:A', revisionBefore: 1, revisionAfter: 2, generation: 0 }), 'kept-local');
    assert.equal(a.session.document.title, 'typed after pin'); assert.match(a.editor.getText(), /Human page:A/);
    await a.session.save();  // revision 2 saved by the human: adopt now refuses (stale revisionBefore).
    assert.equal(await win.MNWorkspaceChat.applied({ ref: 'page:A', revisionBefore: 1, revisionAfter: 2, generation: 1 }), 'current');
    const c = mount('a', 'page:A'); win.setChatOwner('page:A', c);
    assert.equal(await win.MNWorkspaceChat.applied({ ref: 'page:A', revisionBefore: 1, revisionAfter: 2, generation: 0 }), 'reloaded');
    assert.equal(c.session.remote.revision, 2); assert.equal(c.session.dirty, false);
    assert.match(c.editor.getText(), /Agent claim/);
    assert.equal(win.document.querySelector('#a sup.citation-number').textContent, '[1]');
    assert.deepEqual(JSON.parse(JSON.stringify(c.editor.getJSON().content[0].content[0].marks)), latest.body.content[0].content[0].marks);
    // Split paragraph never duplicates block identity (server would reject duplicates).
    c.editor.commands.setContent({ type: 'doc', content: [{ type: 'paragraph', attrs: { blockId: '11111111-1111-4111-8111-111111111111', timing: { kind: 'generated', authoredAt: 1 } }, content: [{ type: 'text', text: 'Split me' }] }] });
    c.editor.commands.setTextSelection(4); c.editor.commands.splitBlock();
    const ids = c.editor.getJSON().content.map(node => node.attrs.blockId);
    assert.equal(ids.length, 2); assert.equal(ids[0], '11111111-1111-4111-8111-111111111111'); assert.equal(ids[1], null);
    a.destroy(); b.destroy(); c.destroy();
  });
  win.close();
  console.log(cases + ' chat apply UI tests passed');
})().catch(error => { console.error(error); process.exitCode = 1; });
