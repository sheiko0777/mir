import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { MARKET_VENUES } from '../packages/adapters/uniswap-v2.mjs';
import { MULTICALL3 } from '../packages/adapters/batched-reads.mjs';
import { sweepMarket } from '../packages/adapters/market-sweep.mjs';
import { QUOTE_TOKENS } from '../packages/lxr/discovery.mjs';
import { normalizeDiscovery } from '../apps/server/reports.mjs';
import { planAgentCycle } from '../packages/agent/index.mjs';

const { runtimeBytecode } = JSON.parse(readFileSync(new URL('fixtures/multicall3.json', import.meta.url), 'utf8'));
const [weth, usdc] = QUOTE_TOKENS.map(q => q.address), venues = Object.keys(MARKET_VENUES);
const hash = `0x${'a'.repeat(64)}`, now = 1_800_000_000_000, block = { blockNumber: 100, blockHash: hash };
const address = n => `0x${n.toString(16).padStart(40, '0')}`, word = n => BigInt(n).toString(16).padStart(64, '0');
const enc = (...values) => `0x${values.map(word).join('')}`;
const E = 10n ** 18n, U = 10n ** 6n;
const [plain, winner, trap, unsure, lonely, x, y, drained] = [1, 2, 3, 4, 5, 6, 7, 8].map(n => address(0x1000 + n));

// Each entry is [venue, token, token reserve, quote token, quote reserve].
const world = () => [
  ['uniswap-v2', usdc, 2_000_000n * U, weth, 1000n * E], ['sushiswap-v2', usdc, 1_000_000n * U, weth, 500n * E],
  ['uniswap-v2', plain, 1000n * E, weth, 100n * E], ['sushiswap-v2', plain, 500n * E, weth, 50n * E],
  ['uniswap-v2', winner, 1000n * E, weth, 100n * E], ['shibaswap', winner, 800n * E, weth, 100n * E],
  ['sushiswap-v2', trap, 1000n * E, weth, 100n * E], ['pancakeswap-v2', trap, 500n * E, weth, 100n * E],
  ['uniswap-v2', unsure, 1000n * E, usdc, 100_000n * U], ['crypto-com-defi-swap', unsure, 700n * E, usdc, 100_000n * U],
  ['sushiswap-v2', lonely, 1000n * E, weth, 100n * E],
  ['uniswap-v2', x, 1000n * E, y, 1000n * E], ['sushiswap-v2', x, 100n * E, y, 1000n * E],
  ['uniswap-v2', drained, 1000n * E, weth, 100n * E], ['shibaswap', drained, 0n, weth, 100n * E]];

