import test from 'node:test';
import assert from 'node:assert/strict';
import { assessTokenRisk, scanBytecode } from '../packages/risk/index.mjs';
import { assessReportTokens, collectTokenEvidence, createRiskRpc, PROBE, ROUTERS } from '../packages/adapters/token-risk.mjs';
import { VENUES } from '../packages/adapters/uniswap-v2.mjs';
import { WETH } from '../packages/lxr/costs.mjs';

const TOKEN = `0x${'11'.repeat(20)}`, OWNER = `0x${'22'.repeat(20)}`, PAIR = `0x${'33'.repeat(20)}`, LOGIC = `0x${'44'.repeat(20)}`;
const HASH = `0x${'ab'.repeat(32)}`, NOW = 1_800_000_000_000;
const EIP1967 = '0x360894a13ba1a3210667c828492db98dca3e2076cc3735a920a3ca505d382bbc';
const enc = (...values) => `0x${values.map(v => BigInt(v).toString(16).padStart(64, '0')).join('')}`;
const plainCode = '0x6080604052';
const E = 10n ** 18n;

const evidence = (changes = {}) => ({ token: TOKEN, blockNumber: 1, blockHash: HASH, observedAtMs: NOW, capturedAtMs: NOW,
  code: plainCode, proxy: null, implementationCode: null, owner: { state: 'renounced', address: null, balance: null },
  totalSupply: 1000n * E, selfBalance: 0n,
  pools: [{ venue: 'uniswap-v2', address: PAIR, wethReserve: 100n * E, tokenReserve: E, lpSupply: 10000n, lpBurned: 10000n, lpOwner: 0n, lpToken: 0n }],
  simulation: { stage: 5, quotedBuy: 10000n, received: 10000n, quotedSell: 10000n, returned: 10000n }, ...changes });
const check = (report, id) => report.checks.find(c => c.id === id);
const pool = changes => [{ ...evidence().pools[0], ...changes }];
const simulation = changes => ({ simulation: { ...evidence().simulation, ...changes } });

test('no failures still leaves the result incomplete, never safe', () => {
  const report = assessTokenRisk(evidence());
  assert.equal(report.level, 'INCOMPLETE');
  assert.equal(report.counts.fail, 0);
  assert.equal(check(report, 'TOKEN_AGE').status, 'unknown');
});

test('blocked sales and extreme taxes are high risk; moderate taxes are elevated', () => {
  const cases = [[{ stage: 4, returned: 0n }, 'HIGH', 'SELL_REVERTED'], [{ returned: 100n }, 'HIGH', 'EXTREME_TRANSFER_LOSS'],
    [{ quotedSell: 0n, returned: 0n }, 'HIGH', 'EXTREME_TRANSFER_LOSS'], [{ received: 9000n }, 'ELEVATED', 'TRANSFER_LOSS'],
    [{ returned: 9900n }, 'ELEVATED', 'TRANSFER_LOSS'], [{ returned: 9901n }, 'INCOMPLETE', 'ROUND_TRIP_COMPLETED']];
  for (const [change, level, reason] of cases) {
    const report = assessTokenRisk(evidence(simulation(change)));
    assert.equal(report.level, level, reason);
    assert.equal(check(report, 'BUY_SELL_SIMULATION').reason, reason);
  }
});

test('an unfinished simulation is unknown rather than a pass', () => {
  for (const [stage, reason] of ['NO_QUOTE', 'BUY_REVERTED', 'BUY_RETURNED_NOTHING', 'APPROVE_REVERTED'].entries()) {
    const result = check(assessTokenRisk(evidence(simulation({ stage }))), 'BUY_SELL_SIMULATION');
    assert.deepEqual([result.status, result.reason], ['unknown', reason]);
  }
  assert.equal(check(assessTokenRisk(evidence({ simulation: null })), 'BUY_SELL_SIMULATION').reason, 'SIMULATION_UNAVAILABLE');
  assert.equal(check(assessTokenRisk(evidence({ simulation: null, pools: [] })), 'BUY_SELL_SIMULATION').reason, 'NO_SUPPORTED_WETH_POOL');
});

