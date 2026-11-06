// Real bundled editor + minimal bridge integration, entirely synthetic.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { JSDOM } = require('jsdom');
const root = path.join(__dirname, '..');
const dom = new JSDOM('<main id="view"><div id="editor"></div></main>', { url: 'http://localhost:8787/#/p/A', runScripts: 'outside-only', pretendToBeVisual: true });
const win = dom.window; win.structuredClone = structuredClone;
win.eval(fs.readFileSync(path.join(root, 'mn/static/editor.js'), 'utf8'));
win.eval(fs.readFileSync(path.join(root, 'mn/static/workspace.js'), 'utf8') + '\nwindow.setChatOwner = controller => { workspaceUI.chatEditor = { ref: "page:A", controller }; };');
const body = win.MNEditor.fromMarkdown('Saved selection');
let metadataFlight = null, fail = false, finishCount = 0;
win.api = async () => metadataFlight ? await metadataFlight : { ref: 'page:A', revision: controller.session.remote.revision, content_hash: 'b'.repeat(64) };
const controller = win.MNEditor.mount(win.document.getElementById('editor'), { key: 'page:A', document: { revision: 0, title: 'A', body }, autosave: false,
  save: async (sent, revision) => { if (fail) throw new Error('synthetic save failure'); return { ...sent, revision: revision + 1 }; },
  onFinish: async () => { finishCount++; } });
win.bridgeController = controller;
win.setChatOwner(controller);
(async () => {
  controller.editor.commands.setTextSelection({ from: 1, to: 6 });
  controller.session.edit({ title: 'saved new title' });
  let changed = 0; const originalSet = controller.editor.commands.setContent;
  controller.editor.commands.setContent = () => { changed++; throw new Error('must never overwrite'); };
  const target = await win.MNWorkspaceChat.target('page:A', 'A').prepare();
  assert.equal(target.revision, 1); assert.equal(target.editor_generation, 1); assert.equal(target.selection, 'Saved');
  assert.equal(finishCount, 1); assert.equal(changed, 0);
  console.log('ok finish flush pins acknowledged revision, generation, selection without setContent');
  fail = true; controller.session.edit({ title: 'unsaved title' });
  await assert.rejects(win.MNWorkspaceChat.target('page:A', 'A').prepare(), /Save or resolve/);
  assert.equal(controller.session.document.title, 'unsaved title'); assert.equal(controller.session.dirty, true); assert.equal(changed, 0);
  console.log('ok save error keeps human draft and blocks authoritative target');
  fail = false; await controller.session.finish();
  let release; metadataFlight = new Promise(resolve => { release = resolve; });
  const flight = win.MNWorkspaceChat.target('page:A', 'A').prepare();
  for (let index = 0; index < 20; index++) await Promise.resolve();
  controller.session.edit({ title: 'typing during hash read' }); release({ ref: 'page:A', revision: 2, content_hash: 'c'.repeat(64) });
  await assert.rejects(flight, /Editor changed/); assert.equal(controller.session.document.title, 'typing during hash read');
  console.log('ok hash-read typing race rejects stale generation');
  metadataFlight = null; await controller.session.finish();
  controller.editor.commands.setContent = originalSet;
  controller.destroy();
  await assert.rejects(win.MNWorkspaceChat.target('page:A', 'A').prepare(), /Save or resolve/);
  console.log('ok disposed editor cannot submit a saved target');
  win.close(); console.log('4 chat editor bridge tests passed');
})().catch(error => { console.error(error); win.close(); process.exitCode = 1; });
