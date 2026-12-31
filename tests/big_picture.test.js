// The Big Picture page (templates/big_picture.html): area names, which areas show, which labels
// fit, the hover text; the candle sizes and ranges; and the whole script parses. The server side is tests/test_big_picture.py.
// Run from the project root:   node tests/big_picture.test.js
const fs = require('fs');
const path = require('path');
const assert = require('assert');

const HTML = fs.readFileSync(path.join(__dirname, '..', 'templates', 'big_picture.html'), 'utf8').replace(/\r/g, '');
const script = HTML.match(/<script>\n([\s\S]*?)<\/script>/)[1];
new Function(script);                                    // parses
const SRC = script.match(/\/\/ ── AREAS START[^\n]*\n([\s\S]*?)\/\/ ── AREAS END ──/)[1];
const NAMES = 'areaName, areaFill, labelSize, weight, strengthText, withToday, topAreas, shownAreas, areaAt, fitLabels, areaText';
const { areaName, areaFill, labelSize, weight, strengthText, withToday, topAreas, shownAreas, areaAt, fitLabels, areaText } = new Function(SRC + `\nreturn { ${NAMES} };`)();

// n landings, h hours inside (none in a list from before hours were measured)
const area = (low, high, n, hours) => ({ low, high, days_60: 3, ...(hours == null ? {} : { hours, hours_60: 1.25 }),
                                         prices: Array.isArray(n) ? n : Array.from({ length: n }, () => ({})) });
const long = area(6849, 6852, 9, 13), full = area(6938.5, 6941.5, 11, 5), light = area(7198.5, 7201.5, 7, 1);
const all = [long, full, light];

assert.strictEqual(areaName(long), '6849–6852');
assert.strictEqual(areaName(full), '6939–6941');         // halves go inward

// by time or by landings: brighter and a bigger label for the stronger one
const alpha = by => a => +areaFill(weight(a, all, by)).match(/([\d.]+)\)$/)[1];
assert.deepStrictEqual(all.map(a => +weight(a, all, 'time').toFixed(3)), [1, 0.333, 0]);
assert.deepStrictEqual(all.map(a => weight(a, all, 'landings')), [0.5, 1, 0]);
assert.deepStrictEqual(all.map(alpha('time')), [0.98, 0.25, 0.08]);
assert.deepStrictEqual(all.map(a => labelSize(weight(a, all, 'time'))), [14, 11, 10]);
assert.deepStrictEqual(all.map(a => strengthText(a, 'time')), ['13.0h', '5.0h', '1.0h']);
assert.deepStrictEqual(all.map(a => strengthText(a, 'landings')), ['×9', '×11', '×7']);
const old = [area(1, 9, 5), area(20, 28, 15)];           // an older list has no hours: landings either way
assert.deepStrictEqual(old.map(a => weight(a, old, 'time')), [0, 1]);
assert.strictEqual(strengthText(old[1], 'time'), '×15');
assert.strictEqual(weight(long, [long], 'time'), 1);     // one area, or all alike: no divide by zero

// weakest first, so the strongest is drawn last; the top 15 by the measure in use
assert.deepStrictEqual(shownAreas(all, false, false, 'time'), []);
assert.deepStrictEqual(shownAreas(all, true, false, 'time'), [light, full, long]);
assert.deepStrictEqual(shownAreas(all, true, false, 'landings'), [light, long, full]);
const many = Array.from({ length: 20 }, (_, i) => area(i * 10, i * 10 + 3, 20 - i, i));
assert.deepStrictEqual(shownAreas(many, true, true, 'time').map(a => a.hours), Array.from({ length: 15 }, (_, i) => i + 5));
assert.deepStrictEqual([...topAreas(many, 'landings')].map(a => a.prices.length), Array.from({ length: 15 }, (_, i) => 20 - i));

assert.strictEqual(areaAt(all, 6850), long);
assert.strictEqual(areaAt(all, 6941.5), full);
assert.strictEqual(areaAt(all, 6943), null);
assert.strictEqual(areaAt(all, 6943, 2), full);          // zoomed out: the nearest within reach
assert.strictEqual(areaAt([area(10, 13, 1), area(14, 17, 1)], 13.8, 5).low, 14);
assert.strictEqual(areaAt([], 5, 5), null);

// labels: strongest first; none closer than the gap, none off the chart
const L = (y, rank) => ({ y, rank });
assert.deepStrictEqual(fitLabels([L(100, 9), L(108, 14), L(120, 5), L(130, 12), L(-3, 20), L(500, 20)], 14, 0, 400).map(i => i.y), [108, 130]);
assert.deepStrictEqual(fitLabels([L(100, 14), L(114, 3)], 14, 0, 400).map(i => i.y), [100, 114]);

