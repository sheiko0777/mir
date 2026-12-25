import test from 'node:test';
import assert from 'node:assert/strict';
import { searchDiscoveredMarket, summarizeScenario } from '../packages/lxr/discovery-search.mjs';
import { QUOTE_TOKENS } from '../packages/lxr/discovery.mjs';
import { WETH, deepestWethPool } from '../packages/lxr/costs.mjs';
import { fixturePools } from '../packages/adapters/fixture.mjs';

const now = 100000, hash = `0x${'a'.repeat(64)}`;
function sample(quote = QUOTE_TOKENS[0]) {
  return { chainId: 1, blockNumber: 100, blockHash: hash, capturedAtMs: now,
    gas: { blockNumber: 100, blockHash: hash, baseFeePerGasWei: 1000000000n },
    pools: fixturePools(now).map(p => ({ ...p, blockHash: hash, finality: 'finalized',
      baseToken: `0x${'1'.repeat(40)}`, quoteToken: quote.address,
      baseDecimals: 18, quoteDecimals: quote.decimals,
      baseReserve: 10000n * 10n ** 18n, quoteReserve: 10000n * 10n ** BigInt(quote.decimals),
      tokenChecksPassed: null })) };
}
test('discovery search keeps losing routes and exact net costs; never qualifies them', () => {
  const result = searchDiscoveredMarket(sample(), now);
  assert.equal(result.status, 'no-positive-scenario');
  assert.equal(result.sizing.candidates.length, 16);
  for (const c of result.sizing.candidates) {
    assert.equal(c.scenarioNetQuote, c.outputQuote - c.inputQuote - c.gasQuoteScenario - c.bufferQuoteScenario);
    assert.ok(c.scenarioNetQuote < 0n);
    assert.equal(c.qualified, false);
  }
});
test('orientation does not change quotes or mutate collected reserves', () => {
  const normal = sample();
  const reversed = structuredClone(normal);
  reversed.pools = reversed.pools.map(p => ({ ...p, baseToken: p.quoteToken, quoteToken: p.baseToken,
    baseReserve: p.quoteReserve, quoteReserve: p.baseReserve,
    baseDecimals: p.quoteDecimals, quoteDecimals: p.baseDecimals }));
  const before = structuredClone(reversed);
  assert.deepEqual(searchDiscoveredMarket(reversed, now).sizing, searchDiscoveredMarket(normal, now).sizing);
  assert.deepEqual(reversed, before);
});
test('missing venue, unknown conversion, and stale samples cannot produce a winner', () => {
  const single = sample(); single.pools.pop();
  assert.equal(searchDiscoveredMarket(single, now).status, 'missing-second-venue');
  const unknown = searchDiscoveredMarket(sample(QUOTE_TOKENS[1]), now);
  assert.equal(unknown.sizing.bestScenario, null);
  assert.ok(unknown.sizing.candidates.every(c => c.scenarioNetQuote === null));
  assert.equal(searchDiscoveredMarket(sample(), now + 1800001).sizing.bestScenario, null);
});
test('USDC pairs value gas through the deepest same-block WETH pool and keep a consistent net', () => {
  const usdc = QUOTE_TOKENS[1], data = sample(usdc);
  const pool = (address, weth, dollars) => ({ ...data.pools[0], address, baseToken: usdc.address, quoteToken: WETH,
    baseDecimals: 6, quoteDecimals: 18, baseReserve: dollars * 10n ** 6n, quoteReserve: weth * 10n ** 18n });
  const shallow = pool(`0x${'8'.repeat(40)}`, 1n, 9000n), deep = pool(`0x${'9'.repeat(40)}`, 1000n, 2000000n);
  assert.equal(deepestWethPool([shallow, deep]), deep);
  assert.equal(deepestWethPool([]), null);
  assert.equal(deepestWethPool(sample(usdc).pools), null);
  data.gasPool = deep;
  const scenario = summarizeScenario(searchDiscoveredMarket(data, now).sizing);
  // 300000 units x (1 gwei base + 1 gwei tip) = 0.0006 ETH, at 2000 USDC per ETH.
  assert.equal(scenario.gasQuote, 1200000n);
  assert.equal(scenario.conversionPool, deep.address);
  assert.equal(scenario.status, 'costed');
  assert.equal(scenario.netQuote, scenario.grossQuote - scenario.gasQuote - scenario.bufferQuote);
  assert.ok(scenario.reasons.includes('SCENARIO_NET_BELOW_THRESHOLD'));
  data.gasPool = { ...deep, blockHash: `0x${'b'.repeat(64)}` };
  assert.throws(() => searchDiscoveredMarket(data, now), /conversion/);
  assert.equal(summarizeScenario(searchDiscoveredMarket(sample(usdc), now).sizing).status, 'cost-unknown');
  const tiny = sample(); tiny.pools.forEach(p => { p.baseReserve = 1000n; p.quoteReserve = 1000n; });
  const unfit = summarizeScenario(searchDiscoveredMarket(tiny, now).sizing);
  assert.equal(unfit.status, 'no-size-fits');
  assert.equal(unfit.netQuote, null);
  assert.equal(unfit.gasQuote, 600000000000000n);
  assert.equal(summarizeScenario(null), null);
});