test('bytecode scan ignores push data and compiler metadata', () => {
  assert.ok(scanBytecode('0x6340c10f19').selectors.has('40c10f19'));
  const inPushData = scanBytecode('0x656340c10f19f4');
  assert.equal(inPushData.selectors.size, 0);
  assert.equal(inPushData.delegates, false);
  assert.equal(scanBytecode('0x6080f4').delegates, true);
  assert.equal(scanBytecode('0x6080a1f4f40003').delegates, false);
  assert.throws(() => scanBytecode('0x1'));
});

test('privileged functions depend on who controls them, and proxies are read through', () => {
  const code = '0x6340c10f19638456cb59', held = { state: 'held', address: OWNER, balance: 0n };
  assert.equal(check(assessTokenRisk(evidence({ code, owner: held })), 'POWER_MINT').status, 'fail');
  assert.equal(check(assessTokenRisk(evidence({ code, owner: held })), 'POWER_PAUSE').status, 'fail');
  assert.equal(check(assessTokenRisk(evidence({ code })), 'POWER_MINT').status, 'unknown');
  const proxied = assessTokenRisk(evidence({ owner: held, proxy: { kind: 'eip1967', implementation: LOGIC }, implementationCode: code }));
  assert.equal(check(proxied, 'POWER_MINT').status, 'fail');
  assert.equal(check(proxied, 'UPGRADEABILITY').status, 'fail');
  const hidden = assessTokenRisk(evidence({ proxy: { kind: 'eip1967-beacon', implementation: null } }));
  assert.equal(check(hidden, 'POWER_MINT').reason, 'IMPLEMENTATION_UNAVAILABLE');
  assert.equal(assessTokenRisk(evidence({ code: '0x' })).level, 'HIGH');
  assert.equal(assessTokenRisk(evidence({ code: `0xef0100${'44'.repeat(20)}` })).level, 'HIGH');
});

test('liquidity custody separates burned, owner-held, token-held and unidentified shares', () => {
  const cases = [[{ lpBurned: 9500n }, 'pass', 'LP_BURNED'], [{ lpBurned: 9000n, lpOwner: 1000n }, 'fail', 'LP_HELD_BY_OWNER'],
    [{ lpBurned: 0n, lpToken: 9940n }, 'unknown', 'LP_HELD_BY_TOKEN_CONTRACT'], [{ lpBurned: 0n }, 'unknown', 'LP_HOLDERS_UNIDENTIFIED'],
    [{ lpSupply: 0n }, 'unknown', 'LP_SUPPLY_EMPTY']];
  for (const [change, status, reason] of cases) {
    const result = check(assessTokenRisk(evidence({ pools: pool(change) })), 'LP_CUSTODY');
    assert.deepEqual([result.status, result.reason], [status, reason]);
  }
  assert.equal(check(assessTokenRisk(evidence({ pools: pool({ wethReserve: E }) })), 'LIQUIDITY_DEPTH').status, 'fail');
  const rich = assessTokenRisk(evidence({ owner: { state: 'held', address: OWNER, balance: 100n * E } }));
  assert.equal(check(rich, 'HOLDER_CONCENTRATION').reason, 'OWNER_HOLDS_SUPPLY');
});

function mockRpc(changes = {}) {
  const calls = [];
  const rpc = async (method, params = []) => {
    calls.push({ method, params });
    const special = changes.on?.(method, params, calls);
    if (special !== undefined) return special;
    if (method === 'eth_chainId') return '0x1';
    if (method === 'eth_getBlockByNumber') return { number: '0x10', hash: HASH, timestamp: `0x${(NOW / 1000 - 60).toString(16)}`, baseFeePerGas: '0x3b9aca00' };
    if (method === 'eth_getCode') return plainCode;
    if (method === 'eth_getStorageAt') return enc(0);
    const [{ to, data }] = params;
    if (to === PROBE) return enc(5, 1000, 1000, 990, 990);
    if (data.startsWith('0xe6a43905')) return enc(to === VENUES['uniswap-v2'] ? PAIR : 0);
    return { '0x8da5cb5b': enc(OWNER), '0x18160ddd': enc(10000), '0x70a08231': enc(5), '0x0dfe1681': enc(WETH),
      '0x0902f1ac': enc(50n * E, 7, 0) }[data.slice(0, 10)];
  };
  return { rpc, calls };
}
const reverted = () => { throw Object.assign(new Error('RPC response failed validation'), { reverted: true }); };