const p = (day, kind, price) => ({ day, kind, price });
const list = [p('2026-06-25', 'high', 7417.5), p('2026-12-01', 'high', 7417.42), p('2026-12-29', 'high', 7418.03), p('2026-12-28', 'close', 7418.97)];
const rows = 'Highs  12/29/26 7418.0, 12/1/26 7417.4, +1 earlier\nCloses 12/28/26 7419.0';
assert.strictEqual(areaText(area(7417.25, 7420.25, list, 8.7), 2), '7417.25 to 7420.25\nPrice spent 8.7 hours here, 1.3 of them in the last 60 sessions\n4 landings on 4 days, 3 of those days in the last 60 sessions\n' + rows);
assert.strictEqual(areaText(area(7417.25, 7420.25, list), 2), '7417.25 to 7420.25\n4 landings on 4 days, 3 of those days in the last 60 sessions\n' + rows);

// today so far joins the saved list, which stays as it is
const before = JSON.stringify(all), live = { day: '2026-12-30', hours: [0, 0.5, 0], landed: [[1, 'high', 6940.2], [1, 'open', 6939]] };
const now2 = withToday(all, live);
assert.deepStrictEqual(now2.map(a => [a.hours, a.hours_60, a.prices.length, a.days_60]), [[13, 1.25, 9, 3], [5.5, 1.75, 13, 4], [1, 1.25, 7, 3]]);
assert.deepStrictEqual(now2[1].prices.at(-1), { day: '2026-12-30', kind: 'open', price: 6939 });
assert.strictEqual(JSON.stringify(all), before);
assert.ok(areaText(now2[1]).includes('1.8 of them in the last 60 sessions, 30 minutes today\n') && !areaText(now2[0]).includes('today'));
assert.strictEqual(withToday(all, null), all);           // before the open, or a list with today in it
assert.strictEqual(withToday(all, { ...live, hours: [1] }), all);        // another list's numbers
assert.deepStrictEqual(withToday(old, { ...live, hours: [1, 1], landed: [] }).map(a => a.hours), [undefined, undefined]);

// ── candle sizes: added up from 15-minute ones, counted from the 9:30 open ──
const FR = script.match(/\/\/ ── FRAMES START[^\n]*\n([\s\S]*?)\/\/ ── FRAMES END ──/)[1];
const { frameBars, rangeStart, priceTime, dayOf, mergeToday } = new Function(FR + '\nreturn { frameBars, rangeStart, priceTime, dayOf, mergeToday };')();
const T0 = 1000000, session = (day, first, n) => [day, first, Array.from({ length: n }, (_, i) => [i, 100 + i, 102 + i, 99 + i, 101 + i])];
const whole = session('2026-12-28', T0, 26), half = session('2026-12-24', T0 - 400000, 14);
assert.deepStrictEqual(frameBars([whole], 15).length, 26);
assert.deepStrictEqual(frameBars([whole], 30).length, 13);
assert.deepStrictEqual(frameBars([whole], 60).map(b => (b[0] - T0) / 60), [0, 60, 120, 180, 240, 300, 360]);
assert.deepStrictEqual(frameBars([whole], 240), [[T0, 100, 117, 99, 116, '2026-12-28'], [T0 + 14400, 116, 127, 115, 126, '2026-12-28']]);
assert.deepStrictEqual(frameBars([half], 240).length, 1);
for (const min of [15, 30, 60, 240]) {                      // the same day whatever the candle
    const b = frameBars([half, whole], min).filter(x => dayOf(x) === '2026-12-28');
    assert.deepStrictEqual([b[0][1], Math.max(...b.map(x => x[2])), Math.min(...b.map(x => x[3])), b.at(-1)[4]], [100, 127, 99, 126]);
}
assert.deepStrictEqual(frameBars([[...whole.slice(0, 2), whole[2].filter(s => s[0] !== 0 && s[0] !== 5)]], 60)[0], [T0, 101, 105, 100, 104, '2026-12-28']);   // a hole: the hour still starts on time

// ranges count sessions, not candles
const two = frameBars([half, whole], 60);                    // 4 + 7 candles
assert.deepStrictEqual([1, 2, 5, 0].map(n => rangeStart(two, n)), [4, 0, 0, 0]);
const days = [['2026-12-22', 1, 1, 1, 1], ['2026-12-23', 1, 1, 1, 1], ['2026-12-24', 1, 1, 1, 1]];
assert.deepStrictEqual([1, 2, 3, 9, 0].map(n => rangeStart(days, n)), [2, 1, 0, 0, 0]);

// an area's price sits on the candle that made it
const hours = [[1, 10, 12, 8, 11], [2, 11, 15, 10, 14], [3, 14, 14.5, 7, 9]];
assert.deepStrictEqual(['open', 'high', 'low', 'close'].map(k => priceTime(hours, k)), [1, 2, 3, 3]);
assert.strictEqual(priceTime(undefined, 'high'), null);

