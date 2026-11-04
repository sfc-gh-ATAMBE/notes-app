import { TimestampExtension } from './timing.js';
export { TimestampExtension, timingLabel, recoverMeetingDrafts } from './timing.js';
import { Editor, mergeAttributes } from '@tiptap/core';
import StarterKit from '@tiptap/starter-kit';
import Link from '@tiptap/extension-link';
import TaskList from '@tiptap/extension-task-list';
import TaskItem from '@tiptap/extension-task-item';
import { MarkdownManager } from '@tiptap/markdown';

const markdown = new MarkdownManager({ extensions: [StarterKit, TaskList, TaskItem] });
export const fromMarkdown = text => markdown.parse(text);
export const toMarkdown = body => markdown.serialize(body);

export const empty = () => ({ type: 'doc', content: [{ type: 'paragraph' }] });
export function internalRef(value) {
  const id = '[A-Za-z0-9_-]{1,200}', block = '[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}';
  const pattern = new RegExp(`^#/ref/((?:page|meeting|todo|resource|client|concept|person|workstream):${id}|document:${id}(?::${block}(?::r[0-9]{1,10})?)?|summary:${id}:(?:local|zoom|zoom_native)|transcript:${id}:(?:local|zoom|live)|note:${id}:[1-9][0-9]{0,18}|slack:[CDG][A-Z0-9]+:[0-9]{1,20}\\.[0-9]{1,10})$`);
  return typeof value === 'string' && !/[\s\u0000-\u001f\u007f]/.test(value) ? pattern.exec(value)?.[1] || null : null;
}
export function safeUrl(value) {
  if (typeof value !== 'string' || value.length > 4096 || /[\s\u0000-\u001f\u007f]/.test(value)) return false;
  if (internalRef(value)) return true;
  try { const url = new URL(value); return ['http:', 'https:'].includes(url.protocol) && !!url.hostname && !url.username && !url.password
    || url.protocol === 'mailto:' && !!url.pathname && !url.host; } catch { return false; }
}

const listTypes = new Set(['1', 'a', 'A', 'i', 'I']);
const listStart = value => Number.isInteger(value) && value >= 1 && value <= 100000 ? value : 1;

