import test from 'node:test';
import assert from 'node:assert/strict';
import { amountOut } from '../packages/lxr/index.mjs';
import { bestInput, profitableRoutes } from '../packages/lxr/market.mjs';

const E = 10n ** 18n;
const pool = (address, quoteReserve, baseReserve, feeBps = 30) => ({ address, venue: `venue-${address}`, quoteToken: '0xquote', quoteReserve, baseReserve, feeBps });
const net = (buy, sell, input, bufferBps) => {
  const base = input > 0n ? amountOut(input, buy.quoteReserve, buy.baseReserve, buy.feeBps) : 0n;
  if (!base) return -input;
  return amountOut(base, sell.baseReserve, sell.quoteReserve, sell.feeBps) - input - (input * BigInt(bufferBps) + 9999n) / 10000n;
};

test('no sampled trade size beats the computed one', () => {
  const cases = [
    [pool('a', 1000n * E, 1000n * E), pool('b', 1000n * E, 900n * E), 50],
    [pool('a', 1000n * E, 1000n * E, 25), pool('b', 3n * E, 1n * E), 0],
    // The better pool is far deeper than the other, and prices differ a thousandfold.
    [pool('a', 5n * E, 10n ** 9n * E), pool('b', 4000n * E, 10n ** 9n * E / 2n), 50],
    // USDC amounts have six decimals, so rounding matters more.
    [pool('a', 50_000n * 10n ** 6n, 20n * E), pool('b', 80_000n * 10n ** 6n, 30n * E, 25), 50]
  ];
  for (const [buy, sell, bufferBps] of cases) {
    const best = bestInput(buy, sell, bufferBps), top = net(buy, sell, best, bufferBps);
    assert.ok(best > 0n && top > 0n);
    // From a thousandth of the size to twenty times it, then closely around it.
    for (let i = 1n; i <= 2000n; i++) assert.ok(net(buy, sell, best * i / 1000n * (i > 1000n ? 10n : 1n), bufferBps) <= top + 2n, `${i}`);
    for (let i = -500n; i <= 500n; i++) assert.ok(net(buy, sell, best + best * i / 100_000n, bufferBps) <= top + 2n, `${i}`);
  }
});

test('a gap that fees and the buffer consume has no best size', () => {
  const at = gap => bestInput(pool('a', 1000n * E, 1000n * E), pool('b', 1000n * E, 1000n * E * 10000n / (10000n + gap)), 50);
  assert.equal(at(0n), 0n);
  // Two 0.3% fees and a 0.5% buffer need a gap of about 1.1%.
  assert.equal(at(105n), 0n);
  assert.ok(at(120n) > 0n);
  assert.equal(bestInput(pool('a', 1000n * E, 900n * E), pool('b', 1000n * E, 1000n * E), 50), 0n);
});

test('only routes whose modeled result covers the buffer and gas are kept, best first', () => {
  const pools = [pool('a', 1000n * E, 1000n * E), pool('b', 1000n * E, 900n * E), pool('c', 1000n * E, 950n * E)];
  const routes = profitableRoutes(pools, { bufferBps: 50, gasQuote: E / 1000n });
  assert.deepEqual(routes.map(r => [r.buyPool, r.sellPool]), [['a', 'b'], ['c', 'b'], ['a', 'c']]);
  for (const route of routes) {
    const [buy, sell] = [route.buyPool, route.sellPool].map(a => pools.find(p => p.address === a));
    assert.equal(route.inputQuote, bestInput(buy, sell, 50));
    assert.equal(route.baseOut, amountOut(route.inputQuote, buy.quoteReserve, buy.baseReserve, 30));
    assert.equal(route.outputQuote, amountOut(route.baseOut, sell.baseReserve, sell.quoteReserve, 30));
    assert.equal(route.modeledNetQuote, net(buy, sell, route.inputQuote, 50) - E / 1000n);
    assert.deepEqual([route.buyVenue, route.sellVenue, route.quoteToken], [`venue-${buy.address}`, `venue-${sell.address}`, '0xquote']);
  }
  assert.deepEqual(profitableRoutes(pools, { bufferBps: 50, gasQuote: 100n * E }), []);
  // A pool this small rounds every output down to nothing.
  assert.deepEqual(profitableRoutes([pool('a', 1n, 1n), pool('b', 10n ** 30n, 1n)], { bufferBps: 50, gasQuote: 0n }), []);
});
