// Real bundled Tiptap tests, with local stub search only; no server or network.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { JSDOM } = require('jsdom');
const dom = new JSDOM('<main></main>', { url: 'http://127.0.0.1:8787/', runScripts: 'outside-only', pretendToBeVisual: true });
const window = dom.window; window.structuredClone = structuredClone;
window.eval(fs.readFileSync(path.join(__dirname, '../mn/static/editor.js'), 'utf8'));
const api = window.MNEditor;
const body = href => ({ type: 'doc', content: [{ type: 'paragraph', content: [{ type: 'text', text: 'Target', marks: [{ type: 'link', attrs: { href } }] }] }] });
const flush = async () => { for (let count = 0; count < 30; count++) await Promise.resolve(); };
(async () => {
  for (const href of ['#/ref/page:one', '#/ref/meeting:one', '#/ref/document:one:12345678-1234-1234-1234-123456789012', '#/ref/note:one:1', '#/ref/slack:C123:123.456', '#/ref/transcript:one:live']) assert.equal(api.safeUrl(href), true, href);
  for (const href of ['#/p/one', '/relative', '//evil.com', '#/ref/page:one?x=1', '#/ref/page:one%2F', '#/ref/page:one\n', '#/ref/slack:C123:123x456', '#/ref/transcript:one:zoom_native', 'mn:page:one']) assert.equal(api.safeUrl(href), false, href);
  for (const kind of ['resource', 'client', 'concept', 'person', 'workstream']) {
    const ref = `#/ref/${kind}:canonical`;
    assert.equal(api.internalRef(ref), `${kind}:canonical`);
    assert.equal(api.safeUrl(ref), true);
    assert.equal(api.fromMarkdown(api.toMarkdown(body(ref))).content[0].content[0].marks[0].attrs.href, ref);
    assert.equal(api.render(body(ref)).querySelector('a').hasAttribute('target'), false);
  }
  assert.equal(api.internalRef('#/ref/page:one\n'), null);
  const href = '#/ref/page:one';
  const roundTrip = api.fromMarkdown(api.toMarkdown(body(href)));
  assert.equal(roundTrip.content[0].content[0].marks[0].attrs.href, href);
  const rendered = api.render(body(href));
  assert.equal(rendered.querySelector('a').getAttribute('href'), href);
  assert.equal(rendered.querySelector('a').hasAttribute('target'), false);
  assert.equal(api.render(body('https://example.org')).querySelector('a').target, '_blank');
  let calls = [], reject = false;
  const host = window.document.createElement('section'); window.document.body.append(host);
  const controller = api.mount(host, { key: 'page:picker', document: { revision: 0, body: body(href) },
    save: async (sent, revision) => ({ ...sent, revision: revision + 1 }),
    searchRefs: async query => { calls.push(query); if (reject) throw new Error('offline'); return [{ href, title: '<script>Title</script>', kind: 'page', deliverable: true, availability: 'available', archived: true }]; } });
  assert.equal(host.querySelector('.ProseMirror a').hasAttribute('target'), false);
  const click = new window.MouseEvent('click', { bubbles: true, cancelable: true, ctrlKey: true });
  host.querySelector('.ProseMirror a').dispatchEvent(click);
  assert.equal(window.location.hash, href);
  assert.equal(click.defaultPrevented, true);
  controller.editor.commands.setTextSelection({ from: 1, to: 7 });
  const open = host.querySelector('[aria-label="Insert internal link"]'); open.click(); await flush();
  const picker = host.querySelector('[aria-label="Internal link picker"]');
  assert.match(picker.textContent, /Deliverable/);
  assert.ok(picker); assert.equal(picker.querySelector('script'), null); assert.equal(calls[0], '');
  [...picker.querySelectorAll('button')].find(button => button.textContent.includes('archived')).click();
  assert.equal(host.querySelector('[aria-label="Internal link picker"]'), null);
  assert.ok(controller.editor.getJSON().content[0].content[0].marks.some(mark => mark.attrs?.href === href));
  reject = true; open.click(); await flush();
  assert.match(host.querySelector('[aria-label="Internal link picker"] [role="status"]').textContent, /Search failed/);
  reject = false;
  const input = host.querySelector('input[type="search"]'); input.value = 'Title'; input.dispatchEvent(new window.Event('input')); await flush();
  assert.equal(calls.at(-1), 'Title');
  input.dispatchEvent(new window.KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
  assert.equal(host.querySelector('[aria-label="Internal link picker"]'), null);
  assert.equal(window.document.activeElement, open);
  await controller.session.save(); controller.destroy();
  for (const kind of ['resource', 'client', 'concept', 'person', 'workstream']) {
    const target = '#/ref/' + kind + ':canonical';
    const pickerHost = window.document.createElement('section'); window.document.body.append(pickerHost);
    const pickerController = api.mount(pickerHost, { key: 'page:picker-' + kind, document: { revision: 0, body: body(href) },
      save: async (sent, revision) => ({ ...sent, revision: revision + 1 }),
      searchRefs: async () => [{ href: target, title: 'Named ' + kind, kind, availability: 'metadata_only' }] });
    pickerController.editor.commands.setTextSelection({ from: 1, to: 7 });
    pickerHost.querySelector('[aria-label="Insert internal link"]').click(); await flush();
    [...pickerHost.querySelectorAll('[aria-label="Internal link picker"] button')].find(button => button.textContent.includes('Named ' + kind)).click();
    assert.ok(JSON.stringify(pickerController.editor.getJSON()).includes(target));
    await pickerController.session.save(); pickerController.destroy(); pickerHost.remove();
  }
  window.eval(fs.readFileSync(path.join(__dirname, '../mn/static/workspace.js'), 'utf8'));
  window.api = async () => ({ links: [{ target: { title: '<script>Missing</script>', href: '#/ref/page:gone', availability: 'missing' } }],
    backlinks: [{ source: { title: 'Renamed source', href: '#/ref/page:source', availability: 'available', archived: true } }] });
  const panel = window.document.createElement('section'); window.document.body.append(panel);
  await window.referencePanel(panel, 'page:one'); await flush();
  assert.match(panel.textContent, /Missing.*missing/); assert.match(panel.textContent, /Renamed source.*archived/);
  assert.equal(panel.querySelector('script'), null); assert.equal(panel.querySelectorAll('a').length, 2);
  window.api = async () => { throw new Error('offline'); };
  [...panel.querySelectorAll('button')].find(button => button.textContent === 'Refresh links').click(); await flush();
  assert.match(panel.textContent, /Could not load links/);
  window.api = async () => ({ links: [], backlinks: [] }); panel.querySelector('button').click(); await flush();
  assert.match(panel.textContent, /None/);
  window.location.hash = '#/ref/page:gone'; window.view = window.document.createElement('main');
  window.api = async () => ({ resource: { title: 'Missing page', availability: 'missing', navigation_url: null } });
  await window.openContextRef('page:gone'); assert.match(window.view.textContent, /Unavailable reference/);
  let routes = 0; window.route = () => { routes++; };
  for (const kind of ['resource', 'client', 'concept', 'person', 'workstream', 'todo']) {
    window.location.hash = '#/ref/' + kind + ':canonical';
    window.api = async () => ({ resource: { title: 'Named target', kind, ref: kind + ':canonical', availability: 'metadata_only' } });
    await window.openContextRef(kind + ':canonical');
    assert.equal(window.location.hash, '#/' + ({ workstream: 'w', todo: 'task' }[kind] || kind) + '/canonical');
  }
  assert.equal(routes, 6);
  console.log('PASS internal URI parity, Markdown/render/editor navigation, picker selection, escaping, errors, retry, Escape, backlink panels and missing references');
  window.close();
})().catch(error => { console.error(error); window.close(); process.exitCode = 1; });