// A detached template keeps scripts and resource elements inert during parsing.
// Its DOM is only traversed to build JSON; clipboard elements are never mounted.
// Only structural attributes below are read; copied identity/evidence is not trusted.
export function clipboardHTML(html) {
  if (!html || html.length > 200000) return null;
  const template = document.createElement('template');
  template.innerHTML = html;
  const root = template.content;
  let visited = 0;
  const budget = depth => { if (++visited > 10000 || depth > 28) throw new Error('Clipboard too complex'); };
  const markTags = Object.assign(Object.create(null), { b: 'bold', strong: 'bold', i: 'italic', em: 'italic', u: 'underline', code: 'code' });
  const wrappers = new Set(['div', 'span', 'section', 'article', 'main', 'label']);
  const blockTags = new Set(['p', 'h1', 'h2', 'h3', 'ul', 'ol', 'blockquote', 'pre']);
  const inline = (nodes, marks = [], depth = 0) => {
    const output = [];
    for (const child of nodes) {
      budget(depth);
      if (child.nodeType === 3) {
        const text = child.textContent.replace(/[\t\r\n ]+/g, ' ');
        if (text) output.push({ type: 'text', text, ...(marks.length ? { marks } : {}) });
        continue;
      }
      if (child.nodeType !== 1) continue;
      const tag = child.localName;
      if (tag === 'br') { output.push({ type: 'hardBreak' }); continue; }
      let mark = markTags[tag] ? { type: markTags[tag] } : null;
      if (tag === 'a' && safeUrl(child.getAttribute('href'))) mark = { type: 'link', attrs: { href: child.getAttribute('href') } };
      if (mark || tag === 'a' || wrappers.has(tag)) {
        const next = mark ? [...marks.filter(value => value.type !== mark.type), mark] : marks;
        output.push(...inline(child.childNodes, next, depth + 1));
      }
    }
    return output;
  };
  const paragraph = content => ({ type: 'paragraph', ...(content.length ? { content } : {}) });
  const blocks = (nodes, depth = 0, inItem = false) => {
    const output = []; let pending = [];
    const flush = () => {
      if (pending.length) {
        const content = inline(pending, [], depth + 1);
        if (content.some(value => value.type !== 'text' || value.text.trim())) output.push(paragraph(content));
        pending = [];
      }
    };
    for (const child of nodes) {
      budget(depth);
      if (child.nodeType === 3) { pending.push(child); continue; }
      if (child.nodeType !== 1) continue;
      const tag = child.localName;
      if (wrappers.has(tag) && [...child.children].some(value => blockTags.has(value.localName) || wrappers.has(value.localName))) {
        flush(); output.push(...blocks(child.childNodes, depth + 1, inItem));
      } else if (!blockTags.has(tag)) {
        // Unknown/active tags are discarded, not converted to executable markup.
        if (markTags[tag] || ['a', 'br'].includes(tag) || wrappers.has(tag)) pending.push(child);
      } else {
        flush();
        if (['p', 'h1', 'h2', 'h3'].includes(tag)) {
          const content = inline(child.childNodes, [], depth + 1);
          // A lone BR inside a list paragraph is an editor placeholder, not a line break.
          if (inItem && content.length === 1 && content[0].type === 'hardBreak') content.length = 0;
          output.push(tag === 'p' ? paragraph(content) : { type: 'heading', attrs: { level: Number(tag[1]) }, content });
        } else if (tag === 'pre') {
          // textContent does not import attributes or interpret code as markup.
          const text = [...child.childNodes].filter(value => value.nodeType === 3 || value.nodeType === 1 && value.localName === 'code').map(value => value.textContent).join('').replace(/\r\n?/g, '\n');
          output.push({ type: 'codeBlock', ...(text ? { content: [{ type: 'text', text }] } : {}) });
        } else if (tag === 'blockquote') {
          const content = blocks(child.childNodes, depth + 1);
          if (content.length) output.push({ type: 'blockquote', content });
        } else {
          const type = tag === 'ol' ? 'orderedList' : child.getAttribute('data-type') === 'taskList' ? 'taskList' : 'bulletList';
          const content = [];
          for (const item of child.children) {
            budget(depth + 1);
            if (item.localName !== 'li') continue;
            const itemBlocks = blocks(item.childNodes, depth + 1, true);
            if (itemBlocks[0]?.type !== 'paragraph') itemBlocks.unshift(paragraph([]));
            content.push({ type: type === 'taskList' ? 'taskItem' : 'listItem', content: itemBlocks,
              ...(type === 'taskList' ? { attrs: { checked: item.getAttribute('data-checked') === 'true' } } : {}) });
          }
          if (content.length) {
            const start = child.getAttribute('start'), style = child.getAttribute('type');
            output.push({ type, content, ...(type === 'orderedList' ? { attrs: {
              start: /^\d{1,6}$/.test(start || '') ? listStart(Number(start)) : 1,
              type: listTypes.has(style) ? style : null,
            } } : {}) });
          }
        }
      }
    }
    flush(); return output;
  };
  try { const content = blocks(root.childNodes); return content.length ? content : null; }
  catch { return null; }
}

