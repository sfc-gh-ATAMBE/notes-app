// Focus-centred graph: category grouping, people bubble, recentre on click (pure layout + DOM-free checks).
const assert = require('assert');
const view = require('../mn/static/graphview.js');

const node = (ref, kind, title, extra = {}) => ({ ref, kind, title, archived: false, ...extra });
const people = Array.from({ length: 9 }, (_, i) => node('person:p' + i, 'person', 'Person ' + i));
const data = {
  nodes: [node('workstream:w', 'workstream', 'Variance'), node('resource:r', 'resource', 'PRD'),
          node('page:d', 'page', 'Plan doc'), node('meeting:m', 'meeting', 'Sync'), ...people],
  edges: [{ source_ref: 'resource:r', target_ref: 'workstream:w', relation: 'supports' },
          { source_ref: 'page:d', target_ref: 'workstream:w', relation: 'assigned_to' },
          { source_ref: 'meeting:m', target_ref: 'workstream:w', relation: 'assigned_to' },
          { source_ref: 'meeting:m', target_ref: 'workstream:w', relation: 'suggested_assignment' },
          { source_ref: 'meeting:m', target_ref: 'person:p0', relation: 'participant', decision: 'rejected' },
          ...people.map(p => ({ source_ref: p.ref, target_ref: 'workstream:w', relation: 'contributes' }))],
};

const near = view.neighbours(data, 'workstream:w');
assert.strictEqual(near.length, 12, 'deduplicated neighbours');
assert.deepStrictEqual(near.find(n => n.node.ref === 'meeting:m').relations.sort(), ['assigned_to', 'suggested_assignment']);
const groups = view.grouped(near);
assert.deepStrictEqual(groups.map(g => g.category.key), ['resources', 'people', 'meetings'], 'resources and people first');
assert.deepStrictEqual(groups[0].items.map(i => i.node.ref).sort(), ['page:d', 'resource:r'], 'documents count as resources');

const overview = view.layoutOverview(groups);
const bubbles = overview.placed.filter(p => p.type === 'bubble');
assert.deepStrictEqual(bubbles.map(b => b.group.category.key), ['people'], 'people collapse into one bubble');
assert.strictEqual(overview.placed.filter(p => p.type === 'node').length, 3, 'small categories show nodes directly');

const expanded = view.layoutExpanded(groups[1]);
assert.strictEqual(expanded.placed.length, 9, 'zoomed bubble shows every person');
assert.ok(expanded.placed.every(p => Number.isFinite(p.x) && Number.isFinite(p.y)));

assert.deepStrictEqual(view.neighbours(data, 'person:p0').map(n => n.node.ref), ['workstream:w'], 'rejected links are not drawn');
console.log('graph view: all passed');
