// The SPX chart's Saty indicators (page side): templates/dashboard.html's SATY block. The
// formulas against a second, plain version of each; colours, dots, arrows, levels and boxes.
// The server side is tests/test_saty.py.
// Run from the project root:   node tests/saty.test.js
const fs = require('fs');
const path = require('path');
const assert = require('assert');

const HTML = fs.readFileSync(path.join(__dirname, '..', 'templates', 'dashboard.html'), 'utf8').replace(/\r/g, '');
const SRC = HTML.match(/\/\/ ── SATY START[^\n]*\n([\s\S]*?)\/\/ ── on the chart ──/)[1];
const { SATY, satyCalc, satyCandle, volumeStack, stackBadges, satyLevels, atrBadges, satyClock, satyDays, ATR_MODES, SatyRibbon, SatyAtr, PaneBadges } =
    new Function(SRC + '\nreturn { SATY, satyCalc, satyCandle, volumeStack, stackBadges, satyLevels, atrBadges, satyClock, satyDays, ATR_MODES, SatyRibbon, SatyAtr, PaneBadges };')();
const near = (a, b, what) => assert(Math.abs(a - b) < 1e-9, `${what}: ${a} vs ${b}`);

// ── 400 made-up bars with quiet and wild stretches ──
let seed = 7;
const rnd = () => (seed = (seed * 16807) % 2147483647) / 2147483647 - 0.5;
const bars = [];
for (let i = 0, p = 7000; i < 400; i++) {
    const open = p, wild = Math.floor(i / 40) % 2 ? 12 : 2;
    p += rnd() * wild + Math.sin(i / 25);
    bars.push({ time: 1000 + 60 * i, open, high: Math.max(open, p) + Math.abs(rnd()) * wild / 2, low: Math.min(open, p) - Math.abs(rnd()) * wild / 2, close: p });
}
const rows = satyCalc(bars);

// ── the averages, ATR, oscillator and compression, worked out the long way at one bar ──
const mean = a => a.reduce((x, y) => x + y, 0) / a.length;
function slow(vals, n, k) {                       // the average after the last of vals
    let v = mean(vals.slice(0, n));
    for (const x of vals.slice(n)) v = v * (1 - k) + x * k;
    return v;
}
const closes = bars.map(b => b.close);
const TR = bars.map((b, i) => (i ? Math.max(b.high, closes[i - 1]) - Math.min(b.low, closes[i - 1]) : b.high - b.low));
const at = i => ({ e21: slow(closes.slice(0, i + 1), 21, 2 / 22), atr: slow(TR.slice(0, i + 1), 14, 1 / 14) });
const rawOsc = i => { const { e21, atr } = at(i); return (closes[i] - e21) / (3 * atr) * 100; };
for (const i of [200, 257, 399]) {
    for (const n of [8, 13, 21, 34, 48, 200]) near(rows[i][`e${n}`], slow(closes.slice(0, i + 1), n, 2 / (n + 1)), `EMA ${n} at ${i}`);
    near(rows[i].osc, slow(Array.from({ length: i - 19 }, (_, k) => rawOsc(20 + k)), 3, 0.5), `oscillator at ${i}`);
}
const gapAt = i => { const w = closes.slice(i - 20, i + 1), m = mean(w); return [Math.sqrt(mean(w.map(x => (x - m) ** 2))), at(i).atr]; };
let squeezed = 0;
for (let i = 21; i < 400; i++) {
    const [s, a] = gapAt(i), [s0, a0] = gapAt(i - 1), widening = 2 * s0 - 2 * a0 <= 2 * s - 2 * a && 2 * s > 1.854 * a;
    assert.strictEqual(rows[i].comp, !widening && s <= a, `compression at ${i}`);
    squeezed += rows[i].comp;
}
assert(squeezed > 20 && squeezed < 370, `both states seen (${squeezed})`);
assert.strictEqual(rows[198].e200, null);          // nothing drawn before 200 bars are in
assert(rows[199].e200 != null);
assert.strictEqual(rows[20].osc, null);