export function clipboardText(text) {
  const lines = text.replace(/\r\n?/g, '\n').split('\n');
  const paragraph = text => ({ type: 'paragraph', ...(text ? { content: text.split('\n').flatMap((line, index) => [
    ...(index ? [{ type: 'hardBreak' }] : []), ...(line ? [{ type: 'text', text: line }] : []),
  ]) } : {}) });
  const item = line => {
    const match = /^(\s*)(?:([-*+\u2022])\s+(?:\[([ xX])\]\s+)?|(\d{1,6})[.)]\s+|\[([ xX])\]\s+)(.*)$/.exec(line);
    if (!match || match[4] && listStart(Number(match[4])) !== Number(match[4])) return null;
    const checked = match[3] ?? match[5];
    return { indent: match[1].replace(/\t/g, '    ').length, type: checked !== undefined ? 'taskList' : match[4] ? 'orderedList' : 'bulletList',
      start: Number(match[4] || 1), checked: checked?.toLowerCase() === 'x', text: match[6] };
  };
  const output = []; let at = 0;
  const list = (first, depth = 0) => {
    if (depth > 12) throw new Error('Clipboard list too deep');
    const node = { type: first.type, content: [], ...(first.type === 'orderedList' ? { attrs: { start: first.start, type: null } } : {}) };
    while (at < lines.length) {
      const current = item(lines[at]);
      if (!current || current.indent !== first.indent || current.type !== first.type) break;
      const entry = { type: first.type === 'taskList' ? 'taskItem' : 'listItem', content: [paragraph(current.text)],
        ...(first.type === 'taskList' ? { attrs: { checked: current.checked } } : {}) };
      node.content.push(entry); at++;
      while (item(lines[at] || '')?.indent > first.indent) entry.content.push(list(item(lines[at]), depth + 1));
      // Plaintext copied from an HTML list can have one spacer between each LI.
      const next = item(lines[at + 1] || '');
      if (lines[at] === '' && next?.indent === first.indent && next.type === first.type) at++;
    }
    return node;
  };
  while (at < lines.length) {
    const current = item(lines[at]);
    if (current) { output.push(list(current)); continue; }
    if (!lines[at].trim()) { output.push(paragraph('')); at++; continue; }
    const run = [];
    while (at < lines.length && lines[at].trim() && !item(lines[at])) run.push(lines[at++]);
    output.push(paragraph(run.join('\n')));
  }
  // One empty line separates paragraphs; additional empty lines remain intentional.
  return output.filter((node, index) => node.content || index === 0 || !output[index - 1].content || index === output.length - 1);
}

export function pasteClipboard(editor, event) {
  event.preventDefault();
  const clipboard = event.clipboardData;
  if (!clipboard) return true;
  const text = clipboard.getData('text/plain');
  if (text.length > 200000) return true;
  if (editor.isActive('codeBlock')) {
    if (text) editor.view.dispatch(editor.state.tr.insertText(text.replace(/\r\n?/g, '\n')).scrollIntoView());
  } else {
    try {
      const content = clipboardHTML(clipboard.getData('text/html')) || (text ? clipboardText(text) : null);
      if (content && new Blob([JSON.stringify({ type: 'doc', content })]).size <= 200000) editor.commands.insertContent(content);
    } catch { /* Oversized/deep clipboard structures leave the document untouched. */ }
  }
  return true;
}

const SafeLink = Link.extend({
  renderHTML({ HTMLAttributes }) {
    const attrs = mergeAttributes(this.options.HTMLAttributes, HTMLAttributes);
    if (!safeUrl(attrs.href)) return ['span', {}, 0];
    if (internalRef(attrs.href)) { delete attrs.target; delete attrs.rel; attrs.title = 'Ctrl/Cmd-click to open internal link'; }
    return ['a', attrs, 0];
  },
}).configure({ openOnClick: false, autolink: false, linkOnPaste: false, isAllowedUri: safeUrl,
  HTMLAttributes: { target: '_blank', rel: 'noopener noreferrer nofollow' } });

// A reopened session owns the shared key, including while an old request finishes.
const draftOwners = new WeakMap();

