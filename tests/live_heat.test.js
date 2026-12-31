// The heatmap's streamed columns (page side): templates/dashboard.html's LIVE HEAT block,
// drawn into a stub chart. Each live push is its minute's column after the poll's snapshots;
// the poll wins the minutes it records; a stale stream leaves the poll in charge.
// The server side is tests/test_live_heat.py.
// Run from the project root:   node tests/live_heat.test.js
const fs = require('fs');
const path = require('path');
const assert = require('assert');

const HTML = fs.readFileSync(path.join(__dirname, '..', 'templates', 'dashboard.html'), 'utf8');
const SRC = HTML.match(/\/\/ ── LIVE HEAT START[^\n]*\n([\s\S]*?)\/\/ ── LIVE HEAT END ──/)[1];
global.MEDAL_COLORS = ['#ffd700', '#c9ccd6', '#cd7f32'];
global._lastGexData = {};
const { GammaZones, zoneStyle, zoneSize, ZONE_LOW, ZONE_TOP, liveHeatAdd, liveHeatCols } =
    new Function(SRC + '\nreturn { GammaZones, zoneStyle, zoneSize, ZONE_LOW, ZONE_TOP, liveHeatAdd, liveHeatCols };')();

// ── a stub chart: one candle a minute, minute m at x = 100 + 20 m; 5-pt strikes 10 px apart ──
const T0 = 1765200000;                  // a minute boundary
const minute = m => T0 + 60 * m;
const xOf = m => 100 + 20 * m;
const W = 300, H = 1000;
const strikes = [6790, 6795, 6800, 6805, 6810];
const yOf = k => Math.round((7000 - (k + 2.5)) * 2);          // a strike's band top
let candles = [0, 1, 2, 3, 4, 5].map(m => ({ time: minute(m) }));
const chart = { timeScale: () => ({ timeToCoordinate: t => {
    const m = (t - T0) / 60;
    return candles.some(c => c.time === t) ? xOf(m) : null;
} }) };
const series = { priceToCoordinate: p => (7000 - p) * 2, data: () => candles };

function draw(z) {
    const fills = [];
    let style = null;
    const ctx = new Proxy({}, {
        get: (o, k) => k === 'fillRect' ? (x, y, w, h) => fills.push({ style, x, y, w, h })
            : k in o ? o[k] : () => {},
        set: (o, k, v) => { if (k === 'fillStyle') style = v; o[k] = v; return true; },
    });
    z._draw({ useBitmapCoordinateSpace: cb => cb({ context: ctx, bitmapSize: { width: W, height: H },
                                                   horizontalPixelRatio: 1, verticalPixelRatio: 1 }) });
    return fills;
}
const cell = (fills, m, k) => fills.find(f => f.x === xOf(m) && f.y === yOf(k));
const divider = fills => fills.find(f => f.style === 'rgba(0,212,255,0.35)');

// ── the poll: snapshots in minutes 0-2 (0DTE: 6800 is the wall) ──
const U = 1e5;                          // the numbers below are in $100,000 a point
const snap = (odte, later) => ({ odte: odte.map(g => g * U), all: odte.map((g, i) => (g + later[i]) * U), week: odte.map((g, i) => (g + later[i] / 2) * U) });
function poll(n, extra = []) {
    const base = [[0, 100, 1000, -200, 0], [0, 120, 1100, -250, 0], [0, 150, 1200, -300, 50]];
    const cols = [...base, ...extra].slice(0, n).map(o => snap(o, [10, 10, 10, 10, 10]));
    return { times: [10, 70, 130, 190, 250, 340].slice(0, n).map(s => T0 + s), spots: cols.map(() => 6800), strikes,
             odte: cols.map(c => c.odte), all: cols.map(c => c.all), week: cols.map(c => c.week), full: [] };
}
const pushOf = odte => {   // a 'gex' push as the page keeps it: {all, odte} Maps (later expirations +10)
    const o = new Map(Object.entries(odte).map(([k, g]) => [Number(k), g * U]));
    return { odte: o, all: new Map([...o].map(([k, g]) => [k, g + 10 * U])) };
};

// 1. pushes become one column per minute, the newest push in a minute wins
const state = { day: null, cols: [] };
liveHeatAdd(state, T0 + 185, pushOf({ 6795: 160, 6800: 1300, 6805: -300 }), '2026-12-08');
liveHeatAdd(state, T0 + 245, pushOf({ 6795: 170, 6800: 1400, 6805: -320 }), '2026-12-08');
liveHeatAdd(state, T0 + 305, pushOf({ 6795: 180, 6800: 1500, 6805: -350 }), '2026-12-08');
liveHeatAdd(state, T0 + 330, pushOf({ 6795: 190, 6800: 1600, 6805: -380 }), '2026-12-08');
assert.deepStrictEqual(state.cols.map(c => c.t), [T0 + 185, T0 + 245, T0 + 330], 'one column a minute, the latest push');

