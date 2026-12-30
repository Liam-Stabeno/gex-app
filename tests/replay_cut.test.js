// The replay clock's cut (templates/dashboard.html, REPLAY CUT block): what each layer of a past
// day held at one minute. Nothing from after that minute may be in it, and nothing known by then
// may be missing.
// Run from the project root:   node tests/replay_cut.test.js
const fs = require('fs');
const path = require('path');
const assert = require('assert');

// REPLAY_PAGE: another copy of the page to test (one being worked on)
const HTML = fs.readFileSync(process.env.REPLAY_PAGE || path.join(__dirname, '..', 'templates', 'dashboard.html'), 'utf8').replace(/\r/g, '');
const SRC = HTML.match(/\/\/ ── REPLAY CUT START[^\n]*\n([\s\S]*?)\/\/ ── REPLAY CUT END ──/)[1];
const { closedBy, seenBy, heatmapBy, gammaLevelsBy } = new Function(SRC + '\nreturn { closedBy, seenBy, heatmapBy, gammaLevelsBy };')();

const OPEN = 1798468200, MIN = 60;                // 9:30:00 ET, 12/28/2026
const at = m => OPEN + m * MIN;                   // the clock, m minutes after the open

// ── candles: only finished minutes ──
const bars = Array.from({ length: 390 }, (_, i) => ({ time: at(i), close: 7400 + i }));
assert.deepStrictEqual(closedBy(bars, at(1)).map(b => b.time), [at(0)], 'at 9:31 the 9:30 candle has closed, no other');
assert.strictEqual(closedBy(bars, at(1) - 1).length, 0, 'a second earlier it is still running');
for (const m of [1, 2, 60, 389, 390]) {
    const got = closedBy(bars, at(m));
    assert.strictEqual(got.length, m);
    assert(got.every(b => b.time + MIN <= at(m)), `a candle from after minute ${m}`);
}
assert.strictEqual(closedBy(bars, null), bars, 'no clock: the whole day');

// ── rows stamped when they were saved ──
const rows = [5, 65, 125, 125, 300].map(s => ({ time: OPEN + s })).concat({ strike: 1 });   // the last has no time
assert.deepStrictEqual(seenBy(rows, OPEN + 125).map(r => r.time - OPEN), [5, 65, 125, 125]);
assert.deepStrictEqual(seenBy(rows, OPEN + 4), []);
assert.strictEqual(seenBy(rows, null), rows);

// ── the heatmap: snapshots and strikes so far. Price starts at 7400 and ends at 7500, so the
//    strikes over 7650 were out of reach (250 pts) until it got there ──
const strikes = [];
for (let k = 7150; k <= 7750; k += 5) strikes.push(k);
const times = Array.from({ length: 101 }, (_, i) => at(i) + 40), spots = times.map((_, i) => 7400 + i);
const cols = f => times.map((_, c) => strikes.map(k => f(k, c)));
const heat = { times, spots, strikes, rebuilt: times.map((_, i) => i < 10), rebuilt_until: times[9], red: [{ key: 'x:2026-12-31' }],
               all: cols((k, c) => k * 1000 + c), odte: cols((k, c) => -k - c), week: cols(() => 1), full: [], 'x:2026-12-31': cols(k => k) };
for (const m of [1, 11, 50, 101]) {
    const h = heatmapBy(heat, at(m)), n = m;     // minute m has the snapshots of minutes 0 .. m-1
    assert.strictEqual(h.times.length, n);
    assert(h.times.every(t => t <= at(m)), 'a snapshot from later');
    assert.deepStrictEqual(h.spots, spots.slice(0, n));
    assert.deepStrictEqual(h.rebuilt, heat.rebuilt.slice(0, n));
    assert.strictEqual(h.strikes[0], 7150);
    assert.strictEqual(h.strikes.at(-1), Math.floor((7400 + n - 1 + 250) / 5) * 5, 'strikes in reach by then');
    for (const mode of ['all', 'odte', 'week', 'x:2026-12-31']) {
        assert.strictEqual(h[mode].length, n, mode);
        for (const c of [0, n - 1]) assert.deepStrictEqual(h[mode][c], h.strikes.map(k => heat[mode][c][strikes.indexOf(k)]), `${mode}, column ${c}`);
    }
    assert.deepStrictEqual(h.full, [], 'a view the day lacks stays empty');
    assert.strictEqual(h.red, heat.red);
}
const before = heatmapBy(heat, at(0) + 39);      // before the first snapshot
assert.deepStrictEqual([before.times, before.strikes, before.all], [[], [], []]);
assert.strictEqual(heatmapBy(heat, null), heat);
// Full borrows the day's first full-chain reading for the columns before it: not until it came
const far = { ...heat, full: cols(k => k), full_from: at(2) + 16 };
assert.strictEqual(heatmapBy(far, at(2)).full.length, 0);
assert.strictEqual(heatmapBy(far, at(2)).all.length, 2);
assert.strictEqual(heatmapBy(far, at(3)).full.length, 3);
assert.strictEqual(heat.times.length, 101, 'the day itself is left whole');
assert.strictEqual(heat.all[0].length, strikes.length);
const gap = heatmapBy({ ...heat, spots: spots.map((s, i) => (i ? s : null)) }, at(3));   // a snapshot without a price
assert.strictEqual(gap.strikes[0], 7155, 'the missing price is not read as 0');

// ── gamma levels: the latest snapshot's, and the trail up to it ──
const lv = k => (k ? { strike: k, gex: 1, dist: 2 } : null);
const steps = [1, 2, 3].map(m => ({ time: at(m) - 20, support: lv(7300 + m), resistance: lv(m === 2 ? 0 : 7500), trapdoor: null,
                                    squeeze: lv(7600), air_pockets: [[7400, 7410 + m]], brakes: { pct: m } }));
const L = gammaLevelsBy(steps, at(2));
assert.deepStrictEqual([L.brakes.pct, L.support.strike, L.resistance, L.air_pockets], [2, 7302, null, [[7400, 7412]]]);
assert.deepStrictEqual(L.history, [
    { time: at(1) - 20, support: 7301, resistance: 7500, trapdoor: null, squeeze: 7600 },
    { time: at(2) - 20, support: 7302, resistance: null, trapdoor: null, squeeze: 7600 }]);
assert.strictEqual(gammaLevelsBy(steps, at(0)), null);
assert.strictEqual(gammaLevelsBy([], null), null);
assert.strictEqual(gammaLevelsBy(steps, null).history.length, 3);

console.log('replay cut: all checks passed');
