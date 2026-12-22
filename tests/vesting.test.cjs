/*
 * Unit tests for stock vesting display, filtering, and dividend projection.
 */
'use strict';

const test = require('node:test');
const assert = require('node:assert');
const path = require('node:path');

const {
  parseDate,
  filterRows,
  netVestShares,
  clampWithholding,
  extractVestsFromCsv,
  extractVestsFromText,
  buildVestRows,
  applyVestingToRows,
  totalUnvestedValue,
  effectiveAnnualSalary,
} = require(path.join(__dirname, '..', 'docs', 'app.js'));

test('netVestShares applies tax withholding and clamps out-of-range percentages', () => {
  assert.strictEqual(netVestShares(100, 22), 78);
  assert.strictEqual(netVestShares(100, 0), 100);
  assert.strictEqual(clampWithholding(-10), 0);
  assert.strictEqual(clampWithholding(95), 60);
  assert.strictEqual(netVestShares(100, 95), 40);
});

test('future vests strictly before ex-date increase future dividend shares without double-counting past vests', () => {
  const today = parseDate('2026-05-01');
  const rows = [
    { eventType: 'dividend', symbol: 'MSFT', exDate: '2026-02-19', date: parseDate('2026-02-19'), when: parseDate('2026-03-12'), amount: 0.83, price: 420, status: 'paid' },
    { eventType: 'dividend', symbol: 'MSFT', exDate: '2026-05-21', date: parseDate('2026-05-21'), when: parseDate('2026-06-11'), amount: 0.83, price: 420, status: 'announced' },
    { eventType: 'dividend', symbol: 'MSFT', exDate: '2026-08-20', date: parseDate('2026-08-20'), when: parseDate('2026-09-10'), amount: 0.83, price: 420, status: 'projected' },
  ];
  const vests = [
    // Already vested on or before today -> already in current brokerage holdings, must not double-count.
    { date: '2026-02-28', symbol: 'MSFT', shares: 50 },
    { date: '2026-05-01', symbol: 'MSFT', shares: 25 },
    // Vests strictly before May 21 ex-date -> adds 78 net shares (100 * 0.78).
    { date: '2026-05-15', symbol: 'MSFT', shares: 100 },
    // Vests ON the Aug 20 ex-date -> does NOT qualify for Aug 20 dividend.
    { date: '2026-08-20', symbol: 'MSFT', shares: 100 },
  ];

  const out = applyVestingToRows(rows, { MSFT: 200 }, vests, {
    today,
    drip: false,
    includeVesting: true,
    withholdingPct: 22,
  });

  assert.strictEqual(out[0].shares, 200, 'past dividend uses base holdings only');
  assert.strictEqual(out[1].shares, 278, 'May 15 vest adds 78 net shares before May 21 ex-date');
  assert.strictEqual(out[2].shares, 278, 'Aug 20 vest on ex-date does not qualify for Aug 20 dividend');
});

test('future vests produce projected dividends even when current holdings are zero', () => {
  const today = parseDate('2026-05-01');
  const rows = [
    { eventType: 'dividend', symbol: 'MSFT', exDate: '2026-08-20', date: parseDate('2026-08-20'), when: parseDate('2026-09-10'), amount: 1.0, price: 400, status: 'projected' },
  ];
  const vests = [{ date: '2026-05-31', symbol: 'MSFT', shares: 100 }];

  const out = applyVestingToRows(rows, {}, vests, {
    today,
    drip: false,
    includeVesting: true,
    withholdingPct: 20,
  });

  assert.strictEqual(out[0].shares, 80);
  assert.strictEqual(out[0].dollars, 80);
});

test('disabling includeVesting leaves future dividend shares at base holdings', () => {
  const today = parseDate('2026-05-01');
  const rows = [
    { eventType: 'dividend', symbol: 'MSFT', exDate: '2026-08-20', date: parseDate('2026-08-20'), when: parseDate('2026-09-10'), amount: 1.0, price: 400, status: 'projected' },
  ];
  const vests = [{ date: '2026-05-31', symbol: 'MSFT', shares: 100 }];

  const out = applyVestingToRows(rows, { MSFT: 50 }, vests, {
    today,
    drip: false,
    includeVesting: false,
    withholdingPct: 20,
  });

  assert.strictEqual(out[0].shares, 50);
});

