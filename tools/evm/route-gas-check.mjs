// Live check of the route gas simulation on real pools. Nothing is deployed or sent.
import assert from 'node:assert/strict';
import { createReadRpc, collectPairMarkets } from '../../packages/adapters/uniswap-v2.mjs';
import { createRouteGasRpc, measureRouteGas } from '../../packages/adapters/route-gas.mjs';
import { QUOTE_TOKENS } from '../../packages/lxr/discovery.mjs';

const [weth, usdc] = QUOTE_TOKENS.map(q => q.address), dai = '0x6b175474e89094c44da98b954eedeac495271d0f';
const rpc = createReadRpc(), gasRpc = createRouteGasRpc();
const header = await rpc('eth_getBlockByNumber', ['finalized', false]);
const amountOut = (input, reserveIn, reserveOut) => input * 997n * reserveOut / (reserveIn * 1000n + input * 997n);
for (const quote of [weth, usdc]) {
  const market = await collectPairMarkets(rpc, [dai, quote].sort(), header, Date.now());
  const [buy, sell] = market.pools.map(p => p.quoteToken === quote ? { address: p.address, quote: p.quoteReserve, base: p.baseReserve } :
    { address: p.address, quote: p.baseReserve, base: p.quoteReserve });
  const inputQuote = (buy.quote < sell.quote ? buy.quote : sell.quote) / 1000n;
  const baseOut = amountOut(inputQuote, buy.quote, buy.base), outputQuote = amountOut(baseOut, sell.base, sell.quote);
  const route = { quoteToken: quote, buyPool: buy.address, sellPool: sell.address, inputQuote, baseOut, outputQuote };
  const measured = await measureRouteGas(gasRpc, route, market);
  assert.equal(measured.status, 'measured');
  assert.ok(measured.gasUnits > 100000n && measured.gasUnits < 300000n, `${measured.gasUnits}`);
  // Asking either pool for more than it owes must fail, as it would for a token that taxes transfers.
  assert.equal((await measureRouteGas(gasRpc, { ...route, baseOut: baseOut * 2n }, market)).stage, 2);
  assert.equal((await measureRouteGas(gasRpc, { ...route, outputQuote: outputQuote * 2n }, market)).stage, 3);
  console.log(JSON.stringify({ pair: `DAI/${quote === weth ? 'WETH' : 'USDC'}`, gasUnits: measured.gasUnits.toString() }));
}
console.log(JSON.stringify({ status: 'pass', blockHash: header.hash }));
