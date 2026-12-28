// Live check of what the market sweep assumes: the batch contract, its answers and every venue's fee.
// Nothing is deployed or sent.
import assert from 'node:assert/strict';
import { MARKET_VENUES, addressWord, words } from '../../packages/adapters/uniswap-v2.mjs';
import { createBatchRpc, readBatched, verifyMulticall } from '../../packages/adapters/batched-reads.mjs';
import { createRouteGasRpc, measureRouteGas } from '../../packages/adapters/route-gas.mjs';
import { QUOTE_TOKENS } from '../../packages/lxr/discovery.mjs';
import { amountOut } from '../../packages/lxr/index.mjs';

const [weth, usdc] = QUOTE_TOKENS.map(q => q.address);
const rpc = createBatchRpc(), gasRpc = createRouteGasRpc();
const header = await rpc('eth_getBlockByNumber', ['finalized', false]), pin = { blockHash: header.hash, requireCanonical: true };
await verifyMulticall(rpc, pin);
// Reads made by the batch contract must match the same reads made directly.
const same = async calls => {
  const batched = await readBatched(rpc, calls, pin);
  for (const [i, call] of calls.entries()) assert.equal(await rpc('eth_call', [call, pin]), batched[i]);
  return batched;
};
const venues = Object.entries(MARKET_VENUES);
const pools = (await same(venues.map(([, v]) => ({ to: v.factory, data: `0xe6a43905${addressWord(usdc)}${addressWord(weth)}` }))))
  .map(value => `0x${value.slice(26)}`);
const reserves = await same(pools.map(to => ({ to, data: '0x0902f1ac' })));
const [reference, ...others] = venues.map(([venue, { feeBps }], i) => {
  const [baseReserve, quoteReserve] = words(reserves[i], 3);
  return { venue, feeBps, address: pools[i], baseToken: usdc, quoteToken: weth, baseReserve, quoteReserve };
});
const market = { blockHash: header.hash, gas: { baseFeePerGasWei: BigInt(header.baseFeePerGas) }, pools: [reference, ...others] };
// The modeled output must be accepted and one unit more refused, or the venue charges another fee.
const checkFee = async (buy, sell) => {
  const inputQuote = (buy.quoteReserve < sell.quoteReserve ? buy.quoteReserve : sell.quoteReserve) / 100n;
  const baseOut = amountOut(inputQuote, buy.quoteReserve, buy.baseReserve, buy.feeBps);
  const outputQuote = amountOut(baseOut, sell.baseReserve, sell.quoteReserve, sell.feeBps);
  const route = { quoteToken: weth, buyPool: buy.address, sellPool: sell.address, inputQuote, baseOut, outputQuote };
  assert.equal((await measureRouteGas(gasRpc, route, market)).status, 'measured', sell.venue);
  assert.equal((await measureRouteGas(gasRpc, { ...route, outputQuote: outputQuote + 1n }, market)).stage, 3, sell.venue);
  console.log(JSON.stringify({ venue: sell.venue, feeBps: sell.feeBps, inputQuote: inputQuote.toString() }));
};
for (const venue of others) await checkFee(reference, venue);
await checkFee(others[0], reference);
console.log(JSON.stringify({ status: 'pass', blockHash: header.hash }));
