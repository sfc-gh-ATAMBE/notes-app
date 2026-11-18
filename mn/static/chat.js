/* Persistent shell. Saved targets and server-owned turns are separate identities. */
(function (root) {
  'use strict';
  function createChat({ document: doc, request, storage, confirm: approve, auth, delay = root.setTimeout.bind(root), cancelDelay = root.clearTimeout.bind(root), workspace = null }) {
    const shell = doc.getElementById('chatSidebar');
    if (!shell) return null;
    const find = id => doc.getElementById(id);
    const state = { conversation: null, epoch: 0, navigation: 0, target: null, ready: false,
      busy: false, routing: false, turn: null, messages: new Map(), before: null, hasMore: false,
      eventAfter: 0, pollSequence: 0, timer: null, pending: null, archived: false, contextQueue: Promise.resolve() };
    const composer = find('chatComposer'), history = find('chatHistory'), status = find('chatStatus');
    const active = new Set(['queued', 'running', 'session_required', 'awaiting_user', 'awaiting_approval']);
    const key = suffix => 'mn-chat:' + state.conversation + ':' + suffix;
    function stored(suffix, value) {
      try { if (value === undefined) return storage.getItem(key(suffix)); storage.setItem(key(suffix), value); }
      catch { status.textContent = 'Local draft storage unavailable. Keep this window open.'; }
    }
    function node(tag, text, className) {
      const value = doc.createElement(tag); if (text != null) value.textContent = text;
      if (className) value.className = className; return value;
    }
    function targetLink(target, label) {
      const link = node('a', label || target.ref);
      // Only local typed identities are linkable; model prose is always plain text.
      if (/^(page|meeting|document|transcript|summary):[A-Za-z0-9_:-]+$/.test(target.ref)) link.setAttribute('href', '#/ref/' + target.ref);
      return link;
    }
    function controls() {
      const blocked = state.busy || state.archived || !state.ready || !state.conversation || !!state.pending
        || (state.turn && active.has(state.turn.state) && state.turn.state !== 'awaiting_user');
      find('chatSend').disabled = !!blocked;
      find('chatCancel').hidden = !state.turn || !active.has(state.turn.state) || state.archived;
      find('chatCancel').disabled = state.busy;
      find('chatRetrySession').hidden = state.turn?.state !== 'session_required' || state.archived;
      find('chatSignin').hidden = find('chatRetrySession').hidden;
      find('chatRetrySession').disabled = state.busy;
      find('chatSignin').disabled = state.busy;
      find('chatRetryRequest').hidden = !state.pending || state.archived;
      find('chatNew').disabled = state.busy || !!state.pending || !!(state.turn && active.has(state.turn.state));
      find('chatOlder').hidden = !state.hasMore;
      composer.disabled = state.archived;
    }
    function renderMessages(older = false) {
      const top = history.scrollTop, height = history.scrollHeight;
      const stick = height - top - history.clientHeight < 48;
      const fragment = doc.createDocumentFragment();
      for (const message of [...state.messages.values()].sort((a, b) => a.sequence - b.sequence)) {
        const group = node('article', null, 'chat-message');
        group.dataset.sequence = message.sequence;
        group.append(node('strong', message.role === 'user' ? 'You' : 'Assistant'));
        if (message.target) group.append(targetLink(message.target, message.target.ref + ' / revision ' + (message.target.revision ?? 'saved hash')));
        group.append(node('p', message.text, 'chat-text')); fragment.append(group);
      }
      const live = liveBubble(); if (live) fragment.append(live);
      history.replaceChildren(fragment);
      if (older) history.scrollTop = top + history.scrollHeight - height;
      else history.scrollTop = stick ? history.scrollHeight : top;
    }
    async function loadMessages(older = false) {
      const epoch = state.epoch, conversation = state.conversation, before = state.before;
      const result = await request('/api/chat/conversations/' + conversation + '/messages' + (older && before != null ? '?before=' + before : ''));
      if (epoch !== state.epoch) return;
      for (const message of result.messages) state.messages.set(message.sequence, message);
      if (older || state.before == null) { state.before = result.next_before; state.hasMore = result.has_more; }
      renderMessages(older); controls();
    }
    // Inline assistant placeholder while a turn runs (like Claude/CoCo): phase + elapsed time,
    // and an inline error bubble if the turn ends without a reply.
    function livePhase(turn) {
      if (turn.state === 'queued') return 'Waiting for the model';
      const last = state.lastEvent;
      if (last === 'source_read') return 'Reading sources';
      if (last === 'draft_section') return 'Drafting';
      if (last === 'context_limited') return 'Thinking (context trimmed)';
      return 'Thinking';
    }
    function liveBubble() {
      const turn = state.turn;
      if (!turn) return null;
      const answered = [...state.messages.values()].some(message => message.role === 'assistant' && message.turn_id === turn.id);
      if (['queued', 'running'].includes(turn.state)) {
        state.liveSince ??= Date.now();
        const group = node('article', null, 'chat-message chat-live');
        const seconds = Math.floor((Date.now() - state.liveSince) / 1000);
        const line = node('p', null, 'chat-text chat-thinking');
        line.append(node('span', null, 'chat-dots'), node('span', livePhase(turn) + '… ' + seconds + 's'));
        group.append(node('strong', 'Assistant'), line); return group;
      }
      state.liveSince = null;
      if (['failed', 'interrupted', 'session_required'].includes(turn.state) && !answered) {
        const group = node('article', null, 'chat-message chat-failed');
        group.append(node('strong', 'Assistant'), node('p', (turn.state === 'session_required' ? 'Sign in to Snowflake, then Retry.' : 'No reply: ') + (turn.error || turn.state), 'chat-text chat-warning'));
        return group;
      }
      return null;
    }
    function turnStatus() {
      const turn = state.turn;
      const words = { queued: 'Waiting…', running: 'Thinking…', completed: '', failed: 'Failed', cancelled: 'Cancelled', waiting_signin: 'Waiting for Snowflake sign-in' };
      // Mention the pinned target only when it is not the page currently open.
      const elsewhere = turn?.target && turn.target.ref !== state.target?.ref ? ' (target ' + turn.target.ref + ')' : '';
      status.textContent = turn ? (words[turn.state] ?? turn.state.replaceAll('_', ' ')) + elsewhere + (turn.error ? ': ' + turn.error : '')
        : state.target ? 'Questions never edit; ask explicitly for a change and it applies with Undo.' : 'Ask about your workstreams, meetings and TODOs.';
      controls();
    }
    async function poll() {
      cancelDelay(state.timer);
      const epoch = state.epoch, turnId = state.turn?.id, sequence = ++state.pollSequence;
      if (!turnId) return;
      try {
        const turn = await request('/api/chat/turns/' + turnId);
        if (epoch !== state.epoch || state.turn?.id !== turnId || sequence !== state.pollSequence) return;
        state.turn = turn;
        let more;
        do {
          const result = await request('/api/chat/turns/' + turnId + '/events?after=' + state.eventAfter);
          if (epoch !== state.epoch || state.turn?.id !== turnId || sequence !== state.pollSequence) return;
          for (const event of result.events) {
            const item = node('li', event.kind.replaceAll('_', ' ') + (event.payload.disclosure ? ': ' + event.payload.disclosure : ''));
            find('chatProgress').append(item); state.lastEvent = event.kind;
            if (['applied', 'mutation_conflict', 'edit_refused'].includes(event.kind)) mutationEvent(event, turnId);
          }
          state.eventAfter = result.next_after; more = result.has_more;
        } while (more);
        turnStatus();
        await loadMessages();
      } catch (error) { if (epoch === state.epoch && sequence === state.pollSequence) status.textContent = 'Chat status unavailable; reconnecting. ' + error.message; }
      if (epoch === state.epoch && sequence === state.pollSequence && state.turn?.id === turnId && ['queued', 'running'].includes(state.turn.state)) state.timer = delay(poll, 1000);
      else renderMessages();
    }
    async function navigate(target) {
      const navigation = ++state.navigation;
      state.target = target; state.ready = !target; state.routing = false;
      find('chatContext').textContent = target ? target.title || target.ref : 'Home — no page open';
      find('chatComposer').placeholder = target ? 'Ask about this page…' : 'Ask about your work…';
      controls();
      try {
        const metadata = target ? await target.metadata() : null;
        if (navigation !== state.navigation) return;
        state.ready = true;
        find('chatContext').replaceChildren(metadata ? targetLink(metadata, (metadata.title || target.title || target.ref)) : node('span', 'Home — no page open'));
        if (metadata) find('chatContext').title = metadata.ref + '\nSaved hash: ' + metadata.content_hash;
        loadAuthoring(metadata?.ref).catch(error => { authoring.error = 'Authoring unavailable. ' + error.message; renderAuthoring(); });
        loadEndnotes(metadata?.ref).catch(() => {});
        const conversation = state.conversation, epoch = state.epoch;
        const saved = metadata ? { ref: metadata.ref, revision: metadata.revision, content_hash: metadata.content_hash, editor_generation: 0, selection: '' } : null;
        // Serial writes preserve route order. Submission always pins its own independent target.
        state.contextQueue = state.contextQueue.catch(() => {}).then(async () => {
          if (!conversation || epoch !== state.epoch || navigation !== state.navigation || state.archived) return;
          await request('/api/chat/conversations/' + conversation + '/context', { method: 'POST', body: { target: saved } });
          if (epoch === state.epoch) {
            const item = node('li', 'Page changed: ' + (saved?.ref || 'no active page'));
            find('chatNavigation').append(item);
          }
        });
        await state.contextQueue;
      } catch (error) {
        if (navigation === state.navigation) { state.ready = false; status.textContent = 'Saved context unavailable. ' + error.message; }
      }
      controls();
    }
    // Step 3 authoring panel. Server state is authoritative; source/model text is DOM text only.
    const panel = (() => {
      let value = find('chatAuthoring');
      if (!value) { value = node('section', null, 'chat-authoring'); value.id = 'chatAuthoring'; value.setAttribute('aria-label', 'Document authoring'); history.before(value); }
      value.hidden = true; return value;
    })();
    const authoring = { ref: null, value: null, sequence: 0, busy: false, error: '' };
    function safeHref(value) {
      if (typeof value !== 'string') return null;
      if (/^#\/(?:p|m|w|ref|tasks)(?:\/[A-Za-z0-9_:.-]{1,300})?(?:\?history=[0-9]{1,10})?$/.test(value)) return value;
      try { const url = new URL(value); return url.protocol === 'https:' && !url.username && !url.password && url.hostname ? url.href : null; } catch { return null; }
    }
    function button(label, action, disabled = false) {
      const value = node('button', label); value.type = 'button'; value.disabled = disabled || authoring.busy;
      value.onclick = () => authoringAct(action); return value;
    }
    async function loadAuthoring(ref) {
      const sequence = ++authoring.sequence; authoring.error = '';
      authoring.ref = typeof ref === 'string' && /^page:[A-Za-z0-9_-]+$/.test(ref) ? ref : null;
      authoring.value = null; renderAuthoring();
      if (!authoring.ref) return;
      const value = await request('/api/chat/authoring?ref=' + encodeURIComponent(authoring.ref));
      if (sequence === authoring.sequence) { authoring.value = value; renderAuthoring(); }
    }
    async function authoringAct(action) {
      if (authoring.busy) return;
      const ref = authoring.ref, sequence = authoring.sequence;
      authoring.busy = true; authoring.error = ''; renderAuthoring();
      try {
        const value = await action();
        // Late responses for a page the user navigated away from are dropped.
        if (value && sequence === authoring.sequence && ref === authoring.ref) authoring.value = value;
      } catch (error) { if (sequence === authoring.sequence) authoring.error = error.message; }
      finally { authoring.busy = false; renderAuthoring(); }
    }
    function post(path, body) {
      return request('/api/chat/authoring/' + path, { method: 'POST', body: { ref: authoring.ref, base_version: authoring.value.version, ...body } });
    }
    function listOf(items, className) { const list = node('ul', null, className); items.forEach(text => list.append(node('li', text))); return list; }
    function renderAuthoring() {
      panel.hidden = !authoring.ref;
      if (!authoring.ref) { panel.replaceChildren(); return; }
      const value = authoring.value, flow = value?.state || {}, phase = flow.state;
      const out = [node('strong', 'Authoring' + (phase ? ': ' + phase.replaceAll('_', ' ') : ''))];
      if (authoring.error) out.push(node('p', authoring.error, 'chat-warning'));
      if (flow.mode === 'existing_content') out.push(node('p', 'Page has content: relevant sources are read without per-read approval, bounded and read-only.', 'muted'));
      if (value && (!phase || phase === 'cancelled' || phase === 'ready_to_draft')) {
        out.push(button('Start authoring with message as goal', () => {
          const goal = composer.value.trim();
          if (!goal) throw new Error('Type the document goal in the message box first.');
          return request('/api/chat/authoring/start', { method: 'POST', body: { ref: authoring.ref, request_id: root.crypto.randomUUID(), goal } });
        }));
      }
      const open = (flow.questions || []).filter(question => question.status === 'open');
      if (open.length) {
        const list = node('ol', null, 'chat-questions'), inputs = new Map();
        for (const question of open) {
          const item = node('li'), label = node('label', question.text), input = node('textarea');
          input.rows = 2; input.maxLength = 2000; input.dataset.question = question.id; inputs.set(question.id, input);
          label.append(input); item.append(label); list.append(item);
        }
        out.push(list, button('Submit answers (blank = skip)', () => {
          const answers = {}, skip = [];
          for (const [id, input] of inputs) { if (input.value.trim()) answers[id] = input.value.trim(); else skip.push(id); }
          return post('answers', { answers, skip });
        }));
      }
      if (phase === 'scoping_questions') out.push(button('Propose sources now', () => post('propose', {})));
      if (flow.candidates?.length) {
        const selected = new Set(flow.selection), list = node('ul', null, 'chat-sources');
        for (const source of flow.candidates) {
          const item = node('li'), box = node('input'); box.type = 'checkbox'; box.checked = selected.has(source.ref);
          box.disabled = authoring.busy || !!flow.gather?.run_id || phase === 'ready_to_draft'; box.setAttribute('aria-label', 'Include ' + source.title);
          box.onchange = () => authoringAct(() => post('sources', box.checked ? { add: [source.ref] } : { remove: [source.ref] }));
          const link = node('a', source.title || source.ref), href = safeHref(source.navigation_url) || safeHref(source.href);
          if (href) { link.setAttribute('href', href); if (href.startsWith('https:')) { link.target = '_blank'; link.rel = 'noopener noreferrer'; } }
          item.append(box, link, node('span', ' ' + source.kind + ' / ' + source.provider + ' - ' + source.reason + ' (' + source.ref + ')', 'muted'));
          list.append(item);
        }
        out.push(node('p', flow.mode === 'new' && !flow.approval ? 'Proposed context (metadata only until approved):' : 'Context sources:'), list);
        if (['context_proposed', 'awaiting_approval', 'gathering', 'refining'].includes(phase)) {
          const input = node('input'); input.placeholder = 'Add source ref, e.g. page:...'; input.setAttribute('aria-label', 'Add source reference');
          out.push(input, button('Add source', () => post('sources', { add: [input.value.trim()] })));
        }
      }
      if (phase === 'awaiting_approval') {
        if (flow.scope_update_required) out.push(node('p', 'Sources changed after approval. Approve the updated scope before reading.', 'chat-warning'));
        out.push(button('Approve selected sources and read-only scope', () => post('approve', {
          request_id: root.crypto.randomUUID(), selection_fingerprint: value.fingerprints.selection, scope_fingerprint: value.fingerprints.scope
        }), !flow.selection?.length));
      }
      if (phase === 'gathering') out.push(button(flow.gather?.runs ? 'Resume gathering' : 'Gather sources', () => post('gather', {}), !!flow.gather?.run_id));
      if (flow.evidence?.length) {
        out.push(node('p', 'Coverage:'), listOf(flow.evidence.map(entry => entry.ref + ': ' + entry.coverage.replaceAll('_', ' ') + ' - ' + entry.sections.length + ' sections'
          + (entry.missing_access ? ' - missing access: ' + entry.missing_access : '') + (entry.note ? ' - ' + entry.note : '')), 'chat-coverage'));
      }
      if (flow.findings?.contradictions?.length) out.push(node('p', 'Contradictions:'), listOf(flow.findings.contradictions));
      if (flow.findings?.missing?.length) out.push(node('p', 'Missing evidence:'), listOf(flow.findings.missing));
      if (phase === 'refining') {
        out.push(button('Refine questions from evidence', () => post('refine', {})));
        out.push(button(open.length ? 'Ready to draft with open items marked' : 'Ready to draft', () => post('ready', { allow_open_items: true })));
      }
      if (phase === 'ready_to_draft' && flow.package) {
        out.push(node('p', 'Evidence package ' + flow.package.hash.slice(0, 12) + ' pinned: ' + flow.package.sources + ' sources, ' + flow.package.open_items + ' open items.'));
        const draft = node('button', 'Draft document'); draft.type = 'button';
        draft.disabled = authoring.busy || state.busy || !!state.pending || !state.ready || (state.turn && active.has(state.turn.state) && state.turn.state !== 'awaiting_user');
        draft.onclick = () => submit(false, 'Draft the document from the approved evidence package.');
        out.push(draft, node('p', 'The draft applies automatically to this unchanged page, with Undo. Every empirical claim is cited or labeled.', 'muted'));
      }
      if (flow.activity?.length) { const details = node('details'); details.append(node('summary', 'Retrieval activity'), listOf(flow.activity, 'chat-activity')); out.push(details); }
      if (phase && !['cancelled', 'ready_to_draft'].includes(phase)) out.push(button('Cancel authoring', () => post('cancel', {})));
      panel.replaceChildren(...out);
    }
    // Step 5 agent writes. Server receipts are authoritative; every write button
    // pins a fresh target and a stable request ID (retries never double-apply).
    const mutations = (() => {
      let value = find('chatMutations');
      if (!value) { value = node('section', null, 'chat-mutations'); value.id = 'chatMutations'; value.setAttribute('aria-label', 'Document edits'); value.setAttribute('aria-live', 'polite'); history.before(value); }
      return value;
    })();
    const cards = new Map(), adopted = new Set();
    const bridge = () => workspace || root.MNWorkspaceChat;
    const uuid = () => root.crypto.randomUUID();
    async function pinned(ref) {
      const target = state.target?.ref === ref ? state.target : bridge()?.target(ref, ref);
      if (!target) throw new Error('Open the page to apply changes to it.');
      return target.prepare();
    }
    async function reflect(card, ref, revisionBefore, generation, revisionAfter) {
      // Only the mounted editor for this exact ref may reload; page B is never touched.
      let outcome = 'not-mounted';
      try { outcome = await bridge()?.applied?.({ ref, revisionBefore, revisionAfter, generation }) || 'not-mounted'; }
      catch { outcome = 'unavailable'; }
      card.note = { reloaded: 'Editor updated to the new revision.', current: 'The editor already shows this revision or newer.',
        'kept-local': 'Your editor has newer local edits; they were kept and not overwritten. Saving will show a conflict to resolve.',
        'not-mounted': 'Open ' + ref + ' to see the new revision.', unavailable: 'Reload the page to see the new revision.' }[outcome];
      renderMutations(); if (state.target?.ref === ref) loadEndnotes(ref).catch(() => {});
    }
    function mutationEvent(event, turnId) {
      const payload = event.payload || {};
      const key = payload.proposal_id || turnId + ':' + event.sequence;
      if (cards.has(key) && cards.get(key).kind === event.kind) return;
      const card = { key, kind: event.kind, payload, busy: false, error: '', note: '', review: null, requests: {} };
      cards.set(key, card); renderMutations();
      if (event.kind === 'applied' && !adopted.has(key)) { adopted.add(key); reflect(card, payload.ref, payload.revision_before, payload.editor_generation, payload.revision_after); }
    }
    async function cardAct(card, name, action) {
      if (card.busy) return;
      card.busy = true; card.error = ''; renderMutations();
      try { card.requests[name] ||= uuid(); await action(card.requests[name]); delete card.requests[name]; }
      catch (error) { card.error = error.message + (error.status ? '' : ' Outcome unknown; retrying reuses the same request and cannot double-apply.'); if (error.status) delete card.requests[name]; }
      finally { card.busy = false; renderMutations(); }
    }
    function cardButton(card, label, name, action) {
      const value = node('button', label); value.type = 'button'; value.disabled = card.busy;
      value.onclick = () => cardAct(card, name, action); return value;
    }
    function undoButton(card, operation, ref) {
      return cardButton(card, 'Undo', 'undo', async request_id => {
        const target = await pinned(ref);
        const result = await request('/api/chat/operations/' + encodeURIComponent(operation) + '/undo', { method: 'POST', body: { request_id, target } });
        if (result.state === 'conflict') throw new Error('Undo refused: ' + result.reason);
        if (result.state === 'applied') {
          card.kind = 'undone'; card.payload = { ...card.payload, undo: result };
          await reflect(card, ref, result.revision_before, target.editor_generation, result.revision_after);
        } else card.note = 'Undo already recorded.';
      });
    }
    function renderMutations() {
      const out = [];
      for (const card of cards.values()) {
        const item = node('article', null, 'chat-mutation'), payload = card.payload;
        item.dataset.state = card.kind;
        if (card.kind === 'applied') {
          item.append(node('strong', (payload.operation === 'draft' ? 'Draft' : 'Edit') + ' applied'),
            node('span', ' to ' + payload.ref + ' (revision ' + payload.revision_after + ', ' + payload.citations + ' citations) '),
            undoButton(card, payload.request_id, payload.ref));
        } else if (card.kind === 'undone') {
          item.append(node('strong', 'Undone'), node('span', ' - restored as new revision ' + payload.undo.revision_after + ' '),
            undoButton(card, payload.undo.request_id, payload.ref));
        } else if (card.kind === 'mutation_conflict') {
          item.append(node('strong', 'Not applied'), node('p', (payload.reason || 'Target changed') + '. The proposal is retained; nothing you typed was overwritten.'));
          item.append(cardButton(card, 'Review', 'review', async () => {
            card.review = await request('/api/chat/proposals/' + encodeURIComponent(payload.proposal_id));
          }));
          item.append(cardButton(card, 'Apply on latest', 'rebase', async request_id => {
            const target = await pinned(payload.ref);
            const result = await request('/api/chat/proposals/' + encodeURIComponent(payload.proposal_id) + '/rebase', { method: 'POST', body: { request_id, target } });
            if (result.state === 'conflict') throw new Error('Still conflicting: ' + result.reason);
            if (result.state === 'applied') {
              card.kind = 'applied'; card.payload = { ...payload, ...result, operation: payload.operation, citations: payload.citations };
              await reflect(card, payload.ref, result.revision_before, target.editor_generation, result.revision_after);
            }
          }));
          item.append(cardButton(card, 'Discard', 'discard', async () => {
            await request('/api/chat/proposals/' + encodeURIComponent(payload.proposal_id) + '/discard', { method: 'POST' });
            card.kind = 'discarded';
          }));
          if (card.review) {
            const details = node('details'); details.open = true;
            details.append(node('summary', 'Proposed (left) vs current revision ' + card.review.current_revision),
              node('pre', card.review.proposed_markdown, 'chat-proposed'), node('pre', card.review.current_markdown, 'chat-current'),
              node('p', card.review.limitation, 'muted'));
            item.append(details);
          }
        } else if (card.kind === 'discarded') {
          item.append(node('span', 'Proposal discarded; nothing was written.'));
        } else {
          item.append(node('strong', 'Not applied'), node('span', ' ' + (payload.reason || 'Edit refused')));
        }
        if (card.note) item.append(node('p', card.note, 'muted'));
        if (card.error) item.append(node('p', card.error, 'chat-warning'));
        out.push(item);
      }
      mutations.replaceChildren(...out.slice(-6));
    }
    // Endnotes and Sources consulted for the active page (same model as export).
    const notesPanel = (() => {
      let value = find('chatEndnotes');
      if (!value) { value = node('details', null, 'chat-endnotes'); value.id = 'chatEndnotes'; history.before(value); }
      value.hidden = true; return value;
    })();
    let notesSequence = 0;
    async function loadEndnotes(ref) {
      const sequence = ++notesSequence;
      if (!/^(page|document):[A-Za-z0-9_-]+$/.test(ref || '')) { notesPanel.hidden = true; notesPanel.replaceChildren(); return; }
      let value;
      try { value = await request('/api/chat/endnotes?ref=' + encodeURIComponent(ref)); }
      catch { if (sequence === notesSequence) notesPanel.hidden = true; return; }
      if (sequence !== notesSequence || !value) return;
      // Prefer the in-document footer (below the editor) so endnotes and sources sit at the bottom of the document.
      const footer = doc.getElementById('documentEndnotes');
      const out = footer ? [] : [node('summary', 'Endnotes (' + value.endnotes.length + ') and sources (' + value.sources.length + ')')];
      const list = node('ol', null, 'chat-endnote-list');
      for (const note of value.endnotes) {
        const item = node('li'); item.value = note.number;
        if (note.unresolved) { item.append(node('span', 'Citation record unavailable for this document.')); list.append(item); continue; }
        const link = node('a', note.source_title); const href = safeHref(note.source_href); if (href) link.setAttribute('href', href);
        const stamp = note.timestamp.kind === 'recording_offset'
          ? 'recording offset ' + Math.floor(note.timestamp.offset_seconds) + 's (meeting ' + (note.timestamp.meeting_date || 'date unknown') + ')' : 'untimed source';
        item.append(node('q', note.quote), node('span', ' - '), link,
          node('span', ' - section ' + note.locator.section + ', characters ' + note.locator.char_start + '-' + note.locator.char_end + '; ' + stamp
            + '; retrieved ' + new Date(note.retrieved_at * 1000).toLocaleString(), 'muted'));
        list.append(item);
      }
      if (value.endnotes.length) out.push(node(footer ? 'h3' : 'strong', 'Endnotes'), list);
      if (value.hints.length) out.push(node('p', 'Possible uncited claims (non-blocking): ' + value.hints.map(hint => hint.excerpt).join(' | '), 'muted'));
      if (value.sources.length) {
        const sources = node('ul', null, 'chat-sources-consulted');
        for (const entry of value.sources) {
          const item = node('li'), link = node('a', entry.title || entry.ref), href = safeHref(entry.href); if (href) link.setAttribute('href', href);
          item.append(link, node('span', ' (' + entry.ref + ')' + (entry.coverage ? ' - ' + entry.coverage : ''), 'muted')); sources.append(item);
        }
        out.push(node(footer ? 'h3' : 'strong', 'Sources consulted'), sources);
      }
      out.push(node('p', value.limitation, 'muted'));
      const empty = !value.endnotes.length && !value.sources.length && !value.hints.length;
      if (footer && footer.dataset.ref === ref) {
        footer.replaceChildren(...(empty ? [] : out)); footer.hidden = empty;
        notesPanel.hidden = true; notesPanel.replaceChildren(); return;
      }
      notesPanel.replaceChildren(...out); notesPanel.hidden = empty;
    }
    function saveComposer() { if (state.conversation && !state.archived) stored('composer', composer.value); }
    async function submit(retry = false, override = null) {
      if (state.busy || state.archived) return;
      if (!retry && (find('chatSend').disabled || !(override || composer.value).trim())) return;
      state.busy = true; controls();
      const epoch = state.epoch, conversation = state.conversation, navigation = state.navigation;
      const text = override || composer.value;
      try {
        if (!retry) {
          const target = state.target ? await state.target.prepare() : null;
          if (epoch !== state.epoch || navigation !== state.navigation || !state.ready) throw new Error('Navigation changed. Review the active page and retry.');
          find('chatContext').title = target ? target.ref + '\nSaved hash: ' + target.content_hash + '\nEditor generation: ' + target.editor_generation : 'No active page';
          state.pending = { request_id: root.crypto.randomUUID(), message: text, target };
          stored('pending', JSON.stringify(state.pending));
        }
        if (!state.pending) return;
        const turn = await request('/api/chat/conversations/' + conversation + '/turns', { method: 'POST', body: state.pending });
        if (epoch !== state.epoch) return;
        const sent = state.pending.message;
        state.pending = null; stored('pending', '');
        if (composer.value === sent) { composer.value = ''; saveComposer(); }
        state.turn = turn; state.eventAfter = 0; state.lastEvent = null; state.liveSince = Date.now(); find('chatProgress').replaceChildren();
        turnStatus(); renderMessages(); await poll();
      } catch (error) {
        if (epoch === state.epoch) {
          // A rejected HTTP request is known not to have queued; a lost response is unknown.
          if (error.status) { state.pending = null; stored('pending', ''); }
          status.textContent = error.message + (state.pending ? ' Outcome unknown. Retry the same request explicitly; it will not duplicate a turn.' : ' Chat input retained.');
        }
      } finally { if (epoch === state.epoch) { state.busy = false; controls(); } }
    }
    async function loadNavigation(epoch, conversation) {
      let after = 0;
      // Navigation records are metadata, paged independently of model context.
      for (let page = 0; page < 10; page++) {
        const result = await request('/api/chat/conversations/' + conversation + '/context?after=' + after);
        if (epoch !== state.epoch) return;
        for (const event of result.events) find('chatNavigation').append(node('li', 'Page changed: ' + (event.target?.ref || 'no active page')));
        after = result.next_after;
        if (!result.has_more) return;
      }
      find('chatNavigation').append(node('li', 'Only the first 500 navigation markers are shown. Original messages retain their targets.'));
    }
    async function selectConversation(value) {
      saveComposer(); cancelDelay(state.timer);
      const epoch = ++state.epoch;
      state.conversation = value.id; state.archived = !!value.archived;
      state.messages.clear(); state.before = null; state.hasMore = false; state.turn = null; state.eventAfter = 0;
      find('chatProgress').replaceChildren(); find('chatNavigation').replaceChildren(); history.replaceChildren();
      composer.value = stored('composer') || '';
      try { state.pending = JSON.parse(stored('pending') || 'null'); } catch { state.pending = null; }
      controls();
      await loadMessages();
      await loadNavigation(epoch, value.id);
      const latest = await request('/api/chat/conversations/' + value.id + '/latest-turn');
      if (epoch !== state.epoch) return;
      state.turn = latest; turnStatus();
      if (state.pending) status.textContent = 'Previous send outcome unknown. Explicitly retry the same request to reconcile.';
      if (latest) await poll();
      if (!state.archived && state.target && !state.routing) await navigate(state.target);
    }
    async function listConversations(selected) {
      const values = await request('/api/chat/conversations');
      const select = find('chatConversations'); select.replaceChildren();
      for (const value of values) {
        const option = node('option', (value.archived ? 'Archived - ' : 'Current - ') + new Date(value.created_at * 1000).toLocaleString());
        option.value = value.id; option.selected = value.id === selected; select.append(option);
      }
      select.onchange = () => act(() => selectConversation(values.find(value => value.id === select.value)));
    }
    async function act(action) { try { await action(); } catch (error) { status.textContent = error.message; } finally { controls(); } }
    async function start() {
      await act(async () => {
        const value = await request('/api/chat/default');
        await listConversations(value.id); await selectConversation(value);
      });
    }
    let returnFocus = null;
    function open() {
      returnFocus = doc.activeElement;
      shell.hidden = false; doc.body.classList.add('chat-open'); find('chatToggle').setAttribute('aria-expanded', 'true');
      composer.focus();
    }
    function close() {
      shell.hidden = true; doc.body.classList.remove('chat-open'); find('chatToggle').setAttribute('aria-expanded', 'false');
      (returnFocus?.isConnected ? returnFocus : find('chatToggle')).focus();
    }
    find('chatToggle').onclick = () => shell.hidden ? open() : close();
    find('chatClose').onclick = close;
    shell.onkeydown = event => {
      if (event.key === 'Escape') { event.preventDefault(); close(); }
      if (event.key === 'Tab' && root.matchMedia?.('(max-width: 1000px)').matches) {
        const elements = [...shell.querySelectorAll('button,input,textarea,select,a[href]')].filter(element => !element.disabled && !element.hidden && !element.closest('[hidden]'));
        const first = elements[0], last = elements.at(-1);
        if (event.shiftKey && doc.activeElement === first) { event.preventDefault(); last?.focus(); }
        else if (!event.shiftKey && doc.activeElement === last) { event.preventDefault(); first?.focus(); }
      }
    };
    const resize = find('chatResize');
    function width(value) { const size = Math.max(300, Math.min(640, value)); doc.body.style.setProperty('--chat-width', size + 'px'); resize.setAttribute('aria-valuenow', size); }
    width(380);
    resize.onkeydown = event => { if (['ArrowLeft', 'ArrowRight'].includes(event.key)) { event.preventDefault(); width(Number(resize.getAttribute('aria-valuenow')) + (event.key === 'ArrowLeft' ? 20 : -20)); } };
    resize.onpointerdown = event => {
      resize.setPointerCapture?.(event.pointerId);
      resize.onpointermove = move => width(root.innerWidth - move.clientX);
      resize.onpointerup = () => { resize.onpointermove = null; };
      resize.onpointercancel = () => { resize.onpointermove = null; };
    };
    composer.oninput = saveComposer;
    find('chatForm').onsubmit = event => { event.preventDefault(); submit(); };
    // Enter sends; Shift+Enter inserts a newline (IME composition is left alone).
    composer.onkeydown = event => { if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) { event.preventDefault(); submit(); } };
    find('chatRetryRequest').onclick = () => submit(true);
    find('chatRefresh').onclick = () => act(async () => { if (!state.conversation) await start(); else { await loadMessages(); await poll(); if (state.target && !state.routing) await navigate(state.target); } });
    find('chatOlder').onclick = () => act(() => loadMessages(true));
    find('chatCancel').onclick = () => act(async () => {
      const epoch = state.epoch, id = state.turn.id;
      state.pollSequence++;
      const turn = await request('/api/chat/turns/' + id + '/cancel', { method: 'POST' });
      if (epoch !== state.epoch || state.turn?.id !== id) return;
      state.turn = turn; cancelDelay(state.timer); await poll();
    });
    find('chatSignin').onclick = () => act(async () => {
      if (doc.visibilityState !== 'visible') throw new Error('Sign-in requires a foreground window.');
      await auth(); status.textContent = 'Check sign-in status, then explicitly Retry this turn. Chat has not retried automatically.';
    });
    find('chatRetrySession').onclick = () => act(async () => {
      const epoch = state.epoch, id = state.turn.id;
      state.pollSequence++;
      const turn = await request('/api/chat/turns/' + id + '/retry-session', { method: 'POST' });
      if (epoch !== state.epoch || state.turn?.id !== id) return;
      state.turn = turn; await poll();
    });
    find('chatNew').onclick = () => act(async () => {
      if (find('chatNew').disabled || !approve('Archive this conversation and start a new one? History remains readable; nothing is deleted.')) return;
      state.busy = true; controls();
      try {
        const value = await request('/api/chat/conversations', { method: 'POST', body: { request_id: root.crypto.randomUUID(), confirmed: true } });
        await listConversations(value.id); await selectConversation(value);
      } finally { state.busy = false; }
    });
    doc.defaultView.addEventListener('mn:route-pending', () => { state.navigation++; state.routing = true; state.ready = false; controls(); });
    doc.defaultView.addEventListener('mn:route-success', event => { state.routing = false; navigate(event.detail.target); });
    return { start, navigate, open, close, submit, poll, loadMessages, selectConversation, state, loadAuthoring, authoring, cards, loadEndnotes };
  }
  root.MNChatFactory = createChat;
  if (root.document?.getElementById('chatSidebar')) {
    const transport = async (path, opts = {}) => {
      const controller = new root.AbortController(); const timeout = root.setTimeout(() => controller.abort(), 10000);
      try {
        const response = await root.fetch(path, { ...opts, headers: { 'Content-Type': 'application/json' }, signal: controller.signal,
          body: opts.body ? JSON.stringify(opts.body) : undefined });
        const value = await response.json();
        if (!response.ok) throw Object.assign(new Error(typeof value.detail === 'string' ? value.detail : 'Invalid chat request'), { status: response.status });
        return value;
      } finally { root.clearTimeout(timeout); }
    };
    root.MNChat = createChat({ document: root.document, request: transport, storage: root.localStorage,
      confirm: root.confirm.bind(root), auth: () => root.MNChatAuth() });
    root.MNChat.start();
  }
})(typeof window !== 'undefined' ? window : globalThis);