// 2. drawn after the snapshots: minutes 3-5 are the stream's, not the minute-2 snapshot stretched
const z = new GammaZones(() => 60);
z.attached({ chart, series, requestUpdate: () => {} });
z.setWallStyle('medals');
let data = poll(3);
z.setData(data, 'odte');
const shade = (up, g) => zoneStyle(up, zoneSize(g * U));       // one scale, whatever the day holds
z.setLiveCols(liveHeatCols(state.cols, data.times.at(-1)), true);
let f = draw(z);
const snap2 = cell(f, 2, 6800);
assert.strictEqual(snap2.style, shade(true, 1200));
assert.strictEqual(snap2.w, xOf(3) - xOf(2), 'the last snapshot stops where the stream starts');
assert.strictEqual(cell(f, 3, 6800).style, shade(true, 1300), 'minute 3: the stream');
const now = cell(f, 5, 6800);
assert.strictEqual(now.style, shade(true, 1600), 'the minute in progress: the latest push');
assert.strictEqual(now.x + now.w, W, 'and it runs to the right edge');
assert.strictEqual(cell(f, 5, 6805).style, shade(false, 380));
assert.strictEqual(cell(f, 5, 6810).style, shade(true, 50), 'a strike the stream lacks keeps the snapshot\'s');
assert.ok(divider(f) && divider(f).x === xOf(5), '"now" divider at the latest candle while live');
assert.deepStrictEqual(z.currentTop3().map(w => [w.strike, w.gex / U]), [[6800, 1600], [6805, -380], [6795, 190]],
                       'medals and key strikes read the newest column');

// 3. a new push changes the column at once (no poll)
liveHeatAdd(state, T0 + 340, pushOf({ 6795: 190, 6800: -900, 6805: -380 }), '2026-12-08');
z.setLiveCols(liveHeatCols(state.cols, data.times.at(-1)), true);
f = draw(z);
assert.strictEqual(cell(f, 5, 6800).style, shade(false, 900), 'the wall flipped with the stream');

// 4. other views: All is the push's all; Week is live 0DTE + the snapshot's later expirations
z.setData(data, 'all');
f = draw(z);
assert.strictEqual(cell(f, 5, 6805).style, shade(false, 370), 'All: live 0DTE + later expirations');
z.setData(data, 'week');
f = draw(z);
assert.strictEqual(cell(f, 5, 6805).style, shade(false, 375), 'Week: live 0DTE + the snapshot\'s week part');
z.setData(data, 'odte');

// 5. the poll catches up: it wins the minutes it recorded, the stream keeps the minute in progress
data = poll(5, [[0, 165, 1310, -305, 50], [0, 175, 1405, -325, 50]]);
state.cols = liveHeatCols(state.cols, data.times.at(-1));
assert.deepStrictEqual(state.cols.map(c => c.t), [T0 + 340], 'minutes 3-4 now come from the poll');
z.setData(data, 'odte');
z.setLiveCols(state.cols, true);
f = draw(z);
assert.strictEqual(cell(f, 3, 6800).style, shade(true, 1310), 'minute 3: the recorded snapshot');
assert.strictEqual(cell(f, 5, 6800).style, shade(false, 900), 'minute 5: still the stream');

// 6. the stream stops: no divider, the columns stay until the poll has newer ones, then the poll
z.setLiveCols(state.cols, false);
f = draw(z);
assert.ok(!divider(f), 'no "now" divider once the stream is stale');
assert.strictEqual(cell(f, 5, 6800).style, shade(false, 900), 'the last push is still the newest we have');
data = poll(6, [[0, 165, 1310, -305, 50], [0, 175, 1405, -325, 50], [0, 180, 1450, -330, 50]]);   // minute 5 at :40
state.cols = liveHeatCols(state.cols, data.times.at(-1));
assert.deepStrictEqual(state.cols, [], 'an older push than the poll\'s snapshot: dropped');
z.setData(data, 'odte');
z.setLiveCols(state.cols, false);
f = draw(z);
const back = cell(f, 5, 6800);
assert.strictEqual(back.style, shade(true, 1450), 'the poll\'s snapshot shows now');
assert.strictEqual(back.x + back.w, W);
assert.deepStrictEqual(z.currentTop3()[0], { strike: 6800, gex: 1450 * U });

