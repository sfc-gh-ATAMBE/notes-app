// Step-6 images: real bundled Tiptap in jsdom with a mocked upload; no server or network.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { JSDOM } = require('jsdom');
const root = path.join(__dirname, '..');
const dom = new JSDOM('<main></main>', { url: 'http://127.0.0.1/', runScripts: 'outside-only', pretendToBeVisual: true });
const window = dom.window;
window.structuredClone = structuredClone;
window.fetch = () => { throw new Error('network is not allowed in this test'); };
window.eval(fs.readFileSync(path.join(root, 'mn/static/editor.js'), 'utf8'));
const api = window.MNEditor;
const clean = value => JSON.parse(JSON.stringify(value));
const walk = node => [node, ...(node.content || []).flatMap(walk)];
const A = 'a'.repeat(32), B = 'b'.repeat(32);
const deferred = () => { let resolve, reject; const promise = new Promise((ok, fail) => { resolve = ok; reject = fail; }); return { promise, resolve, reject }; };
const tick = () => new Promise(resolve => setTimeout(resolve, 0));
let serial = 0;
const file = (type = 'image/png', size = 100, name = 'chart.png') => {
  const value = new window.File([new Uint8Array(size)], name, { type });
  return value;
};
const create = (options = {}) => {
  const element = window.document.createElement('div'); window.document.body.append(element);
  const uploads = [];
  const controller = api.mount(element, { key: 'images-' + serial++, document: { body: options.body || api.empty(), revision: 0 },
    autosave: false, storage: window.localStorage, save: options.save || (async (sent, revision) => ({ ...sent, revision: revision + 1 })),
    uploadImage: options.uploadImage || (selected => { const pending = deferred(); uploads.push({ file: selected, ...pending }); return pending.promise; }),
    ...(options.onFinish ? { onFinish: options.onFinish } : {}) });
  return { ...controller, element, uploads };
};
const images = body => walk(body).filter(node => node.type === 'image');

