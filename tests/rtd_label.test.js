// The thinkorswim label by the page's title: templates/dashboard.html's RTD LABEL block.
// It says LIVE only while quotes are changing, and names the source the live GEX runs on.
// Run from the project root:   node tests/rtd_label.test.js
const fs = require('fs');
const path = require('path');
const assert = require('assert');

const HTML = fs.readFileSync(path.join(__dirname, '..', 'templates', 'dashboard.html'), 'utf8');
const SRC = HTML.match(/\/\/ ── RTD LABEL START[^\n]*\n([\s\S]*?)\/\/ ── RTD LABEL END ──/)[1];
const rtdLabel = new Function(SRC + '\nreturn rtdLabel;')();

const GREEN = '#00ff88', ORANGE = '#ff8800';
const live = { registered: true, enabled: true, connected: true, live: true, trading: true, quote_count: 364,
               last_change: Date.UTC(2026, 11, 23, 14, 26) / 1000, source: 'schwab' };
const of = change => rtdLabel({ ...live, ...change });

assert.strictEqual(of({}).link, 'TOS RTD: LIVE (backup) · 364 symbols');
assert.strictEqual(of({}).quotes, 'GEX quotes: Schwab, live');

// 12/23: connected, frozen since 9:26
const frozen = of({ live: false });
assert.ok(!frozen.link.includes('LIVE') && frozen.link.includes('since 9:26 AM ET') && frozen.linkColor === ORANGE, frozen.link);
assert.strictEqual(frozen.quotesColor, GREEN, 'Schwab still feeds the GEX');

assert.ok(of({ source: 'tos' }).quotes.includes('thinkorswim'));
assert.ok(of({ live: false, source: null }).quotes.includes('none live'));
assert.ok(of({ live: false, last_change: null }).link.includes('no quotes yet'));
const closed = of({ live: false, trading: false, source: null });
assert.ok(closed.link.includes('options closed') && closed.quotes === '');
assert.ok(of({ connected: false, live: false }).link.includes('not connected'));
assert.ok(of({ enabled: false }).link.endsWith('off'));
assert.ok(of({ registered: false }).link.includes('not detected'));
console.log('rtd_label.test.js: all passed');