// A draft is deleted only after the exact sent generation has been acknowledged.
export class DraftSession {
  constructor({ key, document, save, onFinish, autosave = true, storage = localStorage, changed = () => {} }) {
    this.key = `rich-draft:${key}`; this.storage = storage; this.remote = document;
    this.document = structuredClone(document); this.send = save; this.changed = changed; this.onFinish = onFinish;
    this.autosave = autosave; this.owner = crypto.randomUUID();
    if (!draftOwners.has(storage)) draftOwners.set(storage, new Map());
    draftOwners.get(storage).set(this.key, this.owner);
    this.generation = 0; this.savedGeneration = 0; this.saving = false; this.conflict = null; this.error = null; this.disposed = false;
    try {
      this.lastDraft = storage.getItem(this.key);
      const draft = JSON.parse(this.lastDraft);
      if (draft?.document) {
        this.document = draft.document; this.generation = 1;
        if (draft.baseRevision !== document.revision) this.conflict = document;
        this.recovered = true;
      }
    } catch { this.error = 'Local draft storage unavailable'; }
    if (this.recovered) this.retain();
  }
  get dirty() { return this.generation !== this.savedGeneration; }
  ownsDraft() {
    return draftOwners.get(this.storage)?.get(this.key) === this.owner
      && this.storage.getItem(this.key) === this.lastDraft;
  }
  removeDraft(generation = this.generation) {
    if (!this.ownsDraft()) return;
    const draft = JSON.parse(this.storage.getItem(this.key));
    if (draft?.owner === this.owner && draft.generation === generation) {
      this.storage.removeItem(this.key); this.lastDraft = null;
    }
  }
  retain() {
    try {
      if (!this.ownsDraft()) return;
      const draft = JSON.stringify({ document: this.document, baseRevision: this.remote.revision,
        owner: this.owner, generation: this.generation });
      this.storage.setItem(this.key, draft); this.lastDraft = draft;
    }
    catch { this.error = 'Could not retain local draft. Keep this page open and save.'; }
  }
  edit(fields) {
    Object.assign(this.document, fields); this.generation++; this.retain(); this.changed();
    clearTimeout(this.timer); if (this.autosave && !this.conflict && !this.disposed) this.timer = setTimeout(() => this.save(), 900);
  }
  async save() {
    clearTimeout(this.timer);
    if (!this.dirty || this.conflict || this.disposed) return false;
    if (this.saving) { if (this.autosave) this.timer = setTimeout(() => this.save(), 150); return false; }
    const generation = this.generation, sent = structuredClone(this.document);
    this.saving = true; this.error = null; this.changed();
    try {
      const result = await this.send(sent, this.remote.revision);
      this.remote = result; this.document.revision = result.revision; this.savedGeneration = generation;
      if (!this.dirty) {
        this.document = structuredClone(result);
        try { this.removeDraft(generation); } catch { /* saved server-side */ }
      } else this.retain();
      this.recovered = false;
      return true;
    } catch (error) {
      if (error.status === 409 && error.data?.document) this.conflict = error.data.document;
      this.error = error.message || 'Save failed'; this.retain(); return false;
    } finally {
      this.saving = false; this.changed();
      if (this.autosave && !this.disposed && this.dirty && !this.conflict && !this.error) this.timer = setTimeout(() => this.save(), 0);
    }
  }
  async finish() {
    if (this.finishing) return this.finishing;
    this.finishing = (async () => {
      while (this.saving) await new Promise(resolve => setTimeout(resolve, 20));
      if (this.conflict || this.dirty && !await this.save() || this.dirty) return false;
      const generation = this.generation;
      try {
        const signature = JSON.stringify(this.remote);
        if (this.finishedSignature === signature) return true;
        await this.onFinish?.(structuredClone(this.remote));
        if (this.generation !== generation) return false;
        this.finishedSignature = signature;
        this.error = null; this.changed(); return true;
      } catch (error) {
        this.error = error.message || 'Finish failed'; this.changed(); return false;
      }
    })();
    try { return await this.finishing; } finally { this.finishing = null; }
  }
  reload() {
    clearTimeout(this.timer); this.remote = this.conflict || this.remote;
    this.document = structuredClone(this.remote); this.savedGeneration = this.generation;
    this.conflict = null; this.error = null; this.recovered = false;
    this.removeDraft(); this.changed();
  }
  keepDraft() {
    if (!this.conflict) return;
    this.remote = this.conflict; this.document.revision = this.remote.revision;
    this.conflict = null; this.error = null; this.retain(); this.changed();
    // Explicit action authorizes a whole-document retry against the latest revision.
    return this.save();
  }
  dispose() { this.disposed = true; clearTimeout(this.timer); if (this.dirty) this.retain(); }
}

const sessions = new Set();
export function track(session) { sessions.add(session); return () => { session.dispose(); sessions.delete(session); }; }
export const pending = () => [...sessions].some(session => session.dirty || session.saving);
export async function flush() { await Promise.all([...sessions].filter(session => session.autosave).map(session => session.save())); }
export async function finishAll() { return (await Promise.all([...sessions].map(session => {
  // Navigation retains explicitly reviewed drafts; it never authorizes a plan PUT.
  if (!session.autosave) { if (session.dirty) session.retain(); return true; }
  return session.onFinish ? session.finish() : session.dirty ? session.save() : true;
}))).every(Boolean); }
export function detach() { for (const session of sessions) session.dispose(); sessions.clear(); }