function chain(entries = world(), { on = () => {} } = {}) {
  const pools = entries.map(([venue, token, tokenReserve, quote, quoteReserve], i) => {
    const flipped = quote < token;
    return { address: address(0x5000 + i), venue, tokens: flipped ? [quote, token] : [token, quote],
      reserves: flipped ? [quoteReserve, tokenReserve] : [tokenReserve, quoteReserve] };
  });
  const listed = venue => pools.filter(p => p.venue === venue);
  const batched = [], calls = [];
  const answer = ({ to, data }) => {
    batched.push(to);
    const venue = venues.find(v => MARKET_VENUES[v].factory === to), selector = data.slice(0, 10);
    if (selector === '0x574f2ba3') return enc(listed(venue).length);
    if (selector === '0x1e3dd18b') return enc(listed(venue)[Number(`0x${data.slice(10)}`)].address);
    if (selector === '0xe6a43905') {
      const tokens = [data.slice(34, 74), data.slice(98, 138)].map(t => `0x${t}`);
      return enc(listed(venue).find(p => p.tokens.join() === tokens.join())?.address ?? 0);
    }
    const pool = pools.find(p => p.address === to);
    return { '0x0dfe1681': enc(pool.tokens[0]), '0xd21220a7': enc(pool.tokens[1]), '0x0902f1ac': enc(...pool.reserves, 900) }[selector];
  };
  const rpc = async (method, params = []) => {
    calls.push({ method, params });
    const special = on(method, params, calls);
    if (special !== undefined) return special;
    if (method === 'eth_chainId') return '0x1';
    if (method === 'eth_getBlockByNumber') return { number: '0x64', hash, timestamp: `0x${(now / 1000 - 60).toString(16)}`, baseFeePerGas: '0x3b9aca00' };
    if (method === 'eth_getCode') return runtimeBytecode;
    const [{ to, data }] = params;
    if (to !== MULTICALL3) return enc(data === '0x313ce567' ? 18 : 0);
    const words = data.slice(10).match(/.{1,64}/g), count = Number(`0x${words[1]}`), results = [];
    for (let i = 0, at = 2 + count; i < count; i++) {
      const size = Number(`0x${words[at + 3]}`), body = words.slice(at + 4, at + 4 + Math.ceil(size / 32)).join('');
      results.push(answer({ to: `0x${words[at].slice(24)}`, data: `0x${body.slice(0, size * 2)}` }));
      at += 4 + Math.ceil(size / 32);
    }
    let offset = count * 32, heads = '', bodies = '';
    for (const result of results) {
      const body = word(1) + word(64) + word((result.length - 2) / 2) + result.slice(2);
      heads += word(offset); bodies += body; offset += body.length / 2;
    }
    return `0x${word(32)}${word(count)}${heads}${bodies}`;
  };
  return { rpc, calls, batched, pools };
}
// Simulated trades: `outcomes` maps a base token to its answer; anything else completes with 150,000 gas.
const simulator = (pools, outcomes = {}) => async (_, [{ blockStateCalls: [{ calls: [{ data }] }] }]) => {
  const buyPool = `0x${data.slice(98, 138)}`, pool = pools.find(p => p.address === buyPool);
  const quote = [weth, usdc].find(q => data.slice(34, 74) === q.slice(2)), base = pool.tokens.find(t => t !== quote);
  if (outcomes[base] === 'offline') throw new Error('RPC HTTP 503');
  const { stage = 4, gas = 150_000 } = outcomes[base] ?? {};
  return [{ parentHash: hash, calls: [{ status: '0x1', gasUsed: `0x${gas.toString(16)}`,
    returnData: `${enc(stage)}${stage === 4 ? data.slice(10 + 64 * 5, 10 + 64 * 6) : word(0)}` }] }];
};
const sweep = (source, outcomes, options = {}) => sweepMarket(source.rpc, block, { nowMs: now, gasRpc: simulator(source.pools, outcomes), ...options });

test('every pair funded on two venues is compared, and only a simulated profit is reported', async () => {
  const source = chain();
  const { market, marketPairs } = await sweep(source, { [trap]: { stage: 2 }, [unsure]: 'offline' });
  // USDC/WETH, plain, winner, trap and unsure; not the one-venue, unpriced or drained pairs.
  assert.equal(market.status, 'complete');
  assert.equal(market.pairsCompared, 5);
  assert.deepEqual([market.candidates, market.routeFailed, market.unverified, market.belowCosts, market.passed], [3, 1, 1, 0, 1]);
  assert.deepEqual(market.venues.map(v => [v.venue, v.pairs]), [['uniswap-v2', 6], ['sushiswap-v2', 5], ['shibaswap', 2], ['pancakeswap-v2', 1], ['crypto-com-defi-swap', 1]]);
  assert.deepEqual(market.rejected.map(r => [r.tokens.includes(trap), r.outcome, r.stage]).sort(), [[false, 'unverified', null], [true, 'route-failed', 2]]);

  const [found] = marketPairs, scenario = found.analysis.netScenario;
  assert.equal(marketPairs.length, 1);
  assert.deepEqual(found.tokens, [winner, weth]);
  assert.equal(found.classification, 'MARKET_SWEEP');
  assert.deepEqual([scenario.status, scenario.buyVenue, scenario.sellVenue, scenario.gasUnits, scenario.gasUnitsSource],
    ['costed', 'uniswap-v2', 'shibaswap', 150_000n, 'simulated-route']);
  // 1 gwei base fee plus the assumed 1 gwei priority fee; the size is above 1% of the pool on purpose.
  assert.equal(scenario.gasQuote, 150_000n * 2n * 10n ** 9n);
  assert.ok(scenario.inputQuote > E && scenario.netQuote > 0n);
  assert.equal(scenario.netQuote, scenario.grossQuote - scenario.gasQuote - scenario.bufferQuote);
  assert.equal(found.analysis.spotGapBps, 2500n);
  assert.equal(found.analysis.qualified, false);
  assert.deepEqual(found.analysis.prices.map(p => p.venue), ['uniswap-v2', 'shibaswap']);
});