// ── live updates: the last candle changes in place, new ones follow, none is lost ──
const shown = [['2026-12-28', 1, 1, 1, 1], ['2026-12-29', 2, 2, 2, 2]], now = ['2026-12-29', 2, 3, 2, 3];
let [merged, news] = mergeToday(shown, [now]);
assert.deepStrictEqual([merged.length, merged[1], news], [2, now, [now]]);
assert.deepStrictEqual([shown.length, shown[1][4]], [2, 2]);                    // the list handed in is untouched
assert.deepStrictEqual(mergeToday(shown, []), [shown, []]);                    // before the open
const early = frameBars([half, session('2026-12-28', T0, 5)], 60), later = frameBars([session('2026-12-28', T0, 26)], 60);
[merged, news] = mergeToday(early, later);                                   // hours missed while the window was hidden
assert.deepStrictEqual(merged, frameBars([half, whole], 60));
assert.deepStrictEqual(news.length, 6);

// ── wicks that stopped at old prices ──
const WK = script.match(/\/\/ ── WICKS START[^\n]*\n([\s\S]*?)\/\/ ── WICKS END ──/)[1];
const { wicksOf, oldPrices, wickTips, countIn, wickText } = new Function('mdy', WK + '\nreturn { wicksOf, oldPrices, wickTips, countIn, wickText };')(d => `${+d.slice(5, 7)}/${+d.slice(8, 10)}/${d.slice(2, 4)}`);
assert.deepStrictEqual(wicksOf([0, 7417.5, 7421.9, 7414.9, 7414.9]), [['high', 7421.9]]);           // 12/28 15:30: 4.4 of 7 points
assert.deepStrictEqual(wicksOf([0, 100, 104, 96, 100]), [['high', 104], ['low', 96]]);
assert.deepStrictEqual(wicksOf([0, 100, 101.4, 100, 100]), []);                                      // under 1.5 points
assert.deepStrictEqual(wicksOf([0, 100, 112, 100, 108]), []);                                        // 4 of 12: a third of the candle
const dailyBars = [['2026-06-25', 7400, 7417.5, 7390, 7410], ['2026-11-09', 7422.2, 7500, 7422.2, 7480], ['2026-12-03', 7410, 7421.8, 7380, 7400], ['2026-12-28', 7395, 7422.6, 7379.1, 7419]];
const met = oldPrices(dailyBars, 3, 7421.9);
assert.deepStrictEqual(met.map(p => [p.day, p.kind]), [['2026-12-03', 'high'], ['2026-11-09', 'open'], ['2026-11-09', 'low']]);   // never the day's own
assert.deepStrictEqual(oldPrices(dailyBars, 0, 7417.5), []);
assert.strictEqual(oldPrices(Array.from({ length: 400 }, () => ['2026-01-01', 1, 9, 5, 7]), 400, 1).length, 320);                  // 320 sessions back
assert.strictEqual(wickText('high', 7421.9, met, 2), 'Wick up to 7421.90, stopped at 3 old prices\n12/3/26 high 7421.80\n11/9/26 open 7422.20\n+1 earlier');
const tips = wickTips([['d1', 0, [[0, 100, 104, 96, 100], [1, 100, 101, 100, 101]]], ['d2', 0, [[0, 100, 103, 100, 100.5]]]]);
assert.deepStrictEqual(tips, [96, 103, 104]);
assert.deepStrictEqual([countIn(tips, 103, 104), countIn(tips, 96, 103), countIn(tips, 97, 102), countIn([], 1, 2)], [2, 2, 0, 0]);
// areas by wicks; before the candles are here, by landings
const wicked = [{ ...long, wicks: 12, wicks_since: '2026-01-26' }, { ...light, wicks: 30, wicks_since: '2026-01-26' }];
assert.deepStrictEqual(wicked.map(a => [strengthText(a, 'wicks'), weight(a, wicked, 'wicks')]), [['12w', 0], ['30w', 1]]);
assert.strictEqual(strengthText(long, 'wicks'), '×9');
console.log('big picture: ok');

// ── the 200-day average ──
const AV = script.match(/\/\/ ── AVERAGE START[^\n]*\n([\s\S]*?)\/\/ ── AVERAGE END ──/)[1];
const { dayAverage, averageText } = new Function(AV + '\nreturn { dayAverage, averageText };')();
const closes = [10, 20, 30, 50, 90].map((c, i) => [`d${i}`, 0, 0, 0, c]);
assert.deepStrictEqual([...dayAverage(closes, 3)], [['d2', 20], ['d3', 100 / 3], ['d4', 170 / 3]]);     // none before the third day
assert.strictEqual(dayAverage(closes.slice(0, 2), 3).size, 0);
const long200 = Array.from({ length: 900 }, (_, i) => [`x${i}`, 0, 0, 0, 1000 + 137 * Math.sin(i) + i]), av = dayAverage(long200, 200);
for (const i of [199, 200, 511, 899]) assert(Math.abs(av.get(`x${i}`) - long200.slice(i - 199, i + 1).reduce((a, b) => a + b[4], 0) / 200) < 1e-6);
assert.strictEqual(averageText(7242.46, 7404.12), '200-DAY 7404.12 · SPX 161.7 below');
assert.strictEqual(averageText(7404.12, 7404.12), '200-DAY 7404.12 · SPX 0.0 above');
console.log('200-day average: ok');
