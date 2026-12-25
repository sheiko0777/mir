import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, writeFile, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { normalizeDiscovery, loadDiscovery } from '../apps/server/reports.mjs';
import { planAgentCycle } from '../packages/agent/index.mjs';
import { createMirServer } from '../apps/server/server.mjs';

const weth = '0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2';
const token = `0x${'1'.repeat(40)}`;
const pool = `0x${'2'.repeat(40)}`;
const hash = `0x${'a'.repeat(64)}`;
function report() {
  return { schemaVersion: 1, engine: 'LXR', mode: 'read-only-new-pools', finality: 'finalized',
    blockNumber: 100, blockHash: hash, capturedAtMs: 100_000, qualifiedOpportunities: 999,
    discoveries: [{ pool, venue: 'uniswap-v2', tokens: [token, weth], analysis: {
      spotGapBps: '124', reasons: ['TOKEN_AGE_UNKNOWN'], prices: [{ pool, venue: 'uniswap-v2',
        quoteToken: weth, quoteReserve: '12400000000000000000' }] } }], followUps: [] };
}
async function fixture(t) {
  const dir = await mkdtemp(path.join(tmpdir(), 'mir-report-test-'));
  t.after(async () => {
    const base = path.resolve(tmpdir());
    if (path.dirname(path.resolve(dir)) !== base || !path.basename(dir).startsWith('mir-report-test-')) throw new Error('Unsafe cleanup target');
    await rm(dir, { recursive: true, force: true });
  });
  return dir;
}
test('normalization distinguishes stale, recent capture and future time; never qualifies a route', () => {
  const current = normalizeDiscovery(report(), 100_001);
  assert.equal(current.freshness, 'recent-capture');
  assert.equal(current.observedAtMs, null);
  assert.equal(current.observations[0].quoteReserve, '12400000000000000000');
  assert.equal(current.observations[0].netQuote, null);
  assert.equal(current.observations[0].qualified, false);
  assert.equal(current.qualifiedOpportunities, 0);
  assert.equal(normalizeDiscovery(report(), 2_000_001).freshness, 'stale');
  assert.equal(normalizeDiscovery(report(), 0).freshness, 'invalid-time');
});
test('malformed provenance, amounts and mismatched quote identity are rejected', () => {
  for (const mutate of [
    r => r.mode = 'mock-sample', r => r.blockHash = 'invalid',
    r => r.discoveries[0].analysis.prices[0].quoteReserve = 'NaN',
    r => r.discoveries[0].analysis.prices[0].venue = 'unverified-venue',
    r => r.discoveries[0].tokens = [token, `0x${'3'.repeat(40)}`]
  ]) { const value = report(); mutate(value); assert.throws(() => normalizeDiscovery(value, 100_001)); }
});
test('zero funded follow-up markets retain their token pair without inventing a pool', () => {
  const value = report(); value.discoveries = []; value.followUps = [{ tokens: [token, weth], analysis: { prices: [], reasons: ['NO_FUNDED_POOL'] } }];
  const result = normalizeDiscovery(value, 100_001);
  assert.equal(result.observations.length, 0);
  assert.equal(result.unpricedPairs.length, 1);
});
test('loader uses only the committed report and handles missing data without sample fallback', async t => {
  const dir = await fixture(t);
  const empty = await loadDiscovery(dir, 100_001);
  assert.equal(empty.available, false); assert.equal(empty.dataset, 'saved-onchain');
  await writeFile(path.join(dir, '100-100000-1.json'), JSON.stringify(report()));
  await writeFile(path.join(dir, 'checkpoint.json'), JSON.stringify({ state: { chainId: 1, blockNumber: 100, blockHash: hash }, lastReport: '100-100000-1.json' }));
  assert.equal((await loadDiscovery(dir, 100_001)).observations.length, 1);
  await writeFile(path.join(dir, 'checkpoint.json'), JSON.stringify({ state: { chainId: 1 }, lastReport: '../package.json' }));
  await assert.rejects(loadDiscovery(dir), /checkpoint/);
});
test('HTTP API is read-only, does not expose project files and fails closed on corrupt reports', async t => {
  const dir = await fixture(t);
  const server = createMirServer({ dataDirectory: dir, now: () => 100_001 });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  t.after(() => new Promise(resolve => server.close(resolve)));
  const base = `http://127.0.0.1:${server.address().port}`;
  assert.equal((await fetch(base + '/')).status, 200);
  assert.equal((await fetch(base + '/api/discovery')).status, 200);
  assert.equal((await fetch(base + '/api/discovery', { method: 'POST' })).status, 405);
  assert.equal((await fetch(base + '/package.json')).status, 404);
  assert.equal((await fetch(base + '/data/discovery/checkpoint.json')).status, 404);
  assert.equal((await fetch(base + '/brand/11-source/serve.cjs')).status, 404);
  assert.equal((await fetch(base + '/brand/01-logos/mir/mir-symbol-dark.svg')).status, 200);
  await writeFile(path.join(dir, 'checkpoint.json'), '{');
  const failed = await fetch(base + '/api/discovery');
  assert.equal(failed.status, 503);
  const value = await failed.json();
  assert.deepEqual(value.observations, []);
  assert.ok(value.error.includes('No sample data substituted'));
});

