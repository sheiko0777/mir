import { amountOut } from './index.mjs';
import { ceilDiv } from './costs.mjs';

const BPS = 10_000n;

// Largest integer whose square does not exceed n, by Newton's method from above.
function squareRoot(n) {
  if (n < 2n) return n;
  let x = 1n << BigInt((n.toString(2).length + 1) >> 1);
  for (;;) {
    const next = (x + n / x) >> 1n;
    if (next >= x) return x;
    x = next;
  }
}

// The size where one more unit stops paying for itself when buying on one constant-product pool, selling
// on another and setting aside a buffer. Output is n*x / (d + e*x), whose slope there equals 1 + buffer.
export function bestInput(buy, sell, bufferBps) {
  const buyKeeps = BPS - BigInt(buy.feeBps), sellKeeps = BPS - BigInt(sell.feeBps);
  const n = buyKeeps * sellKeeps * buy.baseReserve * sell.quoteReserve;
  const d = BPS * BPS * buy.quoteReserve * sell.baseReserve;
  const e = buyKeeps * (BPS * sell.baseReserve + sellKeeps * buy.baseReserve);
  const root = squareRoot(n * d * BPS / (BPS + BigInt(bufferBps)));
  return root <= d ? 0n : (root - d) / e;
}

// Every direction between one pair's pools that looks profitable on reserves alone, best first.
// These are leads to simulate, not results: reserves say nothing about how the token behaves.
export function profitableRoutes(pools, { bufferBps, gasQuote }) {
  const routes = [];
  for (const buy of pools) for (const sell of pools) {
    if (buy === sell) continue;
    const inputQuote = bestInput(buy, sell, bufferBps);
    const baseOut = inputQuote && amountOut(inputQuote, buy.quoteReserve, buy.baseReserve, buy.feeBps);
    if (!baseOut) continue;
    const outputQuote = amountOut(baseOut, sell.baseReserve, sell.quoteReserve, sell.feeBps);
    const modeledNetQuote = outputQuote - inputQuote - ceilDiv(inputQuote * BigInt(bufferBps), BPS) - gasQuote;
    if (modeledNetQuote > 0n) routes.push({ quoteToken: buy.quoteToken, buyPool: buy.address, sellPool: sell.address,
      buyVenue: buy.venue, sellVenue: sell.venue, inputQuote, baseOut, outputQuote, modeledNetQuote });
  }
  return routes.sort((a, b) => a.modeledNetQuote > b.modeledNetQuote ? -1 : a.modeledNetQuote < b.modeledNetQuote ? 1 : 0);
}
