// Run with node tests/test_dashboard_time.js; independent of the browser's timezone.
const fs = require('fs'), vm = require('vm'), assert = require('assert');
const source = fs.readFileSync('siteguard/dashboard/static/app.js', 'utf8');
const start = source.indexOf('const kstFormatter =');
const end = source.indexOf('\nasync function get', start);
vm.runInNewContext("const unavailable = '—';\n" + source.slice(start, end) + `
  assert.equal(eventTime('2026-11-30T04:05:06+00:00'), '2026-11-30 13:05:06');
  assert.equal(eventTime('2026-11-30T20:00:00Z'), '2026-12-01 05:00:00');
  assert.equal(eventTime('invalid'), '—');
  assert.equal(eventCategory({kind:'pir_clear'}), 'PIR 센서 감지 안 됨');
  assert.equal(eventCategory({category:'roi2', pir:true}), 'PIR 감지됨 · ROI 2 침범');
  assert.equal(eventCategory({category:'roi3', pir:false}), 'PIR 미감지·촬영 유지 중 · ROI 3 침범');
  assert.equal(eventCategory({category:'system', kind:'cleared', track:{roi:1}}), '장치·상세 기록');
`, {assert});
console.log('KST timestamps and PIR/ROI labels passed');