test('saved token risk drives evidence state and agent triage without qualifying anything', () => {
  const risk = (level, status) => ({ status: 'assessed', mode: 'read-only-token-risk', token, blockNumber: 100, blockHash: hash, level,
    checks: [{ id: 'BUY_SELL_SIMULATION', status, reason: 'SELL_REVERTED' }, { id: 'TOKEN_AGE', status: 'unknown', reason: 'ARCHIVE_ACCESS_REQUIRED' }] });
  const view = entry => normalizeDiscovery({ ...report(), ...(entry && { tokenRisk: [entry] }) }, 100_001);
  for (const [entry, evidence, reason] of [[undefined, 'unknown'], [{ status: 'unavailable', token }, 'unknown'],
    [risk('INCOMPLETE', 'pass'), 'unknown'], [risk('ELEVATED', 'fail'), 'review', 'TOKEN_RISK_ELEVATED'], [risk('HIGH', 'fail'), 'blocked', 'TOKEN_RISK_HIGH']]) {
    const [observation] = view(entry).observations;
    assert.equal(observation.evidence, evidence);
    assert.equal(observation.qualified, false);
    assert.ok(observation.reasons.includes('TOKEN_CHECKS_UNKNOWN'));
    assert.deepEqual(observation.reasons.filter(r => r.startsWith('TOKEN_RISK_')), reason ? [reason] : []);
  }
  assert.deepEqual(view(risk('HIGH', 'fail')).observations[0].tokenRisk[0].failed, [{ id: 'BUY_SELL_SIMULATION', reason: 'SELL_REVERTED' }]);
  const plan = entry => planAgentCycle(view(entry), undefined, { nowMs: 100_001 }).report.decisions[0];
  assert.deepEqual(plan(risk('HIGH', 'fail')).tasks, ['REVIEW_TOKEN_RISK']);
  assert.equal(plan(risk('HIGH', 'fail')).priority, 0);
  assert.equal(plan(risk('ELEVATED', 'fail')).priority, plan().priority);
  for (const change of [{ level: 'SAFE' }, { level: 'INCOMPLETE' }, { blockHash: `0x${'b'.repeat(64)}` }, { checks: [] }, { token: 'x' }, { status: 'other' }]) {
    assert.throws(() => view({ ...risk('HIGH', 'fail'), ...change }), /oken risk/);
  }
});

test('net scenarios are shown only when their arithmetic and units agree, and never become actual net', () => {
  const second = `0x${'4'.repeat(40)}`;
  const scenario = { status: 'costed', quoteToken: weth, gasUnits: '300000', priorityFeeWei: '1000000000', bufferBps: 50,
    gasQuote: '600', inputQuote: '10000', grossQuote: '1000', bufferQuote: '50', netQuote: '350',
    buyVenue: 'uniswap-v2', sellVenue: 'sushiswap-v2', reasons: ['GAS_UNITS_ASSUMED'] };
  const view = value => { const r = report(), a = r.discoveries[0].analysis;
    a.prices.push({ ...a.prices[0], pool: second, venue: 'sushiswap-v2' }); a.netScenario = value; return normalizeDiscovery(r, 100_001); };
  const plan = value => planAgentCycle(view(value), undefined, { nowMs: 100_001 }).report.decisions[0];
  const [shown] = view(scenario).observations;
  assert.equal(shown.scenario.netQuote, '350');
  assert.equal(shown.scenario.quoteLabel, 'WETH');
  assert.equal(shown.netQuote, null); assert.equal(shown.qualified, false);
  assert.ok(!shown.reasons.includes('GAS_VALUATION_UNAVAILABLE'));
  assert.ok(plan(scenario).tasks.includes('VALIDATE_GAS_ASSUMPTIONS'));
  assert.ok(!plan(scenario).reasons.includes('GAS_VALUATION_UNAVAILABLE'));
  const loss = plan({ ...scenario, grossQuote: '-1000', netQuote: '-1650', reasons: ['GAS_UNITS_ASSUMED', 'SCENARIO_NET_BELOW_THRESHOLD'] });
  assert.equal(loss.priority, 0); assert.ok(loss.tasks.includes('REVIEW_COST_ASSUMPTIONS'));
  const empty = { inputQuote: null, grossQuote: null, bufferQuote: null, netQuote: null, buyVenue: null, sellVenue: null };
  const unfit = plan({ ...scenario, ...empty, status: 'no-size-fits', reasons: ['GAS_UNITS_ASSUMED', 'NO_TESTED_SIZE_FITS'] });
  assert.equal(unfit.priority, 0); assert.ok(unfit.tasks.includes('REVIEW_SIZE_CONSTRAINTS'));
  const failed = plan({ ...scenario, ...empty, status: 'route-failed', reasons: ['GAS_UNITS_ASSUMED', 'ROUTE_SIMULATION_FAILED'] });
  assert.equal(failed.priority, 0); assert.deepEqual(failed.tasks, ['CHECK_TOKEN_BEHAVIOR']);
  assert.equal(shown.scenario.gasUnitsSimulated, false);
  const simulated = { ...scenario, gasUnitsSource: 'simulated-route', reasons: ['GAS_UNITS_SIMULATED'] };
  assert.equal(view(simulated).observations[0].scenario.gasUnitsSimulated, true);
  assert.ok(!plan(simulated).reasons.includes('GAS_VALUATION_UNAVAILABLE'));
  assert.throws(() => view({ ...scenario, gasUnitsSource: 'measured-onchain' }), /net scenario/);
  const unknown = { ...scenario, ...empty, status: 'cost-unknown', gasQuote: null, reasons: ['GAS_UNITS_ASSUMED', 'NATIVE_QUOTE_CONVERSION_UNAVAILABLE'] };
  assert.ok(view(unknown).observations[0].reasons.includes('GAS_VALUATION_UNAVAILABLE'));
  assert.ok(plan(unknown).tasks.includes('VALUE_GAS'));
  for (const change of [{ netQuote: '351' }, { gasQuote: null }, { gasQuote: '-1' }, { status: 'profit' }, { buyVenue: 'x' },
    { quoteToken: '0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48' }, { status: 'no-size-fits' }, { reasons: ['bad reason'] }]) {
    assert.throws(() => view({ ...scenario, ...change }), /net scenario/);
  }
});
