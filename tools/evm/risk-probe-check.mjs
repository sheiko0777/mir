// Live check that the simulation detects known traps: hostile code is overlaid on a real token inside
// eth_call, so the real pool and router are exercised. Nothing is deployed or sent.
import { readFile } from 'node:fs/promises';
import assert from 'node:assert/strict';
import { PUBLIC_RPC, words } from '../../packages/adapters/uniswap-v2.mjs';
import { ROUTERS, tradeProbe } from '../../packages/adapters/token-risk.mjs';
import { GAS_ASSUMPTIONS } from '../../packages/lxr/costs.mjs';

const { runtimeBytecode: hostile } = JSON.parse(await readFile(new URL('contracts/hostile-tokens.json', import.meta.url), 'utf8'));
// The test contracts use this token's storage layout and its Uniswap V2 pair.
const token = '0x6982508145454ce325ddbe47a25d4ec3d2311933';
const rpc = async (method, params) => {
  const response = await fetch(PUBLIC_RPC, { method: 'POST', redirect: 'error', signal: AbortSignal.timeout(15000),
    headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ jsonrpc: '2.0', id: 1, method, params }) });
  const body = await response.json();
  if (!response.ok || body.error) throw new Error(`${method} failed`);
  return body.result;
};
const { hash, baseFeePerGas } = await rpc('eth_getBlockByNumber', ['finalized', false]);
const [call, override] = tradeProbe(ROUTERS['uniswap-v2'], token, 10n ** 17n, BigInt(baseFeePerGas) + GAS_ASSUMPTIONS.priorityFeeWei);
const run = async code => {
  const [stage, quotedBuy, received, quotedSell, returned] = words(await rpc('eth_call',
    [call, { blockHash: hash, requireCanonical: true }, { ...override, ...(code && { [token]: { code } }) }]), 5);
  const loss = (actual, quoted) => quoted ? Number((quoted - actual) * 10000n / quoted) : null;
  return { stage: Number(stage), buyLossBps: loss(received, quotedBuy), sellLossBps: loss(returned, quotedSell) };
};
const expected = { real: [5, 0, 0], Plain: [5, 0, 0], SellBlocked: [4, 0, 10000], PaidSaleBlocked: [4, 0, 10000], SellTaxed99: [5, 0, 9900],
  BuyTaxed10: [5, 1000, 0], TradingClosed: [1, 10000, null] };
for (const [name, [stage, buy, sell]] of Object.entries(expected)) {
  const result = await run(hostile[name]);
  assert.equal(result.stage, stage, name);
  // Price impact and rounding leave at most a few basis points on taxed trades.
  for (const [actual, wanted] of [[result.buyLossBps, buy], [result.sellLossBps, sell]]) {
    assert.ok(wanted === null ? actual === null : Math.abs(actual - wanted) <= 5, `${name}: ${actual} vs ${wanted}`);
  }
  console.log(JSON.stringify({ name, ...result }));
}
console.log(JSON.stringify({ status: 'pass', blockHash: hash }));
