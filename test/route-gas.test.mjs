import test from 'node:test';
import assert from 'node:assert/strict';
import { TRADER, createRouteGasRpc, measureRouteGas } from '../packages/adapters/route-gas.mjs';
import { searchDiscoveredMarket, summarizeScenario } from '../packages/lxr/discovery-search.mjs';
import { QUOTE_TOKENS } from '../packages/lxr/discovery.mjs';

const [weth, usdc] = QUOTE_TOKENS.map(q => q.address), now = 1_800_000_000_000;
const address = n => `0x${n.toString(16).padStart(40, '0')}`, hash = `0x${'a'.repeat(64)}`;
const E = 10n ** 18n, enc = (...values) => `0x${values.map(v => v.toString(16).padStart(64, '0')).join('')}`;
const pool = (n, venue, baseReserve) => ({ address: address(n), venue, chainId: 1, model: 'constant-product', feeBps: 30,
  baseToken: address(1), quoteToken: weth, baseDecimals: 18, quoteDecimals: 18, baseReserve, quoteReserve: 1000n * E,
  blockNumber: 100, blockHash: hash, finality: 'finalized', observedAtMs: now, tokenChecksPassed: null });
const snapshot = () => ({ chainId: 1, blockNumber: 100, blockHash: hash, capturedAtMs: now,
  gas: { blockNumber: 100, blockHash: hash, baseFeePerGasWei: 10n ** 9n },
  pools: [pool(800, 'uniswap-v2', 1000n * E), pool(801, 'sushiswap-v2', 900n * E)] });
const route = { quoteToken: weth, buyPool: address(800), sellPool: address(801), inputQuote: 100n, baseOut: 99n, outputQuote: 98n };
const reply = (changes = {}, block = {}) => async () => [{ parentHash: hash, ...block,
  calls: [{ status: '0x1', gasUsed: '0x21000', returnData: enc(4n, 98n), ...changes }] }];

test('gas is taken only from a completed simulation on the pinned block', async () => {
  let sent;
  const result = await measureRouteGas(async (method, params) => { sent = { method, params }; return reply()(); }, route, snapshot());
  assert.deepEqual(result, { status: 'measured', gasUnits: 0x21000n });
  assert.equal(sent.method, 'eth_simulateV1');
  assert.deepEqual(sent.params[1], { blockHash: hash, requireCanonical: true });
  const status = async rpc => (await measureRouteGas(rpc, route, snapshot())).status;
  for (const rpc of [async () => { throw new Error('unsupported'); }, async () => null, reply({ status: '0x0' }),
    reply({}, { parentHash: `0x${'b'.repeat(64)}` }), reply({ gasUsed: '0x1' }), reply({ gasUsed: '0xffffffff' }),
    reply({ returnData: '0x' }), reply({ returnData: enc(1n, 0n) }), reply({ returnData: enc(9n, 98n) })]) {
    assert.equal(await status(rpc), 'unavailable');
  }
  for (const returnData of [enc(2n, 0n), enc(3n, 0n), enc(4n, 97n)]) assert.equal(await status(reply({ returnData })), 'route-failed');
  await assert.rejects(measureRouteGas(reply(), { ...route, quoteToken: address(5) }, snapshot()), /Invalid gas route/);
});

test('the simulated trade pays a real gas price, because a token can detect a free one', async () => {
  let sent = null;
  const capture = async (method, params) => { [sent] = params[0].blockStateCalls; return reply()(); };
  await measureRouteGas(capture, route, snapshot());
  const [call] = sent.calls;
  // The pinned 1 gwei base fee plus the assumed 1 gwei priority fee.
  assert.equal(BigInt(call.gasPrice), 2n * 10n ** 9n);
  assert.equal(BigInt(sent.blockOverrides.baseFeePerGas), 10n ** 9n);
  // The imaginary sender can pay for all of it, so a failure comes from the trade.
  assert.ok(BigInt(sent.stateOverrides[call.from].balance) >= BigInt(call.gas) * BigInt(call.gasPrice));
  sent = null;
  const unpriced = snapshot(); unpriced.gas.baseFeePerGasWei = null;
  assert.equal((await measureRouteGas(capture, route, unpriced)).status, 'unavailable');
  assert.equal(sent, null);
});