// ── arrows where 13 crosses 48, dots where the oscillator comes back inside ±61.8 / ±100 ──
let arrows = 0, dots = 0;
for (let i = 60; i < 400; i++) {
    const up = r => r.e13 >= r.e48, a = up(rows[i]) === up(rows[i - 1]) ? 0 : up(rows[i]) ? 1 : -1;
    assert.strictEqual(rows[i].arrow, a); arrows += !!a;
    const p = rows[i - 1].osc, o = rows[i].osc;
    const d = [61.8, 100].some(z => p >= z && o < z) ? p + 30 : [61.8, 100].some(z => p <= -z && o > -z) ? p - 30 : null;
    assert.strictEqual(rows[i].dot, d); dots += d != null;
}
assert(arrows > 1 && dots > 3, `${arrows} arrows, ${dots} dots`);

// ── a candle past the close repeats the row before it and moves nothing after it ──
const late = { ...bars[300], time: bars[300].time + 30, high: 9999, low: 1, close: 5000, after: true };
const withLate = satyCalc([...bars.slice(0, 301), late, ...bars.slice(301)]);
assert.deepStrictEqual(withLate[301], { ...rows[300], time: late.time, arrow: 0, dot: null });
assert.deepStrictEqual(withLate.slice(302), rows.slice(301));
assert.strictEqual(satyCalc([{ ...late }])[0].time, late.time);     // first bar of all: no crash
assert.deepStrictEqual(satyCalc([]), []);

// ── candle colours ──
const col = (open, close, r) => satyCandle({ open, close }, r).color, calm = { e48: 100, comp: false }, tight = { e48: 100, comp: true };
assert.deepStrictEqual([col(101, 102, calm), col(98, 99, calm), col(103, 102, calm), col(99, 98, calm), col(101, 101, calm)],
                       [SATY.green, SATY.orange, SATY.blue, SATY.red, SATY.gray]);
assert.deepStrictEqual([col(101, 102, tight), col(99, 98, tight)], [SATY.light, SATY.gray]);
assert.deepStrictEqual(satyCandle({ open: 1, close: 2 }, { e48: null }), {});       // too few bars: the chart's own colours

// ── Volume Stack: shares by the close's place in the range, the bigger side first ──
assert.deepStrictEqual(volumeStack({ high: 110, low: 100, close: 107.5, volume: 1000 }), { buy: 750, sell: 250 });
assert.deepStrictEqual(volumeStack({ high: 100, low: 100, close: 100, volume: 10 }), { buy: 5, sell: 5 });
const texts = b => b.map(r => r.map(x => x.text));
assert.deepStrictEqual(texts(stackBadges({ buy: 700, sell: 300 })), [['70.0%', '30.0%']]);
assert.deepStrictEqual(texts(stackBadges({ buy: 300, sell: 700 })), [['70.0%', '30.0%']]);
assert.notStrictEqual(stackBadges({ buy: 700, sell: 300 })[0][0].bg, stackBadges({ buy: 300, sell: 700 })[0][0].bg);
assert.deepStrictEqual(stackBadges({ buy: 0, sell: 0 }), []);

// ── ATR levels and their box (12/29/2026: previous close 7418.97, ATR 113.4438) ──
const D = { close: 7418.97, atr: 113.4438, high: 7418.03, low: 7376.74 };
const lv = Object.fromEntries(satyLevels(D).map(([n, p]) => [n, +p.toFixed(2)]));
assert.strictEqual(Object.keys(lv).length, 13);
assert.deepStrictEqual([lv['PREV CLOSE'], lv['+23.6%'], lv['−23.6%'], lv['+61.8%'], lv['−100%']], [7418.97, 7445.74, 7392.2, 7489.08, 7305.53]);
const up = { e8: 10, e21: 9, e34: 8 }, box = atrBadges(D, 11, up);
assert.deepStrictEqual(texts(box).flat(), ['ATR LEVELS · trend up', 'Day range 41.29 is 36.4% of ATR 113.44',
                                           'Calls > 7445.74 | +1 ATR 7532.41', 'Puts < 7392.20 | −1 ATR 7305.53']);
assert(/mixed/.test(atrBadges(D, 9.5, up)[0][0].text) && /down/.test(atrBadges(D, 7, { e8: 8, e21: 9, e34: 10 })[0][0].text));
assert.deepStrictEqual(atrBadges({ high: 1, low: 0 }, 1, up), []);                  // no previous day known
assert.deepStrictEqual(Object.keys(ATR_MODES).map(m => atrBadges(D, 11, up, m)[1][0].text.split(' range')[0]),
                       ['Day', 'Multiday', 'Swing', 'Position', 'Long-term']);
