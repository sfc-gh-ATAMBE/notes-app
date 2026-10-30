import { Extension } from '@tiptap/core';
import { Plugin, PluginKey } from '@tiptap/pm/state';
import { Decoration, DecorationSet } from '@tiptap/pm/view';

const timed = node => ['paragraph', 'heading', 'codeBlock'].includes(node.type.name);
const id = () => crypto.randomUUID();
const entries = doc => { const result = []; doc.descendants((node, position) => { if (timed(node)) result.push({ node, position }); }); return result; };
const key = new PluginKey('meetingTiming');
export function timingLabel(timing) {
  if (!timing) return '';
  if (timing.kind === 'authored') return `Authored ${new Date(timing.authoredAt * 1000).toLocaleString()}`;
  const seconds = Math.floor(timing.offset || 0);
  const label = `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, '0')}`;
  return timing.kind === 'legacy' ? `Legacy note ${timing.legacyNoteId} at ${label} (note-level timing)` : label;
}
export const TimestampExtension = Extension.create({
  name: 'meetingTiming',
  addOptions() { return { context: () => ({ recording: false, startedAt: null }), clock: () => Date.now() }; },
  addGlobalAttributes() {
    return [{ types: ['paragraph', 'heading', 'codeBlock'], attributes: {
      blockId: { default: null, parseHTML: () => null, renderHTML: attrs => attrs.blockId ? { 'data-block-id': attrs.blockId } : {} },
      timing: { default: null, parseHTML: () => null, rendered: false },
      provenance: { default: null, parseHTML: () => null, rendered: false },
    } }];
  },
  addProseMirrorPlugins() {
    const options = this.options;
    return [new Plugin({
      key,
      appendTransaction(transactions, oldState, newState) {
        if (!transactions.some(transaction => transaction.docChanged) || transactions.every(transaction => transaction.getMeta(key))) return null;
        const isHistory = transactions.some(change => [...Object.keys(change.meta || {})].some(name => name.startsWith('history$')));
        if (isHistory) return null;
        const previous = entries(oldState.doc), current = entries(newState.doc);
        const transaction = newState.tr, seen = new Set();
        const retained = new Set(current.map(entry => entry.node.attrs.blockId).filter(Boolean));
        const removed = previous.filter(entry => entry.node.attrs.blockId && !retained.has(entry.node.attrs.blockId));
        for (const { node, position } of current) {
          let attrs = { ...node.attrs };
          const copiedIdentity = !!attrs.blockId && seen.has(attrs.blockId);
          if (!attrs.blockId || copiedIdentity) attrs = { ...attrs, blockId: id(), timing: null, provenance: null };
          seen.add(attrs.blockId);
          // A join retains left identity and every removed block's timing evidence.
          const before = previous.find(entry => entry.node.attrs.blockId === attrs.blockId);
          const joined = before && node.textContent.length > before.node.textContent.length
            ? removed.filter(entry => {
              let mapped = entry.position;
              for (const change of transactions) mapped = change.mapping.map(mapped, -1);
              return mapped >= position && mapped <= position + node.nodeSize;
            }) : [];
          if (joined.length) {
            const provenance = [...(attrs.provenance || []), ...joined.flatMap(entry => [entry.node.attrs.timing, ...(entry.node.attrs.provenance || [])])].filter(Boolean);
            attrs.provenance = [...new Map(provenance.map(value => [JSON.stringify(value), value])).values()].slice(0, 100);
          }
          if (!attrs.timing && node.textContent.trim() && !copiedIdentity && (!before || before.node.textContent !== node.textContent)) {
            const authoredAt = options.clock() / 1000, context = options.context();
            attrs.timing = context.recording && Number.isFinite(context.startedAt)
              ? { kind: 'recording', authoredAt, offset: Math.max(0, authoredAt - context.startedAt) }
              : { kind: 'authored', authoredAt };
          }
          if (JSON.stringify(attrs) !== JSON.stringify(node.attrs)) transaction.setNodeMarkup(position, undefined, attrs);
        }
        return transaction.docChanged ? transaction.setMeta(key, true) : null;
      },
      props: {
        decorations(state) {
          const decorations = [];
          for (const { node, position } of entries(state.doc)) {
            if (!node.attrs.timing) continue;
            decorations.push(Decoration.widget(position + 1, () => {
              const span = document.createElement('span'); span.className = 'block-timestamp';
              span.contentEditable = 'false'; span.textContent = timingLabel(node.attrs.timing);
              span.title = span.textContent; span.setAttribute('aria-label', span.textContent);
              if (node.attrs.timing.kind === 'recording') {
                span.classList.add('ts');
                const seconds = Math.floor(node.attrs.timing.offset);
                span.dataset.ts = `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, '0')}`;
              }
              return span;
            }, { key: node.attrs.blockId + ':' + JSON.stringify(node.attrs.timing), side: -1, ignoreSelection: true }));
          }
          return DecorationSet.create(state.doc, decorations);
        },
      },
    })];
  },
});

// Recover old composer and per-entry drafts once into the single document draft.
// Originals remain until this exact recovered generation is acknowledged server-side.
export function recoverMeetingDrafts(mid, document, storage = localStorage, temporary = sessionStorage) {
  const target = storage.getItem(`composer-target:${mid}`), drafts = [], keys = [];
  for (let index = 0; index < storage.length; index++) {
    const key = storage.key(index);
    if (key === `rich-draft:composer:${mid}` || key?.startsWith(`rich-draft:note:${mid}:`)) {
      try { const draft = JSON.parse(storage.getItem(key)); if (draft?.document?.body) { drafts.push({ key, body: draft.document.body, workstreamId: draft.document.workstream_id }); keys.push(key); } }
      catch { /* malformed drafts stay untouched */ }
    }
  }
  const body = structuredClone(document.body);
  const paragraphs = node => { const out = []; if (['paragraph', 'heading', 'codeBlock'].includes(node.type)) out.push(node); for (const child of node.content || []) out.push(...paragraphs(child)); return out; };
  let changed = false;
  for (const draft of drafts) {
    const nid = draft.key.startsWith('rich-draft:note:') ? Number(draft.key.split(':').at(-1)) : Number(target);
    const matched = paragraphs(body).filter(node => node.attrs?.timing?.legacyNoteId === nid);
    const addition = structuredClone(draft.body);
    for (const node of paragraphs(addition)) {
      node.attrs = { ...node.attrs, blockId: id(), timing: {
        kind: 'authored', authoredAt: Date.now() / 1000,
        ...(draft.workstreamId ? { workstreamId: draft.workstreamId } : {}),
      }, provenance: null };
    }
    // Keep the imported evidence and the local draft side-by-side instead of discarding either.
    if (matched.length && JSON.stringify(draft.body) === JSON.stringify({ type: 'doc', content: matched })) continue;
    body.content.push(...addition.content); changed = true;
  }
  const text = temporary.getItem('draft:' + mid);
  if (text?.trim()) { body.content.push({ type: 'paragraph', attrs: { blockId: id(), timing: { kind: 'authored', authoredAt: Date.now() / 1000 } }, content: [{ type: 'text', text }] }); changed = true; }
  return { body, changed, acknowledge: () => {
    for (const key of keys) storage.removeItem(key);
    storage.removeItem(`composer-target:${mid}`); temporary.removeItem('draft:' + mid);
  } };
}