test('the simulation transport accepts only the reviewed probe', async () => {
  const requests = [];
  const rpc = createRouteGasRpc({ pause: async () => {}, fetchImpl: async (_, { body }) => {
    const { id, params } = JSON.parse(body); requests.push(params);
    return { ok: true, status: 200, json: async () => ({ jsonrpc: '2.0', id, result: await reply()() }) }; } });
  for (const quoteToken of [weth, usdc]) {
    const market = snapshot(); market.pools.forEach(p => { p.quoteToken = quoteToken; });
    assert.equal((await measureRouteGas(rpc, { ...route, quoteToken }, market)).status, 'measured');
  }
  const [body, pin] = requests[0];
  const changed = edit => { const copy = structuredClone(body); edit(copy, copy.blockStateCalls[0], copy.blockStateCalls[0].calls[0]); return copy; };
  const bad = [[changed((b, s) => { s.stateOverrides[TRADER].code = '0x00'; }), pin], [changed((b, s) => { s.stateOverrides[address(7)] = { balance: '0x1' }; }), pin],
    [changed((b, s, c) => { c.to = address(7); }), pin], [changed((b, s, c) => { c.value = '0x1'; }), pin],
    [changed((b, s, c) => { c.gasPrice = '0x0'; }), pin], [changed((b, s, c) => { delete c.gasPrice; }), pin],
    [changed((b, s) => { delete s.blockOverrides; }), pin], [changed((b, s) => { s.blockOverrides.time = '0x1'; }), pin],
    [changed((b, s, c) => { c.data = `0xa9059cbb${c.data.slice(10)}`; }), pin], [changed((b, s) => { s.calls.push(s.calls[0]); }), pin],
    [body, 'latest'], [body, { blockHash: hash, requireCanonical: false }], [undefined, pin]];
  for (const params of bad) await assert.rejects(rpc('eth_simulateV1', params), /Only the pinned/);
  await assert.rejects(rpc('eth_sendRawTransaction', ['0x00']), /Only the pinned/);
  assert.equal(requests.length, 2);
});

test('simulated gas replaces the assumption, and a failed route shows no net', () => {
  const run = routeGas => { const market = { ...snapshot(), routeGas }; const found = searchDiscoveredMarket(market, now);
    return { found, scenario: summarizeScenario(found.sizing, routeGas) }; };
  const assumed = run(undefined).scenario, simulated = run({ status: 'measured', gasUnits: 150000n }).scenario;
  assert.equal(assumed.gasUnits, 300000n);
  assert.ok(assumed.reasons.includes('GAS_UNITS_ASSUMED'));
  assert.equal(simulated.gasUnits, 150000n);
  assert.equal(simulated.gasUnitsSource, 'simulated-route');
  assert.ok(simulated.reasons.includes('GAS_UNITS_SIMULATED') && !simulated.reasons.includes('GAS_UNITS_ASSUMED'));
  assert.equal(simulated.inputQuote, assumed.inputQuote);
  assert.equal(simulated.netQuote - assumed.netQuote, assumed.gasQuote - simulated.gasQuote);
  const fallback = run({ status: 'unavailable', gasUnits: null }).scenario;
  assert.equal(fallback.gasUnits, 300000n);
  assert.ok(fallback.reasons.includes('GAS_SIMULATION_UNAVAILABLE'));
  const failed = run({ status: 'route-failed', gasUnits: null });
  assert.equal(failed.found.sizing.bestScenario, null);
  assert.equal(failed.scenario.status, 'route-failed');
  assert.equal(failed.scenario.netQuote, null);
  assert.ok(failed.scenario.reasons.includes('ROUTE_SIMULATION_FAILED'));
});