test('collector pins every state read to one finalized block and simulates against the deepest pool', async () => {
  const { rpc, calls } = mockRpc();
  const result = await collectTokenEvidence(rpc, TOKEN, { nowMs: NOW });
  assert.deepEqual(result.owner, { state: 'held', address: OWNER, balance: 5n });
  assert.equal(result.pools.length, 1);
  assert.equal(result.pools[0].wethReserve, 50n * E);
  assert.equal(result.pools[0].lpBurned, 10n);
  assert.equal(result.simulation.amountIn, 5n * 10n ** 16n);
  assert.equal(result.simulation.stage, 5);
  for (const { method, params } of calls.filter(c => !['eth_chainId', 'eth_getBlockByNumber'].includes(c.method))) {
    assert.deepEqual(params[method === 'eth_getStorageAt' ? 2 : 1], { blockHash: HASH, requireCanonical: true });
  }
});

test('the trade is simulated at a real gas price, because a token can allow only free sales', async () => {
  const { rpc, calls } = mockRpc();
  await collectTokenEvidence(rpc, TOKEN, { nowMs: NOW });
  const [call, , override] = calls.find(c => c.params[0]?.to === PROBE).params;
  // The pinned 1 gwei base fee plus the assumed 1 gwei priority fee.
  assert.equal(BigInt(call.gasPrice), 2n * 10n ** 9n);
  // The probe holds the trade and its gas, so a failed sale is the token's doing.
  assert.equal(BigInt(override[PROBE].balance), BigInt(call.value) + BigInt(call.gas) * BigInt(call.gasPrice));
  const unpriced = mockRpc({ on: m => m === 'eth_getBlockByNumber' ? { number: '0x10', hash: HASH, timestamp: `0x${(NOW / 1000 - 60).toString(16)}` } : undefined });
  await assert.rejects(collectTokenEvidence(unpriced.rpc, TOKEN, { nowMs: NOW }), /Invalid RPC quantity/);
});

test('collector resolves proxies and clones to their implementation code', async () => {
  const slot = mockRpc({ on: (m, p) => m === 'eth_getStorageAt' && p[1] === EIP1967 ? enc(LOGIC) : undefined });
  assert.deepEqual((await collectTokenEvidence(slot.rpc, TOKEN, { nowMs: NOW })).proxy, { kind: 'eip1967', implementation: LOGIC });
  const clone = `0x363d3d373d3d3d363d73${LOGIC.slice(2)}5af43d82803e903d91602b57fd5bf3`;
  const cloned = mockRpc({ on: (m, p) => m === 'eth_getCode' && p[0] === TOKEN ? clone : undefined });
  assert.equal((await collectTokenEvidence(cloned.rpc, TOKEN, { nowMs: NOW })).proxy.implementation, LOGIC);
});

test('token misbehavior is recorded, while source failures and reorganizations abort', async () => {
  const odd = mockRpc({ on: (m, p) => m !== 'eth_call' || p[0].to !== TOKEN ? p[0]?.to === PROBE ? reverted() : undefined
    : p[0].data === '0x8da5cb5b' ? reverted() : '0x' });
  const result = await collectTokenEvidence(odd.rpc, TOKEN, { nowMs: NOW });
  assert.equal(result.owner.state, 'unreadable');
  assert.equal(result.totalSupply, null);
  assert.equal(result.simulation, null);
  assert.equal(assessTokenRisk(result).level, 'INCOMPLETE');

  const failing = matches => mockRpc({ on: (m, p) => { if (matches(m, p)) throw new Error('RPC HTTP 503'); } }).rpc;
  await assert.rejects(collectTokenEvidence(failing((m, p) => p[0]?.data === '0x8da5cb5b'), TOKEN, { nowMs: NOW }), /503/);
  await assert.rejects(collectTokenEvidence(failing((m, p) => p[0]?.to === PROBE), TOKEN, { nowMs: NOW }), /503/);
  const reorg = mockRpc({ on: (m, p) => m === 'eth_getBlockByNumber' && p[0] === '0x10' ? { hash: `0x${'cd'.repeat(32)}` } : undefined });
  await assert.rejects(collectTokenEvidence(reorg.rpc, TOKEN, { nowMs: NOW }), /Canonical block changed/);
  await assert.rejects(collectTokenEvidence(mockRpc().rpc, TOKEN, { nowMs: NOW + 3_600_000 }), /stale/);
  await assert.rejects(collectTokenEvidence(mockRpc().rpc, WETH, { nowMs: NOW }), /other than WETH/);
});

