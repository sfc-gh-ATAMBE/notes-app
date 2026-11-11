// Presentation slides split at top-level headings; leading content is the title slide.
const assert = require('assert');
const slides = require('../mn/static/slides.js');
const p = text => ({ type: 'paragraph', content: [{ type: 'text', text }] });
const h = text => ({ type: 'heading', attrs: { level: 2 }, content: [{ type: 'text', text }] });
const body = { type: 'doc', content: [p('Q3 review'), h('Pipeline'), p('a'), p('b'), h('Risks'), { type: 'bulletList', content: [] }, p('')] };
const out = slides.split(body);
assert.strictEqual(out.length, 3);
assert.deepStrictEqual(out.map(s => s.content.length), [1, 3, 3]);
assert.strictEqual(slides.split({ type: 'doc', content: [p('')] }).length, 0, 'empty doc has no slides');
console.log('slides: all passed');