test('every read is pinned to the report block, and tokens are never read through the batch contract', async () => {
  const source = chain();
  await sweep(source, {});
  for (const { method, params } of source.calls.filter(c => ['eth_call', 'eth_getCode'].includes(c.method))) {
    assert.deepEqual(params[1], { blockHash: hash, requireCanonical: true }, method);
  }
  const known = new Set([...source.pools.map(p => p.address), ...Object.values(MARKET_VENUES).map(v => v.factory)]);
  assert.ok(source.batched.every(target => known.has(target)));
  assert.deepEqual(source.calls.filter(c => c.method === 'eth_getBlockByNumber').map(c => c.params[0]), ['0x64', '0x64']);
});

test('a trade that costs more than it earns, or cannot be checked, is counted and not reported', async () => {
  // Nine million gas units at 2 gwei cost 0.018 WETH, more than this small gap can earn.
  const small = () => chain([...world().slice(0, 2), ['uniswap-v2', winner, 100n * E, weth, 10n * E], ['shibaswap', winner, 96n * E, weth, 10n * E]]);
  const result = async (outcomes, options, source = small()) => { const { market, marketPairs } = await sweep(source, outcomes, options);
    return [market.candidates, market.belowCosts, market.unverified, market.passed, marketPairs.length]; };
  assert.deepEqual(await result({}), [1, 0, 0, 1, 1]);
  assert.deepEqual(await result({ [winner]: { gas: 9_000_000 } }), [1, 1, 0, 0, 0]);
  assert.deepEqual(await result({}, { gasRpc: null }), [1, 0, 1, 0, 0]);
  assert.deepEqual(await result({}, { maxSimulations: 0 }), [1, 0, 1, 0, 0]);
  // A token without readable decimals cannot be priced for display.
  const unreadable = chain([...world().slice(0, 2), ['uniswap-v2', winner, 100n * E, weth, 10n * E], ['shibaswap', winner, 80n * E, weth, 10n * E]],
    { on: (m, p) => { if (m === 'eth_call' && p[0].to === winner) throw Object.assign(new Error('RPC response failed validation'), { reverted: true }); } });
  assert.deepEqual(await result({}, {}, unreadable), [1, 0, 1, 0, 0]);
});

test('a sweep that cannot be completed says so instead of looking like an empty market', async () => {
  const header = changes => ({ number: '0x64', hash, timestamp: `0x${(now / 1000 - 60).toString(16)}`, baseFeePerGas: '0x3b9aca00', ...changes });
  const headers = calls => calls.filter(c => c.method === 'eth_getBlockByNumber').length;
  const cases = [[/mainnet/, m => m === 'eth_chainId' ? '0x2105' : undefined],
    [/canonical/i, m => m === 'eth_getBlockByNumber' ? header({ hash: `0x${'b'.repeat(64)}` }) : undefined],
    [/Canonical block changed/, (m, p, calls) => m === 'eth_getBlockByNumber' && headers(calls) === 2 ? header({ hash: `0x${'b'.repeat(64)}` }) : undefined],
    [/stale/, m => m === 'eth_getBlockByNumber' ? header({ timestamp: '0x1' }) : undefined],
    [/quantity/, m => m === 'eth_getBlockByNumber' ? header({ baseFeePerGas: undefined }) : undefined],
    [/Multicall3 bytecode/, m => m === 'eth_getCode' ? '0x' : undefined],
    [/503/, (m, p) => { if (m === 'eth_call' && p[0].to === MULTICALL3) throw new Error('RPC HTTP 503'); }]];
  for (const [reason, on] of cases) {
    const { market, marketPairs } = await sweep(chain(world(), { on }), {});
    assert.equal(market.status, 'unavailable');
    assert.match(market.reason, reason);
    assert.deepEqual(marketPairs, []);
  }
  // Without a WETH/USDC pool, gas in USDC pairs has no value and must not be treated as free.
  const { market } = await sweep(chain(world().slice(2)), {});
  assert.match(market.reason, /WETH\/USDC/);
});