test('transport permits only the reviewed probe override and reports reverts separately', async () => {
  let sent = 0;
  const { calls, rpc } = mockRpc();
  await collectTokenEvidence(rpc, TOKEN, { nowMs: NOW });
  const probeCall = calls.find(c => c.params[0]?.to === PROBE).params;
  const guarded = createRiskRpc({ pause: async () => {}, fetchImpl: async (_, { body }) => {
    sent++;
    return Response.json({ jsonrpc: '2.0', id: JSON.parse(body).id, result: '0x' });
  } });
  await guarded('eth_call', probeCall);
  assert.equal(sent, 1);
  const altered = change => { const copy = structuredClone(probeCall); change(copy); return copy; };
  const rejected = [altered(p => { p[2][TOKEN] = { code: '0x00' }; }), altered(p => { p[2][PROBE].code = '0x00'; }),
    altered(p => { p[0].value = '0xde0b6b3a7640000'; }), altered(p => { p[0].from = OWNER; }), altered(p => { p[1] = 'latest'; }),
    altered(p => { p[0].gasPrice = '0x0'; }), altered(p => { delete p[0].gasPrice; }), altered(p => { p[2][PROBE].balance = '0x1'; }),
    altered(p => { p[0].data = p[0].data.replace(ROUTERS['uniswap-v2'].slice(2), OWNER.slice(2)); }),
    [{ to: TOKEN, data: `0xa9059cbb${'0'.repeat(128)}` }, probeCall[1]]];
  for (const params of rejected) await assert.rejects(guarded('eth_call', params), /allowlisted/);
  await assert.rejects(guarded('eth_sendRawTransaction', ['0x00']), /allowlisted/);
  await assert.rejects(guarded('eth_getStorageAt', [TOKEN, '0x0', probeCall[1]]), /allowlisted/);
  assert.equal(sent, 1);

  const answering = error => createRiskRpc({ pause: async () => {}, fetchImpl: async (_, { body }) =>
    Response.json({ jsonrpc: '2.0', id: JSON.parse(body).id, error }) });
  const owner = [{ to: TOKEN, data: '0x8da5cb5b' }, probeCall[1]];
  await assert.rejects(answering({ code: 3, message: 'execution reverted' })('eth_call', owner), e => e.reverted === true);
  await assert.rejects(answering({ code: -32000, message: 'header not found' })('eth_call', owner), e => e.reverted === false);
});

test('report tokens are checked once at the report block, and one failure stays isolated', async () => {
  const other = `0x${'55'.repeat(20)}`, usdc = '0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48';
  const report = { blockNumber: 16, blockHash: HASH, discoveries: [{ tokens: [TOKEN, WETH] }, { baseToken: usdc, quoteToken: other }],
    followUps: [{ tokens: [TOKEN, usdc] }] };
  const swept = await assessReportTokens(mockRpc().rpc, { ...report, discoveries: [], followUps: [], marketPairs: [{ tokens: [TOKEN, WETH] }] }, { clock: () => NOW });
  assert.deepEqual(swept.map(r => r.token), [TOKEN]);
  const { rpc, calls } = mockRpc({ on: (m, p) => { if (m === 'eth_getCode' && p[0] === other) throw new Error('RPC HTTP 503'); } });
  const results = await assessReportTokens(rpc, report, { clock: () => NOW });
  assert.deepEqual(results.map(r => [r.token, r.status]), [[TOKEN, 'assessed'], [other, 'unavailable']]);
  assert.equal(results[0].blockHash, HASH);
  assert.equal(results[1].level, undefined);
  assert.ok(calls.filter(c => c.method === 'eth_getBlockByNumber').every(c => c.params[0] === '0x10'));
  const moved = await assessReportTokens(rpc, { ...report, blockHash: `0x${'cd'.repeat(32)}` }, { clock: () => NOW });
  assert.ok(moved.every(r => r.status === 'unavailable'));
});