export function mount(element, options) {
  const session = new DraftSession(options);
  sessions.add(session);
  element.classList.add('rich-editor');
  const toolbar = document.createElement('div'); toolbar.className = 'rt-bar';
  const surface = document.createElement('div'); surface.className = 'rich-surface';
  const status = document.createElement('div'); status.className = 'muted editor-status'; status.setAttribute('role', 'status');
  const controls = document.createElement('div'); controls.className = 'row editor-controls';
  const save = document.createElement('button'); save.textContent = 'Save';
  const reload = document.createElement('button'); reload.textContent = 'Reload server (discard draft)';
  const keep = document.createElement('button'); keep.textContent = 'Keep draft and retry';
  controls.append(save, reload, keep); element.replaceChildren(toolbar, surface, status, controls);
  const editor = new Editor({
    element: surface, content: session.document.body || empty(),
    extensions: [StarterKit.configure({ heading: { levels: [1, 2, 3] }, strike: false, horizontalRule: false,
      link: false }), SafeLink, TaskList, TaskItem.configure({ nested: true }),
      ...(options.meeting ? [TimestampExtension.configure({ context: options.timingContext, ...(options.clock ? { clock: options.clock } : {}) })] : [])],
    editorProps: {
      attributes: { role: 'textbox', 'aria-label': options.label || 'Note body', 'aria-multiline': 'true' },
      handlePaste: (_view, event) => pasteClipboard(editor, event),
      handleKeyDown: (_view, event) => {
        if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === 's') {
          event.preventDefault(); event.stopPropagation();
          options.onFinish ? session.finish() : session.save(); return true;
        }
        if ((event.metaKey || event.ctrlKey) && event.key === 'Enter' && options.onSubmit) {
          event.preventDefault(); options.onSubmit(session, editor); return true;
        }
        return false;
      },
    },
    onUpdate: () => session.edit({ body: editor.getJSON() }),
  });
  surface.addEventListener('click', event => {
    const anchor = event.target.closest?.('a');
    if (anchor && internalRef(anchor.getAttribute('href')) && (event.metaKey || event.ctrlKey)) {
      event.preventDefault(); window.location.hash = anchor.getAttribute('href');
    }
  });
  const commands = [
    ['Paragraph', () => editor.chain().focus().setParagraph().run()],
    ['H1', () => editor.chain().focus().toggleHeading({ level: 1 }).run()],
    ['H2', () => editor.chain().focus().toggleHeading({ level: 2 }).run()],
    ['H3', () => editor.chain().focus().toggleHeading({ level: 3 }).run()],
    ['Bold', () => editor.chain().focus().toggleBold().run()],
    ['Italic', () => editor.chain().focus().toggleItalic().run()],
    ['Underline', () => editor.chain().focus().toggleUnderline().run()],
    ['Bullets', () => editor.chain().focus().toggleBulletList().run()],
    ['Numbered', () => editor.chain().focus().toggleOrderedList().run()],
    ['Checklist', () => editor.chain().focus().toggleTaskList().run()],
    ['Quote', () => editor.chain().focus().toggleBlockquote().run()],
    ['Code', () => editor.chain().focus().toggleCodeBlock().run()],
    ['Link', () => { const url = prompt('Link URL (https:// or mailto:)', editor.getAttributes('link').href || 'https://');
      if (url === '') return editor.chain().focus().unsetLink().run();
      if (url && safeUrl(url)) editor.chain().focus().extendMarkRange('link').setLink({ href: url }).run(); }],
    ['Undo', () => editor.chain().focus().undo().run()], ['Redo', () => editor.chain().focus().redo().run()],
  ];
  const format = document.createElement('select'); format.setAttribute('aria-label', 'Block format'); format.title = 'Block format';
  for (const [value, label] of [['paragraph', 'Normal'], ['heading1', 'Heading 1'], ['heading2', 'Heading 2'], ['heading3', 'Heading 3'], ['codeBlock', 'Code block']]) {
    const option = document.createElement('option'); option.value = value; option.textContent = label; format.append(option);
  }
  format.onchange = () => {
    if (format.value.startsWith('heading')) editor.chain().focus().setHeading({ level: Number(format.value.slice(-1)) }).run();
    else if (format.value === 'codeBlock') editor.chain().focus().setCodeBlock().run();
    else editor.chain().focus().setParagraph().run();
  };
  toolbar.append(format);
  const icons = {
    Bold: 'M7 4h6a4 4 0 010 8H7zm0 8h7a4 4 0 010 8H7z',
    Italic: 'M10 4h10M4 20h10M15 4L9 20',
    Underline: 'M6 4v7a6 6 0 0012 0V4M4 21h16',
    Bullets: 'M9 6h12M9 12h12M9 18h12M3 6h1M3 12h1M3 18h1',
    Numbered: 'M9 6h12M9 12h12M9 18h12M3 3v5M2 8h3M2 12h3l-3 5h3',
    Checklist: 'M2 5l2 2 4-4M10 6h11M2 13l2 2 4-4M10 14h11M10 21h11',
    Quote: 'M4 5h6v8H4zm0 8v5l6-5M14 5h6v8h-6zm0 8v5l6-5',
    Code: 'M8 5l-6 7 6 7M16 5l6 7-6 7M14 3l-4 18',
    Link: 'M10 14l4-4M8 16l-2 2a4 4 0 01-6-6l4-4M16 8l2-2a4 4 0 016 6l-4 4',
    Undo: 'M8 4L2 10l6 6M2 10h12a7 7 0 017 7',
    Redo: 'M16 4l6 6-6 6M22 10H10a7 7 0 00-7 7',
  };
  const states = { Bold: 'bold', Italic: 'italic', Underline: 'underline', Bullets: 'bulletList', Numbered: 'orderedList', Checklist: 'taskList', Quote: 'blockquote', Code: 'codeBlock', Link: 'link' };
  for (const [label, command] of commands.slice(4)) {
    const button = document.createElement('button'); button.type = 'button'; button.className = 'rt-icon'; button.title = label; button.setAttribute('aria-label', label);
    const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg'); svg.setAttribute('viewBox', '0 0 24 24'); svg.setAttribute('aria-hidden', 'true');
    const path = document.createElementNS(svg.namespaceURI, 'path'); path.setAttribute('d', icons[label]); svg.append(path); button.append(svg);
    button.onmousedown = event => event.preventDefault(); button.onclick = command; toolbar.append(button);
    const update = () => { if (states[label]) button.setAttribute('aria-pressed', String(editor.isActive(states[label]))); };
    editor.on('transaction', update); update();
  }
  if (options.searchRefs) {
    const pickerButton = document.createElement('button'); pickerButton.type = 'button';
    pickerButton.className = 'rt-text';
    pickerButton.textContent = 'Internal link'; pickerButton.setAttribute('aria-label', 'Insert internal link');
    pickerButton.onmousedown = event => event.preventDefault();
    pickerButton.onclick = () => {
      const selection = { from: editor.state.selection.from, to: editor.state.selection.to };
      const panel = document.createElement('div'); panel.setAttribute('role', 'group'); panel.setAttribute('aria-label', 'Internal link picker');
      const input = document.createElement('input'); input.type = 'search'; input.maxLength = 200; input.setAttribute('aria-label', 'Search local notes and meetings');
      const results = document.createElement('div'), message = document.createElement('div'); message.setAttribute('role', 'status');
      const close = document.createElement('button'); close.type = 'button'; close.textContent = 'Cancel';
      let sequence = 0;
      const dismiss = () => { sequence++; panel.remove(); pickerButton.disabled = false; pickerButton.focus(); };
      close.onclick = dismiss; panel.onkeydown = event => { if (event.key === 'Escape') { event.preventDefault(); dismiss(); } };
      const search = async () => {
        const request = ++sequence; results.replaceChildren(); message.textContent = 'Searching...';
        try {
          const entries = await options.searchRefs(input.value);
          if (request !== sequence || !panel.isConnected) return;
          message.textContent = entries.length ? '' : 'No matching notes or meetings.';
          for (const entry of entries) {
            if (!internalRef(entry.href) || entry.availability === 'missing') continue;
            const choice = document.createElement('button'); choice.type = 'button';
            choice.textContent = `${entry.title} (${entry.kind}${entry.deliverable ? ', Deliverable' : ''}${entry.archived ? ', archived' : ''})`;
            choice.onclick = () => {
              editor.chain().focus().setTextSelection(selection).run();
              if (selection.from === selection.to) editor.commands.insertContent({ type: 'text', text: entry.title, marks: [{ type: 'link', attrs: { href: entry.href } }] });
              else editor.chain().focus().setLink({ href: entry.href }).run();
              dismiss();
            };
            results.append(choice);
          }
        } catch { if (request === sequence && panel.isConnected) message.textContent = 'Search failed. Type to retry.'; }
      };
      input.oninput = search; panel.append(input, message, results, close); controls.before(panel);
      pickerButton.disabled = true; input.focus(); search();
    };
    toolbar.append(pickerButton);
  }
  const updateFormat = () => { format.value = editor.isActive('heading') ? 'heading' + editor.getAttributes('heading').level : editor.isActive('codeBlock') ? 'codeBlock' : 'paragraph'; };
  editor.on('transaction', updateFormat); updateFormat();
  const externalChanged = options.changed;
  session.changed = () => {
    status.textContent = session.conflict ? 'Conflict: your draft is retained. Reload server or keep draft and retry.'
      : session.error ? `Error: ${session.error}. Draft retained; retry Save.`
      : session.saving ? 'Saving...' : session.dirty ? (session.recovered ? 'Recovered local draft - review and Save' : 'Unsaved changes (local draft retained)') : 'Saved';
    status.classList.toggle('err', !!session.error || !!session.conflict);
    save.disabled = session.saving || !!session.conflict || (!session.dirty && !options.onFinish);
    reload.hidden = keep.hidden = !session.conflict;
    externalChanged?.(session);
  };
  save.onclick = () => options.onFinish ? session.finish() : session.save();
  element.onkeydown = event => {
    if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === 's') {
      event.preventDefault(); event.stopPropagation();
      options.onFinish ? session.finish() : session.save();
    }
  };
  reload.onclick = () => { if (!confirm('Discard the retained draft and reload the server document?')) return;
    session.reload(); editor.commands.setContent(session.document.body, { emitUpdate: false }); options.onReload?.(session.document); };
  keep.onclick = () => session.keepDraft();
  session.changed();
  return { editor, session, destroy: () => { session.dispose(); sessions.delete(session); editor.destroy(); } };
}

