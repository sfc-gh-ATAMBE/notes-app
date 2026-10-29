import { Editor } from '@tiptap/core';
import StarterKit from '@tiptap/starter-kit';
import TaskList from '@tiptap/extension-task-list';
import TaskItem from '@tiptap/extension-task-item';
import { MarkdownManager } from '@tiptap/markdown';

const markdown = new MarkdownManager({ extensions: [StarterKit, TaskList, TaskItem] });
export const fromMarkdown = text => markdown.parse(text);
export const toMarkdown = body => markdown.serialize(body);

export const empty = () => ({ type: 'doc', content: [{ type: 'paragraph' }] });
export function safeUrl(value) {
  if (typeof value !== 'string' || /[\s\u0000-\u001f\u007f]/.test(value)) return false;
  try { const url = new URL(value); return ['http:', 'https:'].includes(url.protocol) && !!url.hostname && !url.username && !url.password
    || url.protocol === 'mailto:' && !!url.pathname; } catch { return false; }
}

// A draft is deleted only after the exact sent generation has been acknowledged.
export class DraftSession {
  constructor({ key, document, save, onFinish, storage = localStorage, changed = () => {} }) {
    this.key = `rich-draft:${key}`; this.storage = storage; this.remote = document;
    this.document = structuredClone(document); this.send = save; this.changed = changed; this.onFinish = onFinish;
    this.generation = 0; this.savedGeneration = 0; this.saving = false; this.conflict = null; this.error = null; this.disposed = false;
    try {
      const draft = JSON.parse(storage.getItem(this.key));
      if (draft?.document) {
        this.document = draft.document; this.generation = 1;
        if (draft.baseRevision !== document.revision) this.conflict = document;
        this.recovered = true;
      }
    } catch { this.error = 'Local draft storage unavailable'; }
  }
  get dirty() { return this.generation !== this.savedGeneration; }
  retain() {
    try { this.storage.setItem(this.key, JSON.stringify({ document: this.document, baseRevision: this.remote.revision })); }
    catch { this.error = 'Could not retain local draft. Keep this page open and save.'; }
  }
  edit(fields) {
    Object.assign(this.document, fields); this.generation++; this.retain(); this.changed();
    clearTimeout(this.timer); if (!this.conflict) this.timer = setTimeout(() => this.save(), 900);
  }
  async save() {
    clearTimeout(this.timer);
    if (!this.dirty || this.conflict) return false;
    if (this.saving) { this.timer = setTimeout(() => this.save(), 150); return false; }
    const generation = this.generation, sent = structuredClone(this.document);
    this.saving = true; this.error = null; this.changed();
    try {
      const result = await this.send(sent, this.remote.revision);
      this.remote = result; this.document.revision = result.revision; this.savedGeneration = generation;
      if (!this.dirty) {
        this.document = structuredClone(result);
        try { this.storage.removeItem(this.key); } catch { /* saved server-side */ }
      } else this.retain();
      this.recovered = false;
      return true;
    } catch (error) {
      if (error.status === 409 && error.data?.document) this.conflict = error.data.document;
      this.error = error.message || 'Save failed'; this.retain(); return false;
    } finally {
      this.saving = false; this.changed();
      if (!this.disposed && this.dirty && !this.conflict && !this.error) this.timer = setTimeout(() => this.save(), 0);
    }
  }
  async finish() {
    if (this.finishing) return this.finishing;
    this.finishing = (async () => {
      while (this.saving) await new Promise(resolve => setTimeout(resolve, 20));
      if (this.conflict || this.dirty && !await this.save() || this.dirty) return false;
      const generation = this.generation;
      try {
        await this.onFinish?.(structuredClone(this.remote));
        if (this.generation !== generation) return false;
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
    this.storage.removeItem(this.key); this.changed();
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
export async function flush() { await Promise.all([...sessions].map(session => session.save())); }
export async function finishAll() { return (await Promise.all([...sessions].map(session => session.onFinish ? session.finish() : session.dirty ? session.save() : true))).every(Boolean); }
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
  const done = document.createElement('button'); done.textContent = 'Done editing'; done.hidden = !options.onFinish;
  controls.append(save, done, reload, keep); element.replaceChildren(toolbar, surface, status, controls);
  const editor = new Editor({
    element: surface, content: session.document.body || empty(),
    extensions: [StarterKit.configure({ heading: { levels: [1, 2, 3] }, strike: false, horizontalRule: false,
      link: { openOnClick: false, autolink: false, linkOnPaste: false, isAllowedUri: safeUrl,
        HTMLAttributes: { target: '_blank', rel: 'noopener noreferrer nofollow' } } }), TaskList, TaskItem.configure({ nested: true })],
    editorProps: {
      attributes: { role: 'textbox', 'aria-label': options.label || 'Note body', 'aria-multiline': 'true' },
      handlePaste: (_view, event) => {
        event.preventDefault(); editor.commands.insertContent({ type: 'text', text: event.clipboardData.getData('text/plain') || ' ' }); return true;
      },
      handleKeyDown: (_view, event) => {
        if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === 's') {
          event.preventDefault(); session.save(); return true;
        }
        if ((event.metaKey || event.ctrlKey) && event.key === 'Enter' && options.onSubmit) {
          event.preventDefault(); options.onSubmit(session, editor); return true;
        }
        return false;
      },
    },
    onUpdate: () => session.edit({ body: editor.getJSON() }),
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
  for (const [label, command] of commands) {
    const button = document.createElement('button'); button.type = 'button'; button.textContent = label;
    button.onmousedown = event => event.preventDefault(); button.onclick = command; toolbar.append(button);
  }
  const externalChanged = options.changed;
  session.changed = () => {
    status.textContent = session.conflict ? 'Conflict: your draft is retained. Reload server or keep draft and retry.'
      : session.error ? `Error: ${session.error}. Draft retained; retry Save.`
      : session.saving ? 'Saving...' : session.dirty ? (session.recovered ? 'Recovered local draft - review and Save' : 'Unsaved changes (local draft retained)') : 'Saved';
    status.classList.toggle('err', !!session.error || !!session.conflict);
    save.disabled = session.saving || !!session.conflict || (!session.dirty && !options.onFinish);
    done.disabled = session.saving || !!session.conflict;
    reload.hidden = keep.hidden = !session.conflict;
    externalChanged?.(session);
  };
  save.onclick = () => options.onFinish ? session.finish() : session.save();
  done.onclick = () => options.onSubmit ? options.onSubmit(session, editor) : session.finish();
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
        if (tag === 'a') { wrapper.href = mark.attrs.href; wrapper.target = '_blank'; wrapper.rel = 'noopener noreferrer'; }
        wrapper.append(element); element = wrapper;
      }
      return element;
    }
    const tag = value.type === 'heading' ? `h${Math.max(1, Math.min(3, value.attrs?.level || 1))}` : tags[value.type] || 'div';
    const element = document.createElement(tag);
    if (value.type === 'orderedList') element.start = value.attrs?.start || 1;
    if (value.type === 'taskItem') { const check = document.createElement('input'); check.type = 'checkbox'; check.disabled = true; check.checked = !!value.attrs?.checked; element.append(check); }
    for (const child of value.content || []) element.append(node(child));
    return element;
  }
  return node(documentBody || empty());
}