(async () => {
  // Rendering derives src from the id; no src/URL is stored in JSON.
  const body = { type: 'doc', content: [{ type: 'paragraph', content: [{ type: 'text', text: 'Intro' }] },
    { type: 'image', attrs: { asset: A, alt: 'Revenue chart', caption: 'Figure 1', width: 6, height: 4 } }] };
  const shown = create({ body });
  const img = shown.editor.view.dom.querySelector('figure.rt-image img');
  assert.equal(img.getAttribute('src'), '/api/assets/' + A);
  assert.equal(img.getAttribute('alt'), 'Revenue chart');
  assert.equal(shown.editor.view.dom.querySelector('figure.rt-image figcaption').textContent, 'Figure 1');
  const json = clean(shown.editor.getJSON());
  assert.deepEqual(images(json)[0].attrs, { asset: A, alt: 'Revenue chart', caption: 'Figure 1', width: 6, height: 4 });
  assert.ok(!JSON.stringify(json).includes('/api/assets'));
  // A forged id never becomes a URL.
  const forged = create({ body: { type: 'doc', content: [{ type: 'image', attrs: { asset: '../../config', alt: 'x' } }] } });
  assert.equal(forged.editor.view.dom.querySelector('img'), null);
  assert.match(forged.editor.view.dom.textContent, /Invalid image reference/);
  forged.destroy(); shown.destroy();

  // Toolbar: Image button opens a file picker restricted to the allowlist; upload inserts a node.
  const tool = create();
  tool.editor.commands.insertContent('Before');
  const button = [...tool.element.querySelectorAll('button')].find(value => value.textContent === 'Image');
  const picker = tool.element.querySelector('input[type=file]');
  assert.equal(picker.accept, 'image/png,image/jpeg,image/webp');
  let clicked = 0; picker.click = () => { clicked++; };
  button.click(); assert.equal(clicked, 1);
  Object.defineProperty(picker, 'files', { configurable: true, value: [file()] });
  picker.onchange();
  assert.equal(tool.uploads.length, 1);
  assert.ok(api.pending(), 'upload in flight counts as pending');
  assert.match(tool.element.querySelector('.editor-status').textContent, /Uploading image/);
  tool.uploads[0].resolve({ id: A, mime: 'image/png', width: 6, height: 4 });
  await tick(); await tick();
  assert.deepEqual(images(clean(tool.editor.getJSON()))[0].attrs, { asset: A, alt: '', caption: null, width: 6, height: 4 });
  assert.match(tool.element.querySelector('.editor-status').textContent, /Image added/);
  // Alt/caption editing on a selected image.
  const position = (() => { let at = null; tool.editor.state.doc.descendants((node, pos) => { if (node.type.name === 'image') at = pos; }); return at; })();
  tool.editor.commands.setNodeSelection(position);
  const answers = ['Q3 revenue chart', 'Quarterly view'];
  window.prompt = () => answers.shift();
  [...tool.element.querySelectorAll('button')].find(value => value.textContent === 'Image text').click();
  assert.deepEqual(images(clean(tool.editor.getJSON()))[0].attrs, { asset: A, alt: 'Q3 revenue chart', caption: 'Quarterly view', width: 6, height: 4 });
  // Unsupported types/sizes and malformed responses never insert.
  tool.uploadImage(file('image/svg+xml', 10, 'x.svg'));
  tool.uploadImage(file('image/gif', 10, 'x.gif'));
  tool.uploadImage(file('image/png', 10 * 1024 * 1024 + 1));
  assert.equal(tool.uploads.length, 1);
  const bad = tool.uploadImage(file()); tool.uploads[1].resolve({ id: '../etc', mime: 'image/png' }); await bad;
  const failed = tool.uploadImage(file()); tool.uploads[2].reject(new Error('Declared type does not match image content')); await failed;
  await tick();
  assert.equal(images(clean(tool.editor.getJSON())).length, 1);
  assert.match(tool.element.querySelector('.editor-status').textContent, /upload failed: Declared type/);
  await tool.session.save();
  assert.deepEqual(images(clean(tool.session.remote.body))[0].attrs.asset, A, 'image survives save');
  tool.destroy();

  // Paste of image files uploads; remote clipboard <img> sources are still discarded.
  const pasted = create();
  const pasteEvent = (data) => { const event = new window.Event('paste', { bubbles: true, cancelable: true }); event.clipboardData = data; pasted.editor.view.dom.dispatchEvent(event); return event; };
  let event = pasteEvent({ files: [file('image/webp', 50, 'shot.webp')], getData: () => '' });
  assert.ok(event.defaultPrevented);
  assert.equal(pasted.uploads.length, 1); assert.equal(pasted.uploads[0].file.type, 'image/webp');
  pasted.uploads[0].resolve({ id: B, mime: 'image/webp', width: 10, height: 10 }); await tick(); await tick();
  assert.equal(images(clean(pasted.editor.getJSON()))[0].attrs.asset, B);
  pasted.editor.commands.focus('end');
  event = pasteEvent({ files: [], getData: type => type === 'text/html' ? '<p>Hi<img src="https://evil.invalid/x.png" onerror="evil()"></p><img src="/api/assets/' + A + '">' : 'Hi' });
  assert.ok(event.defaultPrevented);
  assert.equal(pasted.uploads.length, 1, 'remote/HTML images are never fetched or uploaded');
  assert.equal(images(clean(pasted.editor.getJSON())).length, 1, 'clipboard HTML never creates image nodes');
  assert.equal(pasted.editor.view.dom.querySelectorAll('img').length, 1);
  assert.equal(pasted.editor.view.dom.querySelector('img[src^="https:"]'), null);
  pasted.destroy();

  // Drop of image files uploads at the drop position; non-image files are refused.
  const dropped = create({ body: { type: 'doc', content: [{ type: 'paragraph', content: [{ type: 'text', text: 'One' }] }, { type: 'paragraph', content: [{ type: 'text', text: 'Two' }] }] } });
  dropped.editor.view.posAtCoords = () => ({ pos: 5 });
  const drop = files => { const value = new window.Event('drop', { bubbles: true, cancelable: true }); value.dataTransfer = { files, getData: () => '', types: ['Files'] }; value.clientX = 1; value.clientY = 1; dropped.editor.view.dom.dispatchEvent(value); return value; };
  assert.ok(drop([file('application/x-sh', 10, 'evil.sh')]).defaultPrevented);
  assert.equal(dropped.uploads.length, 0);
  assert.match(dropped.element.querySelector('.editor-status').textContent, /Only PNG, JPEG or WebP/);
  assert.ok(drop([file('image/jpeg', 10, 'a.jpg')]).defaultPrevented);
  assert.equal(dropped.uploads.length, 1);
  // Typing before the response arrives: the insertion point is mapped, not stale.
  dropped.editor.commands.insertContentAt(1, 'Zero ');
  dropped.uploads[0].resolve({ id: A, mime: 'image/jpeg', width: 6, height: 4 }); await tick(); await tick();
  assert.deepEqual(clean(dropped.editor.getJSON()).content.map(node => node.type), ['paragraph', 'image', 'paragraph']);
  assert.equal(clean(dropped.editor.getJSON()).content[0].content[0].text, 'Zero One');
  dropped.destroy();

  // finishAll waits for a pending upload, then saves the inserted image.
  const saves = [];
  const waiting = create({ save: async (sent, revision) => { saves.push(clean(sent.body)); return { ...sent, revision: revision + 1 }; } });
  waiting.session.autosave = true;
  waiting.uploadImage(file());
  let finished = false;
  const done = api.finishAll().then(value => { finished = value; });
  await tick(); await tick();
  assert.equal(finished, false, 'navigation barrier holds while uploading');
  assert.equal(saves.length, 0);
  waiting.uploads[0].resolve({ id: A, mime: 'image/png', width: 6, height: 4 });
  await done;
  assert.equal(finished, true);
  assert.equal(images(saves.at(-1))[0].attrs.asset, A);
  assert.equal(api.pending(), false);
  waiting.destroy();

  // finish() on an onFinish session also waits.
  const finishes = [];
  const explicit = create({ onFinish: async document => { finishes.push(clean(document.body)); } });
  explicit.uploadImage(file());
  const finishing = explicit.session.finish();
  await tick();
  assert.equal(finishes.length, 0);
  explicit.uploads[0].resolve({ id: B, mime: 'image/png', width: 1, height: 1 });
  assert.equal(await finishing, true);
  assert.equal(images(finishes[0])[0].attrs.asset, B);
  explicit.destroy();

  // A late response after destroy/reopen never inserts into the old or new editor.
  const key = 'images-late';
  const element = window.document.createElement('div'); window.document.body.append(element);
  let late;
  const first = api.mount(element, { key, document: { body: api.empty(), revision: 0 }, autosave: false, storage: window.localStorage,
    save: async (sent, revision) => ({ ...sent, revision: revision + 1 }), uploadImage: () => { late = deferred(); return late.promise; } });
  const lateTask = first.uploadImage(file());
  first.destroy();
  assert.equal(api.pending(), false, 'destroyed editor uploads no longer hold navigation');
  const second = api.mount(element, { key, document: { body: api.empty(), revision: 0 }, autosave: false, storage: window.localStorage,
    save: async (sent, revision) => ({ ...sent, revision: revision + 1 }) });
  late.resolve({ id: A, mime: 'image/png', width: 6, height: 4 });
  await lateTask; await tick();
  assert.equal(images(clean(second.editor.getJSON())).length, 0);
  assert.equal(second.session.dirty, false);
  second.destroy();

  // Read-only renderer: DOM nodes only, src derived from a validated id.
  const rendered = api.render({ type: 'doc', content: [
    { type: 'image', attrs: { asset: A, alt: '<script>alert(1)</script>', caption: '<b>cap</b>', width: 6, height: 4 } },
    { type: 'image', attrs: { asset: 'javascript:alert(1)', alt: 'x', src: 'https://evil.invalid/a.png' } }] });
  const renderedImages = rendered.querySelectorAll('img');
  assert.equal(renderedImages.length, 1);
  assert.equal(renderedImages[0].getAttribute('src'), '/api/assets/' + A);
  assert.equal(renderedImages[0].alt, '<script>alert(1)</script>');
  assert.equal(rendered.querySelector('script,b'), null);
  assert.equal(rendered.querySelectorAll('figcaption')[0].textContent, '<b>cap</b>');
  assert.match(rendered.textContent, /Invalid image reference/);
  assert.ok(!rendered.innerHTML.includes('evil.invalid'));
  console.log('editor image tests passed');
})().catch(error => { console.error(error); process.exit(1); });
