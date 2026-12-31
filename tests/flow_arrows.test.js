// Arrows on the price chart (templates/dashboard.html, _flowSignals): only for a trade whose side
// is known. Run from the project root:   node tests/flow_arrows.test.js
const fs = require('fs');
const path = require('path');
const assert = require('assert');

const HTML = fs.readFileSync(path.join(__dirname, '..', 'templates', 'dashboard.html'), 'utf8').replace(/\r/g, '');
const SRC = HTML.match(/        function _flowSignals\(alerts\) \{[\s\S]*?\n        \}\n/)[0];
const signals = new Function(SRC + '\nreturn _flowSignals;')();

const trade = (side, direction, known, more = {}) => ({ time: 5, side, direction, known, direction_certain: true, strike: 7250, is_0dte: true, ...more });
const dirs = list => signals(list).map(s => s.dir);
assert.deepStrictEqual(dirs([trade('call', 'BUY', true), trade('put', 'SELL', true)]), [1, 1], 'up');
assert.deepStrictEqual(dirs([trade('put', 'BUY', true), trade('call', 'SELL', true)]), [-1, -1], 'down');
assert.deepStrictEqual(signals([trade('put', 'SELL', true, { is_0dte: false })])[0], { time: 5, dir: 1, text: 'NEXT 7250P' });
// 12/31/2026 11:21 PT, saved before `known` was: at the bid, and still a guess
assert.deepStrictEqual(signals([trade('put', 'SELL', undefined), trade('put', 'SELL', undefined, { strike: 7245 })]), []);
assert.deepStrictEqual(signals([trade('put', 'SELL', false), trade('put', null, true)]), []);
assert(/_arrowsOn = \{ flow: true, burst: false \}/.test(HTML), 'bursts are estimates: off until switched on');
console.log('flow arrows: ok');