const ext = Object.fromEntries(satyLevels(D, true).map(([n, p]) => [n, p]));
assert.strictEqual(Object.keys(ext).length, 13 + 18);
for (const [n, f] of [['123.6', 1.236], ['138.2', 1.382], ['150', 1.5], ['161.8', 1.618], ['178.6', 1.786], ['200', 2], ['223.6', 2.236], ['261.8', 2.618], ['300', 3]]) {
    near(ext[`+${n}%`], D.close + f * D.atr, `+${n}%`); near(ext[`−${n}%`], D.close - f * D.atr, `−${n}%`);
}

// ── days: ET, each with its mode's previous close and the running period's range ──
const t0 = Date.UTC(2026, 11, 28, 20, 59) / 1000, t1 = Date.UTC(2026, 11, 29, 14, 30) / 1000;    // 15:59, then 9:30
assert.deepStrictEqual(satyClock(t0), { day: '2026-12-28', time: '15:59' });
assert.deepStrictEqual(satyClock(Date.UTC(2026, 6, 1, 13, 30) / 1000), { day: '2026-07-01', time: '09:30' });   // summer
const days = satyDays([{ time: t0, high: 5, low: 4 }, { time: t0 + 60, high: 6, low: 5 }, { time: t1, high: 9, low: 8 }],
                      { '2026-12-29': { D: { close: 7, atr: 2 }, W: { close: 3, atr: 6, high: 6, low: 4 }, end: '16:00' } }, 'D');
assert.deepStrictEqual(days, [{ day: '2026-12-28', from: t0, to: t0 + 60, close: undefined, atr: undefined, high: 6, low: 4 },
                              { day: '2026-12-29', from: t1, to: t1, close: 7, atr: 2, high: 9, low: 8 }]);
const week = satyDays([{ time: t1, high: 9, low: 8 }, { time: t1 + 60, high: 8, low: 2 }],
                      { '2026-12-29': { W: { close: 3, atr: 6, high: 6, low: 4 }, end: '16:00' } }, 'W');
assert.deepStrictEqual(week, [{ day: '2026-12-29', from: t1, to: t1 + 60, close: 3, atr: 6, high: 9, low: 2 }]);

// ── drawing, into a stub chart ──
function draw(prim) {
    const log = [], ctx = new Proxy({}, { get: (o, k) => (k === 'measureText' ? t => ({ width: 6 * t.length }) : k in o ? o[k] : (...a) => log.push([k, ...a, o.fillStyle, o.strokeStyle])),
                                          set: (o, k, v) => { o[k] = v; return true; } });
    prim.attached({ series: { priceToCoordinate: p => 7100 - p }, requestUpdate() {}, chart: { timeScale: () => ({
        getVisibleRange: () => ({ from: bars[250].time, to: bars[399].time }), options: () => ({ barSpacing: 4 }),
        timeToCoordinate: t => (t - bars[250].time) / 15 }) } });
    prim.paneViews()[0].renderer().draw({ useMediaCoordinateSpace: cb => cb({ context: ctx, mediaSize: { width: 600, height: 400 } }) });
    return log;
}
const ribbon = new SatyRibbon();
ribbon.setRows(rows, bars);
const drawn = draw(ribbon), seen = rows.slice(249).filter(r => r.arrow).length;
const triangles = drawn.filter(c => c[0] === 'fill' && c[1] === SATY.white).length;
assert.strictEqual(triangles, seen, 'one arrow per cross in view');
assert(drawn.filter(c => c[0] === 'fill').length > seen && drawn.some(c => c[0] === 'stroke'), 'clouds and lines');
ribbon.setRows([], []);
assert.deepStrictEqual(draw(ribbon), []);           // off
const atr = new SatyAtr();
atr.setDays([{ from: bars[250].time, to: bars[399].time, close: 7000, atr: 50 }]);
assert.strictEqual(draw(atr).filter(c => c[0] === 'stroke').length, 13);
atr.setDays([{ from: bars[250].time, to: bars[399].time, close: 7000, atr: 50 }], true);
assert.strictEqual(draw(atr).filter(c => c[0] === 'stroke').length, 1 + 12 + 15);   // 6700 to 7100 in view: up to +200%, down to −300%
const badges = new PaneBadges('T', 100);
badges.set([[{ text: 'ab', bg: 'x' }]]);
assert.deepStrictEqual(draw(badges).filter(c => c[0] === 'fillRect').map(c => c.slice(1, 5)), [[480, 2, 20, 14]]);   // its right edge 100 px in

console.log('saty: ok');
