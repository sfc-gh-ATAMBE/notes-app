// Exercise actual transcript helpers in an offline DOM; no running application.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { JSDOM } = require('jsdom');
const source = fs.readFileSync(path.join(__dirname, '../mn/static/app.js'), 'utf8');
const begin = source.indexOf('const speakerLabel =');
const end = source.indexOf('// Live transcript while recording:', begin);
assert.ok(begin > 0 && end > begin);
const dom = new JSDOM('<main></main>', { runScripts: 'outside-only' });
dom.window.eval('const esc = (value) => String(value).replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;").replace(/"/g,"&quot;"); const fmtTs = String;\n' + source.slice(begin, end) + '\nwindow.render = segHtml; window.label = speakerLabel;');
const cases = [
  { speaker: 'Alice', audio_channel: 'mic', label: 'Microphone (identity unknown)' },
  { speaker: 'Alice', audio_channel: 'system', label: 'System audio (identity unknown)' },
  { speaker: 'Guest', audio_channel: 'platform', speaker_provenance: 'platform_display_name', label: 'Guest' },
  { speaker: 'Alex', audio_channel: 'platform', speaker_provenance: 'platform_display_name', label: 'Alex' },
  { speaker: 'Alex', audio_channel: 'platform', speaker_provenance: 'platform_display_name', label: 'Alex' },
  { speaker: 'Unknown', audio_channel: 'platform', label: 'Unknown' },
  { speaker: 'Others', label: 'System audio (identity unknown)' },
];
for (const item of cases) {
  assert.equal(dom.window.label(item), item.label);
  dom.window.document.querySelector('main').innerHTML = dom.window.render({ ...item, start_s: 1, text: '<script>bad()</script>' });
  assert.equal(dom.window.document.querySelector('.spk').textContent, item.label + ':');
  assert.equal(dom.window.document.querySelector('script'), null);
  if (item.speaker_provenance) assert.match(dom.window.document.querySelector('.spk').title, /unverified/);
}
assert.match(source, /Speaker evidence \/ provider access/);
assert.match(source, /esc\(m.transcript_import_status/);
dom.window.close();
console.log('PASS capture channels vs identity; guests/duplicate/unknown labels; platform provenance and escaping');
