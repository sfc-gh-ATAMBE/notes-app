// Real bundled Tiptap + synthetic DOM clipboard; no server or network.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { JSDOM } = require('jsdom');
const root = path.join(__dirname, '..');
const dom = new JSDOM('<main></main>', { url: 'http://127.0.0.1/', runScripts: 'outside-only', pretendToBeVisual: true });
const window = dom.window;
window.structuredClone = structuredClone;
window.eval(fs.readFileSync(path.join(root, 'mn/static/editor.js'), 'utf8'));
const api = window.MNEditor;
const clean = value => JSON.parse(JSON.stringify(value));
const walk = node => [node, ...(node.content || []).flatMap(walk)];
const fixtures = [];
let serial = 0;
const create = (meeting = false) => {
  const element = window.document.createElement('div'); window.document.body.append(element);
  return api.mount(element, { key: 'clipboard-' + serial++, document: { body: api.empty(), revision: 0 }, autosave: false,
    storage: window.localStorage, meeting, clock: () => 500000, timingContext: () => ({ recording: false }),
    save: async (sent, revision) => ({ ...sent, revision: revision + 1 }) });
};
const paste = (editor, html, text) => {
  const event = new window.Event('paste', { bubbles: true, cancelable: true });
  event.clipboardData = { getData: type => type === 'text/html' ? html : text };
  editor.view.dom.dispatchEvent(event);
  assert.ok(event.defaultPrevented);
  return clean(editor.getJSON());
};
(async () => {
  // Toolbar output must match the real backend contract, including Tiptap's null type.
  const controller = create();
  const editor = controller.editor;
  editor.commands.insertContent({ type: 'text', text: 'Number one' });
  editor.commands.toggleOrderedList();
  assert.deepEqual(clean(editor.getJSON().content[0].attrs), { start: 1, type: null });
  fixtures.push(clean(editor.getJSON()));
  await controller.session.save();
  assert.equal(controller.session.dirty, false);
  const saved = clean(controller.session.document.body);
  editor.commands.setContent(saved);
  assert.deepEqual(clean(editor.getJSON()), saved);
  assert.equal(api.render(saved).querySelector('ol').start, 1);
  for (const type of ['1', 'a', 'A', 'i', 'I']) {
    editor.commands.setTextSelection(3);
    assert.ok(editor.commands.updateAttributes('orderedList', { start: 7, type }));
    const value = clean(editor.getJSON()); fixtures.push(value);
    assert.equal(api.render(value).querySelector('ol').getAttribute('type'), type);
  }
  const forged = clean(saved); forged.content[0].attrs = { start: 'bad', type: 'evil onclick=x' };
  assert.equal(api.render(forged).querySelector('ol').start, 1);
  assert.equal(api.render(forged).querySelector('ol').getAttribute('type'), null);

  // Same-app HTML with nested lists, deliberate paragraphs and safe inline marks.
  const source = { type: 'doc', content: [{ type: 'bulletList', content: [
    { type: 'listItem', content: [{ type: 'paragraph', content: [{ type: 'text', text: 'First', marks: [{ type: 'bold' }, { type: 'italic' }, { type: 'underline' }] }] },
      { type: 'paragraph', content: [{ type: 'text', text: 'Intentional second paragraph' }] },
      { type: 'orderedList', attrs: { start: 3, type: 'a' }, content: [{ type: 'listItem', content: [{ type: 'paragraph', content: [{ type: 'text', text: 'Nested link', marks: [{ type: 'link', attrs: { href: 'https://example.org' } }] }] }] }] }] },
    { type: 'listItem', content: [{ type: 'paragraph', content: [{ type: 'text', text: 'Second' }] }] },
  ] }] };
  editor.commands.setContent(source);
  const sourceJSON = clean(editor.getJSON());
  editor.commands.selectAll();
  const copied = editor.view.serializeForClipboard(editor.state.selection.content());
  assert.match(copied.dom.innerHTML, /data-pm-slice/);
  editor.commands.setContent(api.empty());
  const pasted = paste(editor, copied.dom.innerHTML, copied.text); fixtures.push(pasted);
  assert.deepEqual(pasted, sourceJSON);
  assert.equal(walk(pasted.content[0]).filter(node => node.type === 'paragraph' && !node.content).length, 0);

  const timed = create(true);
  const forgedHTML = '<ul data-type="taskList"><li data-type="taskItem" data-checked="true"><label><input type="checkbox" checked></label><div><p data-block-id="00000000-0000-0000-0000-000000000001" data-timing="forged" data-provenance="forged">Checklist</p><ul><li><p>Nested</p></li></ul></div></li></ul>';
  const timedBody = paste(timed.editor, forgedHTML, '- [x] Checklist'); fixtures.push(timedBody);
  assert.equal(timedBody.content[0].type, 'taskList');
  assert.equal(timedBody.content[0].content[0].attrs.checked, true);
  for (const node of walk(timedBody).filter(node => node.type === 'paragraph')) {
    assert.notEqual(node.attrs.blockId, '00000000-0000-0000-0000-000000000001');
    assert.deepEqual(node.attrs.timing, node.content ? { kind: 'authored', authoredAt: 500 } : null);
    assert.equal(node.attrs.provenance, null);
  }
  timed.destroy();

  const malicious = '<script>evil()</script><style>bad</style><iframe src="https://evil.invalid"></iframe><svg onload="evil()"><text>bad</text></svg><p id="copied" class="bad" style="color:red" onclick="evil()" data-block-id="forged"><strong onmouseover="evil()">Safe</strong><a href="javascript:evil()">unsafe</a><a href="https://example.org" target="_self" rel="opener" onclick="evil()">link</a><img src="https://evil.invalid" onerror="evil()"></p><ol start="7bad" type="evil"><li>Number</li></ol>';
  editor.commands.setContent(api.empty());
  const sanitized = paste(editor, malicious, 'fallback'); fixtures.push(sanitized);
  assert.equal(editor.getText().includes('evil()'), false);
  assert.equal(editor.view.dom.querySelector('script,style,iframe,svg,img,[onclick],[onmouseover]'), null);
  assert.equal(JSON.stringify(sanitized).includes('forged'), false);
  assert.equal(walk(sanitized).filter(node => node.type === 'text').flatMap(node => node.marks || []).filter(mark => mark.type === 'link').length, 1);
  assert.deepEqual(sanitized.content[1].attrs, { start: 1, type: null });
  for (const href of ['javascript:evil()', 'data:text/html,evil', 'file:///etc/passwd', '//evil.invalid', 'https://user:pass@host/', 'https://host/\n', 'mailto://host/path']) {
    assert.equal(api.safeUrl(href), false, href);
  }
  assert.ok(api.safeUrl('#/ref/page:synthetic'));
  const generic = api.clipboardHTML('<h2>Heading</h2><blockquote><p><code>literal</code><br>line</p></blockquote><pre><code>&lt;script&gt;\r\n- literal</code></pre><p></p><p>After blank</p>');
  fixtures.push({ type: 'doc', content: clean(generic) });
  assert.deepEqual(clean(generic.map(node => node.type)), ['heading', 'blockquote', 'codeBlock', 'paragraph', 'paragraph']);
  assert.equal(generic[2].content[0].text, '<script>\n- literal');
  assert.equal(api.clipboardHTML('<blockquote>'.repeat(40) + '<p>deep</p>' + '</blockquote>'.repeat(40)), null);

  const plaintext = '- First\r\n\r\n- Second\r\n  4. Nested\r\n  5. More\r\n- [x] Done\r\n- [ ] Pending\r\n\r\nParagraph\r\ncontinued\r\n\r\n\r\nAfter deliberate blank';
  editor.commands.setContent(api.empty());
  const plainBody = paste(editor, '', plaintext); fixtures.push(plainBody);
  assert.deepEqual(plainBody.content.map(node => node.type), ['bulletList', 'taskList', 'paragraph', 'paragraph', 'paragraph']);
  assert.equal(plainBody.content[0].content.length, 2);
  assert.equal(plainBody.content[0].content[1].content[1].attrs.start, 4);
  assert.deepEqual(plainBody.content[1].content.map(node => node.attrs.checked), [true, false]);
  assert.equal(plainBody.content[3].content, undefined);
  editor.commands.setContent(api.empty());
  const bullets = paste(editor, '', '\u2022 First\n\u2022 Second');
  assert.equal(bullets.content[0].type, 'bulletList');
  editor.commands.setContent(api.empty());
  const numbered = paste(editor, '', '7) Seven\r8) Eight'); fixtures.push(numbered);
  assert.equal(numbered.content[0].attrs.start, 7);
  editor.commands.setContent(api.empty()); editor.commands.setCodeBlock();
  const code = paste(editor, '<ul><li>Not used</li></ul>', '- literal\r\n1. literal\r\n[x] literal\r\n<script>literal</script>'); fixtures.push(code);
  assert.equal(code.content.filter(node => node.type === 'codeBlock').length, 1); assert.equal(code.content[0].type, 'codeBlock');
  assert.equal(code.content[0].content[0].text, '- literal\n1. literal\n[x] literal\n<script>literal</script>');
  assert.equal(editor.view.dom.querySelector('script'), null);
  for (const attrs of ['onclick="evil()" style="bad"', 'data-pm-slice="2 2 [\"paragraph\",{\"blockId\":\"forged\"}]"']) {
    const value = clean(api.clipboardHTML('<p ' + attrs + '>Safe</p>'));
    assert.deepEqual(value, [{ type: 'paragraph', content: [{ type: 'text', text: 'Safe' }] }]);
  }
  assert.deepEqual(clean(api.clipboardHTML('<constructor>bad</constructor><p>Kept</p>')), [{ type: 'paragraph', content: [{ type: 'text', text: 'Kept' }] }]);
  const beforeOversized = clean(editor.getJSON());
  paste(editor, '', 'x'.repeat(200001));
  assert.deepEqual(clean(editor.getJSON()), beforeOversized);
  assert.throws(() => api.clipboardText(Array.from({ length: 16 }, (_, index) => ' '.repeat(index * 2) + '- deep').join('\n')));
  editor.commands.setContent(api.empty());
  paste(editor, '<p></p><p>One</p><p></p><p>Two</p>', 'One\nTwo');
  assert.equal(editor.getJSON().content.filter(node => node.type === 'paragraph' && !node.content).length, 2);
  editor.commands.setContent(api.empty());
  paste(editor, '<ul><li>One</li><li>Two</li></ul>', 'One\n\nTwo');
  assert.equal(walk(editor.getJSON().content[0]).filter(node => node.type === 'paragraph' && !node.content).length, 0);
  editor.commands.setContent({ type: 'doc', content: [{ type: 'bulletList', content: [
    { type: 'listItem', content: [{ type: 'paragraph', content: [{ type: 'text', text: 'Existing' }] }] },
  ] }] });
  editor.commands.setTextSelection(11);
  const inList = paste(editor, '<ul><li><p>Added one</p></li><li><p>Added two</p></li></ul>', 'Added one\n\nAdded two');
  fixtures.push(inList);
  assert.equal(walk(inList.content[0]).filter(node => node.type === 'paragraph' && !node.content).length, 0);
  assert.match(editor.getText(), /Added one/); assert.match(editor.getText(), /Added two/);
  controller.destroy(); window.close();
  if (process.argv.includes('--documents')) console.log(JSON.stringify(fixtures));
  else console.log('PASS real Tiptap list attrs/save/reload; same-app/nested/CRLF/checklist/paragraph/code/security clipboard fixtures');
})().catch(error => { console.error(error); window.close(); process.exitCode = 1; });
