// Execute the actual pure client helpers, not copies of their implementation.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const source = fs.readFileSync(path.join(__dirname, '../mn/static/app.js'), 'utf8');
const context = vm.createContext({ console });
const between = (start, end) => source.slice(source.indexOf(start), source.indexOf(end, source.indexOf(start)));
vm.runInContext(between('const snap =', '// Other tabs') + '\n' + between('function todoMerge(', '// Re-render'), context);
vm.runInContext(`
const item = (id, due_date = null, extra = {}) => ({ id, title: id, body: '', due_date, ...extra });
const ordered = [item('undated1'), item('later', '2026-11-10'), item('tie1', '2026-10-28'),
  item('overdue', '2026-10-01', { in_progress: true }), item('tie2', '2026-10-28'), item('undated2')];
console.assert = (value, message) => { if (!value) throw new Error(message); };
console.assert(urgencyOrder(ordered).map(t => t.id).join() === 'overdue,tie1,tie2,later,undated1,undated2', 'urgency and stable manual ties');
console.assert(ordered[0].id === 'undated1', 'sorting does not mutate saved positions');
startTodo(ordered, 2);
console.assert(urgencyOrder(ordered).map(t => t.id).join() === 'overdue,tie2,tie1,later,undated1,undated2', 'Start stays within deadline tie');
startTodo(ordered, ordered.findIndex(t => t.id === 'undated1'));
console.assert(urgencyOrder(ordered).slice(-2).map(t => t.id).join() === 'undated2,undated1', 'Start bottom of default group');
const restored = [item('snoozed', '2026-10-28', { snoozed_until: Date.now() / 1000 + 100 }), item('urgent', '2026-10-01')];
startTodo(restored, 0);
console.assert(restored[0].snoozed_until === null && urgencyOrder(restored)[0].id === 'urgent', 'Start unsnoozes without overriding urgency');
console.assert(canReorder(ordered.find(t => t.id === 'tie1'), ordered.find(t => t.id === 'tie2')), 'equal dates drag');
console.assert(canReorder(ordered.find(t => t.id === 'undated1'), ordered.find(t => t.id === 'undated2')), 'undated drag');
console.assert(!canReorder(ordered.find(t => t.id === 'later'), ordered.find(t => t.id === 'tie1')), 'cross-bucket drag blocked');
console.assert(!canReorder(item('a', null, { done: true }), item('b')), 'completed drag blocked');
console.assert(!canReorder(item('a', null, { snoozed_until: Date.now() / 1000 + 100 }), item('b')), 'snooze preserved');
const now = new Date(2026, 9, 28, 23, 59);
const cases = [['2026-10-26', 'Overdue 2 days'], ['2026-10-27', 'Overdue 1 day'],
  ['2026-10-28', 'Due today'], ['2026-10-29', 'Due tomorrow'], ['2026-10-30', 'Due in 2 days'],
  ['2026-11-10', 'Due in 13 days'], ['2026-11-11', 'Due 2026-11-11'], [null, '']];
for (const [value, expected] of cases) console.assert(deadlineLabel(value, now) === expected, expected);
console.assert(deadlineLabel('2026-03-09', new Date(2026, 2, 7, 23, 30)) === 'Due in 2 days', 'spring DST');
console.assert(deadlineLabel('2026-11-02', new Date(2026, 9, 31, 23, 30)) === 'Due in 2 days', 'fall DST');
console.assert(deadlineLabel('2028-03-01', new Date(2028, 1, 28)) === 'Due in 2 days', 'leap day');
const base = [item('task', '2026-11-04', { source: 'slack', source_url: 'https://example.slack.com/archives/x' })];
const local = [{ ...base[0], due_date: '2026-11-05' }];
const remote = [{ ...base[0], body: 'Other tab detail', source_requester: 'Someone' }];
const merged = todoMerge(snap(base), snap(local), snap(remote))[0];
console.assert(merged.due_date === '2026-11-05' && merged.body === 'Other tab detail' && merged.source_requester === 'Someone', 'fieldwise concurrent edit and provenance');
console.assert(snap([{ ...base[0], due_date: null }])[0].due_date === null, 'clear snapshot');
console.assert(todoMerge(base, [{ ...base[0], due_date: null }], remote)[0].due_date === null, 'clear survives conflict');
console.assert(todoMerge(base, base, [{ ...remote[0], due_date: '2026-11-06' }])[0].due_date === '2026-11-06', 'remote deadline');
console.assert(todoMerge(base, [], [{ ...remote[0], due_date: '2026-11-06' }]).length === 1, 'remote deadline edit prevents local deletion');
console.assert(todoMerge(base, local, []).length === 1, 'local deadline edit prevents remote deletion');
`, context);
assert.match(source, /class="due-date"/);
assert.match(source, /class="due-clear linkish"/);
assert.match(source, /\.due_date = e\.target\.value \|\| null/);
console.log('PASS client urgency, drag groups, labels/DST, snapshots, concurrent merge, date controls');