test('filterRows separates All, Dividends, and Vests and keeps vests when Confirmed only is enabled', () => {
  const today = parseDate('2026-05-01');
  const vestRows = buildVestRows(
    [
      { date: '2026-02-28', symbol: 'MSFT', shares: 50, award: 'FY24 Annual' },
      { date: '2026-05-31', symbol: 'MSFT', shares: 50, award: 'FY24 Annual' },
    ],
    { MSFT: { symbol: 'MSFT', name: 'Microsoft', price: 400 } },
    20,
    today,
  );
  const divRows = [
    { eventType: 'dividend', symbol: 'MSFT', exDate: '2026-05-21', payDate: '2026-06-11', date: parseDate('2026-05-21'), when: parseDate('2026-06-11'), amount: 0.83, status: 'projected' },
  ];
  const combined = [...vestRows, ...divRows];

  const upcomingAll = filterRows(combined, { range: 'upcoming', hideProjected: false, symbols: [], eventType: 'all' }, today);
  assert.strictEqual(upcomingAll.length, 2);

  const upcomingVestsOnly = filterRows(combined, { range: 'upcoming', hideProjected: true, symbols: [], eventType: 'vests' }, today);
  assert.strictEqual(upcomingVestsOnly.length, 1);
  assert.strictEqual(upcomingVestsOnly[0].eventType, 'vest');
  assert.strictEqual(upcomingVestsOnly[0].shares, 40);
  assert.strictEqual(upcomingVestsOnly[0].dollars, 16000);

  const upcomingDivsOnly = filterRows(combined, { range: 'upcoming', hideProjected: false, symbols: [], eventType: 'dividends' }, today);
  assert.strictEqual(upcomingDivsOnly.length, 1);
  assert.strictEqual(upcomingDivsOnly[0].eventType, 'dividend');

  const historyVests = filterRows(combined, { range: 'history', hideProjected: false, symbols: [], eventType: 'vests' }, today);
  assert.strictEqual(historyVests.length, 1);
  assert.strictEqual(historyVests[0].status, 'vested');
});

test('extractVestsFromCsv and extractVestsFromText parse schedules and skip cancelled rows', () => {
  const csv = [
    'Award Type,Vest Date,Shares,Status',
    'FY25 Annual,05/31/2026,45.5,Unvested',
    'FY25 Annual,08/31/2026,45.5,Cancelled',
    'On-Hire,2026-11-30,100,Unvested',
  ].join('\n');
  const parsed = extractVestsFromCsv(csv, 'MSFT');
  assert.strictEqual(parsed.vests.length, 2);
  assert.deepStrictEqual(parsed.vests[0], { date: '2026-05-31', symbol: 'MSFT', shares: 45.5, award: 'FY25 Annual' });
  assert.deepStrictEqual(parsed.vests[1], { date: '2026-11-30', symbol: 'MSFT', shares: 100, award: 'On-Hire' });

  const jsonParsed = extractVestsFromText(JSON.stringify({
    symbol: 'MSFT',
    vests: [{ date: '2026-08-31', shares: 60, award: 'FY26 Annual' }],
  }), 'vests.json');
  assert.strictEqual(jsonParsed.vests.length, 1);
  assert.strictEqual(jsonParsed.vests[0].shares, 60);
});

test('totalUnvestedValue sums all future vests after today and ignores vested rows', () => {
  const today = parseDate('2026-05-01');
  const vestRows = buildVestRows(
    [
      { date: '2026-02-28', symbol: 'MSFT', shares: 100 },
      { date: '2026-05-01', symbol: 'MSFT', shares: 50 },
      { date: '2026-08-31', symbol: 'MSFT', shares: 100 },
      { date: '2028-08-31', symbol: 'MSFT', shares: 200 },
    ],
    { MSFT: { symbol: 'MSFT', name: 'Microsoft', price: 400 } },
    20,
    today,
  );
  assert.deepStrictEqual(totalUnvestedValue(vestRows, today), {
    total: 96000,
    shares: 240,
    count: 2,
  });
});

test('effectiveAnnualSalary prefers manual override and falls back to synced Total Rewards salary', () => {
  const synced = { annualSalary: 250000, salaryCurrency: 'USD', source: 'Total Rewards' };
  assert.deepStrictEqual(effectiveAnnualSalary(synced, { annualSalary: null }), {
    amount: 250000, currency: 'USD', source: 'Total Rewards',
  });
  assert.deepStrictEqual(effectiveAnnualSalary(synced, { annualSalary: 275000 }), {
    amount: 275000, currency: 'USD', source: 'manual',
  });
  assert.strictEqual(effectiveAnnualSalary({ annualSalary: null }, { annualSalary: null }), null);
});
