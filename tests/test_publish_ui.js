// Step 7 Publish UI: flush first, review, explicit confirm, safe links, unknown state. Offline JSDOM.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { JSDOM } = require('jsdom');
const root = path.join(__dirname, '..');
const source = fs.readFileSync(path.join(root, 'mn/static/publish.js'), 'utf8');
const tick = async () => { for (let i = 0; i < 200; i++) await Promise.resolve(); };
const hostile = '<img src=x onerror=alert(1)>';
let cases = 0;
async function test(name, action) { await action(); cases++; console.log('ok', name); }

function fixture({ review = {}, confirm, finish = true, receipts = [] } = {}) {
  const dom = new JSDOM('<button id="b">Publish</button><div id="p" hidden></div>', { url: 'http://127.0.0.1:8787/', runScripts: 'outside-only' });
  const win = dom.window, doc = win.document; win.eval(source);
  const calls = [], order = [];
  const base = { review_token: 'tok', title: hostile, revision: 4, destination: 'My Drive (private, not shared)', account: null,
    account_note: 'signed-in account', citations: 2, images: 0, image_status: 'none', capability: { text_publishing: 'supported' },
    limitations: ['New Doc only'], text_only_available: false, ...review };
  async function request(url, options = {}) {
    calls.push({ url, ...options }); order.push(url);
    if (url.startsWith('/api/publish/receipts')) return { receipts };
    if (url === '/api/publish/review') return base;
    if (url === '/api/publish/confirm') return confirm ? confirm(options.body) : { state: 'published', revision: 4, url: 'https://docs.google.com/document/d/' + 'A'.repeat(25) + '/edit', images_included: false, text_only: false };
    throw new Error('Unexpected ' + url);
  }
  win.MNPublish.attach({ document: doc, button: doc.getElementById('b'), panel: doc.getElementById('p'), ref: 'page:A',
    finish: async () => { order.push('finish'); return finish; }, request });
  const button = text => [...doc.querySelectorAll('#p button')].find(item => item.textContent === text);
  return { win, doc, calls, order, button, panel: doc.getElementById('p') };
}

(async () => {
  await test('flushes before review and renders review as text', async () => {
    const f = fixture();
    f.doc.getElementById('b').click(); await tick();
    assert.deepEqual(f.order.slice(0, 2), ['finish', '/api/publish/review']);
    assert.ok(f.panel.textContent.includes('Title: ' + hostile));
    assert.equal(f.panel.querySelector('img'), null);
    assert.ok(f.panel.textContent.includes('My Drive (private, not shared)'));
    assert.ok(!f.calls.some(c => c.url === '/api/publish/confirm'));
  });
  await test('unsaved draft blocks review', async () => {
    const f = fixture({ finish: false });
    f.doc.getElementById('b').click(); await tick();
    assert.ok(!f.calls.some(c => c.url === '/api/publish/review'));
    assert.ok(f.panel.textContent.includes('Save or resolve'));
  });
  await test('confirm once with stable idempotency key and safe link', async () => {
    const f = fixture();
    f.doc.getElementById('b').click(); await tick();
    const go = f.button('Confirm publish'); go.click(); go.click(); await tick();
    const confirms = f.calls.filter(c => c.url === '/api/publish/confirm');
    assert.equal(confirms.length, 1);
    assert.match(confirms[0].body.idempotency_key, /^pub-[0-9a-f]{24}$/);
    assert.equal(confirms[0].body.allow_text_only, false);
    const link = f.panel.querySelector('a');
    assert.equal(link.href, 'https://docs.google.com/document/d/' + 'A'.repeat(25) + '/edit');
    assert.equal(link.rel, 'noopener noreferrer');
  });
  await test('blocked images require explicit text-only', async () => {
    const f = fixture({ review: { images: 2, image_status: 'blocked', text_only_available: true } });
    f.doc.getElementById('b').click(); await tick();
    assert.ok(f.panel.textContent.includes('blocked'));
    const go = f.button('Confirm publish'); assert.equal(go.disabled, true);
    const check = f.doc.getElementById('publishTextOnly'); check.checked = true; check.dispatchEvent(new f.win.Event('change'));
    assert.equal(go.disabled, false); go.click(); await tick();
    assert.equal(f.calls.find(c => c.url === '/api/publish/confirm').body.allow_text_only, true);
  });
  await test('unknown state explains and offers no retry; unsafe URLs never linked', async () => {
    const f = fixture({ confirm: () => ({ state: 'unknown', revision: 4, marker: 'mnpub-abc', detail: { reason: hostile }, url: 'javascript:alert(1)' }),
      receipts: [{ state: 'published', revision: 3, url: 'https://evil.example/document/d/xyz', images_included: false }] });
    f.doc.getElementById('b').click(); await tick();
    f.button('Confirm publish').click(); await tick();
    assert.ok(f.panel.textContent.includes('Outcome unknown'));
    assert.ok(f.panel.textContent.includes('mnpub-abc'));
    assert.ok(f.panel.textContent.includes(hostile));
    assert.equal(f.panel.querySelector('img'), null);
    assert.equal(f.panel.querySelectorAll('a').length, 0);
    assert.equal(f.button('Confirm publish'), undefined);
    assert.ok([...f.panel.querySelectorAll('button')].every(b => !/retry/i.test(b.textContent)));
  });
  await test('workspace page wires the Publish button', async () => {
    const ws = fs.readFileSync(path.join(root, 'mn/static/workspace.js'), 'utf8');
    assert.match(ws, /id="pagePublish">Publish to Google Docs<\/button>/);
    assert.match(ws, /MNPublish\.attach\(\{[^}]*finish: \(\) => session\.finish\(\)/);
    const html = fs.readFileSync(path.join(root, 'mn/static/index.html'), 'utf8');
    assert.ok(html.indexOf('/static/publish.js') > html.indexOf('/static/workspace.js'));
  });
  console.log(`${cases} publish UI cases passed`);
})().catch(error => { console.error(error); process.exit(1); });