test('when simulations are limited, the best leads are checked first', async () => {
  // A smaller gap listed ahead of the others must not use up the only simulation.
  const [gasPools, others] = [world().slice(0, 2), world().slice(2)];
  const minor = [['uniswap-v2', lonely, 1000n * E, weth, 100n * E], ['sushiswap-v2', lonely, 950n * E, weth, 100n * E]];
  const source = chain([...gasPools, ...minor, ...others.filter(entry => entry[1] !== lonely)]);
  const { market, marketPairs } = await sweep(source, {}, { maxSimulations: 1 });
  assert.deepEqual([market.candidates, market.passed, market.unverified], [4, 1, 3]);
  // The trap pair has twice the price on one venue, the widest gap of the three.
  assert.ok(marketPairs[0].tokens.includes(trap));
});

test('a saved sweep reaches the workspace and agent as unqualified evidence', async () => {
  const { market, marketPairs } = await sweep(chain(), { [trap]: { stage: 2 }, [unsure]: 'offline' });
  const saved = (changes = {}) => JSON.parse(JSON.stringify({ schemaVersion: 1, engine: 'LXR', mode: 'read-only-new-pools', ...block,
    capturedAtMs: now, finality: 'finalized', discoveries: [], followUps: [], market, marketPairs, ...changes },
  (_, v) => typeof v === 'bigint' ? v.toString() : v));
  const view = normalizeDiscovery(saved(), now + 1);
  assert.deepEqual(view.market, { status: 'complete', venueCount: 5, pairsCompared: 5, candidates: 3, routeFailed: 1, belowCosts: 0, unverified: 1, passed: 1 });
  assert.deepEqual(view.observations.map(o => [o.venue, o.classification, o.qualified, o.netQuote]),
    [['uniswap-v2', 'MARKET_SWEEP', false, null], ['shibaswap', 'MARKET_SWEEP', false, null]]);
  assert.ok(BigInt(view.observations[0].scenario.netQuote) > 0n);
  const [decision] = planAgentCycle(view, undefined, { nowMs: now + 1 }).report.decisions;
  assert.equal(decision.priority, 3);

  // A pool that is also newly created keeps that label.
  const discovery = { venue: 'shibaswap', pool: marketPairs[0].analysis.prices[1].pool, tokens: marketPairs[0].tokens,
    classification: 'NEW_SINCE_CHECKPOINT', analysis: marketPairs[0].analysis };
  assert.deepEqual(normalizeDiscovery(saved({ discoveries: [discovery] }), now).observations.map(o => o.classification), ['NEW_SINCE_CHECKPOINT', 'MARKET_SWEEP']);

  const failed = normalizeDiscovery(saved({ market: { status: 'unavailable', reason: 'RPC HTTP 503' }, marketPairs: [] }), now);
  assert.deepEqual(failed.market, { status: 'unavailable' });
  assert.equal(normalizeDiscovery(saved({ market: undefined, marketPairs: undefined }), now).market, null);
  for (const changes of [{ market: { ...market, passed: 2 } }, { market: { ...market, pairsCompared: -1 } }, { market: { ...market, venues: [] } },
    { market: { ...market, status: 'done' } }, { market: undefined }, { marketPairs: [] }, { market: { status: 'unavailable' } }]) {
    assert.throws(() => normalizeDiscovery(saved(changes), now), /market sweep/);
  }
});
