// The Big Picture page (templates/big_picture.html): area names, which areas show, which labels
// fit, the hover text; and the whole script parses. The server side is tests/test_big_picture.py.
// Run from the project root:   node tests/big_picture.test.js
const fs = require('fs');
const path = require('path');
const assert = require('assert');

const HTML = fs.readFileSync(path.join(__dirname, '..', 'templates', 'big_picture.html'), 'utf8').replace(/\r/g, '');
const script = HTML.match(/<script>\n([\s\S]*?)<\/script>/)[1];
new Function(script);                                    // parses
const SRC = script.match(/\/\/ ── AREAS START[^\n]*\n([\s\S]*?)\/\/ ── AREAS END ──/)[1];
const { areaName, areaFill, shownAreas, areaAt, fitLabels, areaText } =
    new Function(SRC + '\nreturn { areaName, areaFill, shownAreas, areaAt, fitLabels, areaText };')();

const area = (low, high, group, days_year, prices = []) => ({ low, high, group, days_year, days_60: 3, prices });
const kept = area(7198.16, 7206.16, 'kept', 9), strong = area(6938.5, 6946.5, 'below, 10+ days', 13), light = area(6809.5, 6817.5, 'below, 6-8 days', 8);
const all = [kept, strong, light];

assert.strictEqual(areaName(kept), '7198–7206');
assert.strictEqual(areaName(strong), '6939–6946');       // halves go inward
assert.strictEqual(areaName(light), '6810–6817');

assert.deepStrictEqual(shownAreas(all, false, false), []);
assert.deepStrictEqual(shownAreas(all, true, false), all);
assert.deepStrictEqual(shownAreas(all, true, true), [kept, strong]);   // a kept one stays, whatever its days
assert.strictEqual(new Set(all.map(a => areaFill(a, false))).size, 3);
for (const a of all) assert.notStrictEqual(areaFill(a, true), areaFill(a, false));

assert.strictEqual(areaAt(all, 6940), strong);
assert.strictEqual(areaAt(all, 6946.5), strong);
assert.strictEqual(areaAt(all, 7000), null);

// labels: kept first, then most days; none closer than the gap, none off the chart
const L = (y, days, k = false) => ({ y, days, kept: k });
assert.deepStrictEqual(fitLabels([L(100, 14), L(108, 9, true), L(120, 5), L(130, 12), L(-3, 20), L(500, 20)], 14, 0, 400).map(i => i.y), [108, 130]);
assert.deepStrictEqual(fitLabels([L(100, 14), L(114, 3)], 14, 0, 400).map(i => i.y), [100, 114]);

const p = (day, kind, price) => ({ day, kind, price });
const text = areaText(area(7414.91, 7422.91, 'kept', 14, [p('2026-06-25', 'high', 7417.5), p('2026-12-01', 'high', 7417.42), p('2026-12-29', 'high', 7418.03), p('2026-12-28', 'close', 7418.97)]), 2);
assert.strictEqual(text, '7415–7423  (kept)\n14 days in the past year, 3 in the last 60 sessions\nHighs  12/29/26 7418.0, 12/1/26 7417.4, +1 earlier\nCloses 12/28/26 7419.0');
console.log('big picture: ok');