// 7. a new day starts empty; with no snapshot to sit beside, liveHeatCols keeps everything
liveHeatAdd(state, T0 + 86400, pushOf({ 6800: 1 }), '2026-12-09');
assert.strictEqual(state.day, '2026-12-09');
assert.deepStrictEqual(state.cols.map(c => c.t), [T0 + 86400]);
assert.strictEqual(liveHeatCols(state.cols, null).length, 1);

// 8. the newest push in the same minute as the snapshot, but later, is kept; an earlier one isn't
const c2 = [{ t: T0 + 300 }, { t: T0 + 350 }];
assert.deepStrictEqual(liveHeatCols(c2, T0 + 340).map(c => c.t), [T0 + 350]);
assert.deepStrictEqual(liveHeatCols([{ t: T0 + 330 }], T0 + 340), []);

// ── several days joined ──
// A day rebuilt from open interest has no 'full' view (an empty list): it broke the whole
// heatmap on 12/29/2026, when 12/28 was joined to it.
const joinHeatmaps = new Function(HTML.match(/function joinHeatmaps\(days\) \{[\s\S]*?\n        \}\r?\n/)[0] + 'return joinHeatmaps;')();
const rebuiltDay = { times: [1, 2], spots: [10, 11], strikes: [5, 10], all: [[1, 2], [3, 4]], odte: [[1, 0], [0, 1]],
                     week: [[1, 2], [3, 4]], full: [], rebuilt: [true, true], rebuilt_until: 2, red: [] };
const liveDay = { times: [9], spots: [12], strikes: [10, 15], all: [[7, 8]], odte: [[7, 0]], week: [[7, 8]], full: [[9, 9]],
                  rebuilt_until: null, red: [{ key: 'x:2026-12-31' }], 'x:2026-12-31': [[5, 6]] };
const both = joinHeatmaps([rebuiltDay, liveDay]);
assert.deepStrictEqual(both.strikes, [5, 10, 15]);
assert.deepStrictEqual(both.all, [[1, 2, 0], [3, 4, 0], [0, 7, 8]]);
assert.deepStrictEqual(both.full, [[0, 0, 0], [0, 0, 0], [0, 9, 9]], "a missing view is blank, not an error");
assert.deepStrictEqual(both['x:2026-12-31'], [[0, 0, 0], [0, 0, 0], [0, 5, 6]]);
assert.deepStrictEqual([both.day, both.rebuilt], [[0, 0, 1], [true, true, false]]);

console.log('live_heat.test.js: all passed');

// 7. one scale for every day: a strike looks the same whatever else its day held, and each doubling
// is the same step brighter
const two = { ...poll(2), day: [0, 1] };
two.odte = [[0, 20e6, 30e6, 0, 0], [0, 20e6, 440e6, -2e6, 0]];
z.setData(two, 'odte'); z.setLiveCols([], false);
f = draw(z);
assert.strictEqual(cell(f, 0, 6795).style, cell(f, 1, 6795).style, 'a quiet day and a big one');
assert.notStrictEqual(cell(f, 0, 6800).style, cell(f, 1, 6800).style, 'their biggest strikes don\'t look alike');
assert.strictEqual(cell(f, 1, 6805), undefined, 'under $3M a point: not drawn');
const step = g => zoneSize(2 * g) - zoneSize(g);
assert(Math.abs(step(10e6) - step(100e6)) < 1e-9 && zoneSize(-50e6) === zoneSize(50e6));
assert.deepStrictEqual([zoneSize(ZONE_LOW), zoneSize(0), zoneSize(ZONE_TOP), zoneSize(9e9)], [0, 0, 1, 1]);
// the SHADE switch: each day against its own biggest strike, in even steps
z.setShade('day');
f = draw(z);
assert.strictEqual(cell(f, 0, 6800).style, zoneStyle(true, 1), 'a quiet day\'s biggest is the brightest');
assert.strictEqual(cell(f, 1, 6800).style, zoneStyle(true, 1), 'and so is a big day\'s');
assert.strictEqual(cell(f, 0, 6795).style, zoneStyle(true, 20 / 30));
assert.strictEqual(cell(f, 1, 6795).style, zoneStyle(true, 20 / 440));
z.setShade('all');
f = draw(z);
assert.strictEqual(cell(f, 0, 6795).style, cell(f, 1, 6795).style, 'and back');
console.log('one scale for every day, or one a day: ok');
