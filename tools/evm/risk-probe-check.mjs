// Live check that the simulation detects known traps: hostile code is overlaid on a real token inside
// eth_call, so the real pool and router are exercised. Nothing is deployed or sent.
import { readFile } from 'node:fs/promises';
import assert from 'node:assert/strict';
import { PUBLIC_RPC, addressWord, words } from '../../packages/adapters/uniswap-v2.mjs';
import { PROBE, ROUTERS } from '../../packages/adapters/token-risk.mjs';
import { WETH } from '../../packages/lxr/costs.mjs';

const json = async path => JSON.parse(await readFile(new URL(path, import.meta.url), 'utf8')).runtimeBytecode;
const probe = await json('../../packages/risk/trade-probe.json'), hostile = await json('contracts/hostile-tokens.json');
// The test contracts use this token's storage layout and its Uniswap V2 pair.
const token = '0x6982508145454ce325ddbe47a25d4ec3d2311933', value = '0x16345785d8a0000';
const rpc = async (method, params) => {
  const response = await fetch(PUBLIC_RPC, { method: 'POST', redirect: 'error', signal: AbortSignal.timeout(15000),
    headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ jsonrpc: '2.0', id: 1, method, params }) });
  const body = await response.json();
  if (!response.ok || body.error) throw new Error(`${method} failed`);
  return body.result;
};
const { hash } = await rpc('eth_getBlockByNumber', ['finalized', false]);
const data = `0xe182a503${[ROUTERS['uniswap-v2'], WETH, token].map(addressWord).join('')}`;
const run = async code => {
  const override = { [PROBE]: { code: probe, balance: value }, ...(code && { [token]: { code } }) };
  const [stage, quotedBuy, received, quotedSell, returned] =
    words(await rpc('eth_call', [{ from: PROBE, to: PROBE, value, data }, { blockHash: hash, requireCanonical: true }, override]), 5);
  const loss = (actual, quoted) => quoted ? Number((quoted - actual) * 10000n / quoted) : null;
  return { stage: Number(stage), buyLossBps: loss(received, quotedBuy), sellLossBps: loss(returned, quotedSell) };
};
const expected = { real: [5, 0, 0], Plain: [5, 0, 0], SellBlocked: [4, 0, 10000], SellTaxed99: [5, 0, 9900],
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