// Read-only rendering uses DOM nodes/textContent, never HTML from persisted content.
export function render(documentBody) {
  const tags = { doc: 'div', paragraph: 'p', bulletList: 'ul', orderedList: 'ol', taskList: 'ul',
    listItem: 'li', taskItem: 'li', blockquote: 'blockquote', codeBlock: 'pre', hardBreak: 'br' };
  function node(value) {
    if (value.type === 'text') {
      let element = document.createTextNode(value.text || '');
      for (const mark of value.marks || []) {
        const tag = { bold: 'strong', italic: 'em', underline: 'u', code: 'code', link: 'a' }[mark.type];
        if (!tag || tag === 'a' && !safeUrl(mark.attrs?.href)) continue;
        const wrapper = document.createElement(tag);
        if (tag === 'a') { wrapper.href = mark.attrs.href;
          if (!internalRef(mark.attrs.href)) { wrapper.target = '_blank'; wrapper.rel = 'noopener noreferrer'; } }
        wrapper.append(element); element = wrapper;
      }
      return element;
    }
    const tag = value.type === 'heading' ? `h${Math.max(1, Math.min(3, value.attrs?.level || 1))}` : tags[value.type] || 'div';
    const element = document.createElement(tag);
    if (value.type === 'orderedList') {
      element.start = listStart(value.attrs?.start);
      if (listTypes.has(value.attrs?.type)) element.setAttribute('type', value.attrs.type);
    }
    if (value.type === 'taskItem') { const check = document.createElement('input'); check.type = 'checkbox'; check.disabled = true; check.checked = !!value.attrs?.checked; element.append(check); }
    for (const child of value.content || []) element.append(node(child));
    return element;
  }
  return node(documentBody || empty());
}
