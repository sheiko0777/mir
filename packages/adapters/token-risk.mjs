import { readFileSync } from 'node:fs';
import { createGuardedRpc, addressWord, quantity, words, VENUES } from './uniswap-v2.mjs';
import { GAS_ASSUMPTIONS, WETH } from '../lxr/costs.mjs';
import { QUOTE_TOKENS } from '../lxr/discovery.mjs';
import { assessTokenRisk } from '../risk/index.mjs';

const { runtimeBytecode: PROBE_CODE } = JSON.parse(readFileSync(new URL('../risk/trade-probe.json', import.meta.url), 'utf8'));
// Arbitrary address with no key or deployed code; it exists only inside a simulated call.
export const PROBE = '0x4d4952546f6b656e5269736b50726f6265000001';
export const ROUTERS = Object.freeze({
  'uniswap-v2': '0x7a250d5630b4cf539739df2c5dacb4c659f2488d',
  'sushiswap-v2': '0xd9e1ce17f2641f24ae83637ab66a2cca9c378b9f'
});
const ZERO = `0x${'0'.repeat(40)}`;
const BURN = [ZERO, '0x000000000000000000000000000000000000dead'];
const MAX_TRADE = 10n ** 17n;
const SLOTS = {
  'eip1967': '0x360894a13ba1a3210667c828492db98dca3e2076cc3735a920a3ca505d382bbc',
  'openzeppelin-legacy': '0x7050c9e0f4ca769c69bd3a8ef740bc37934f8e2c036e5a723fd8ee048ed3f8c3',
  'eip1822': '0xc5f16f0fcc639fa48a6947836d9850f504798523bf8c9a3a87d5876cf622bcf7',
  'eip1967-beacon': '0xa3f0ad74e5423aebfd80d3ef4346578335a9a72aeaee59ff6cb3582b35133d50'
};
const reads = new Map([['0x8da5cb5b', 10], ['0x18160ddd', 10], ['0x70a08231', 74], ['0xe6a43905', 138],
  ['0x0dfe1681', 10], ['0x0902f1ac', 10], ['0x5c60da1b', 10]]);
const address = /^0x[0-9a-f]{40}$/;
const clonePattern = /^0x363d3d373d3d3d363d73([0-9a-f]{40})5af43d82803e903d91602b57fd5bf3/;
const hex = value => `0x${value.toString(16)}`;
const GAS_LIMIT = 10_000_000n;
// The trade pays a real gas price: a node charges nothing by default, and some tokens allow only free sales.
export function tradeProbe(router, token, value, gasPrice) {
  return [{ from: PROBE, to: PROBE, value: hex(value), gas: hex(GAS_LIMIT), gasPrice: hex(gasPrice),
    data: `0xe182a503${[router, WETH, token].map(addressWord).join('')}` },
  { [PROBE]: { code: PROBE_CODE, balance: hex(value + GAS_LIMIT * gasPrice) } }];
}

function validateRiskRead(method, params) {
  if (method === 'eth_chainId' || method === 'eth_getBlockByNumber') return;
  const pin = params[method === 'eth_getStorageAt' ? 2 : 1];
  const pinned = /^0x[0-9a-f]{64}$/.test(pin?.blockHash) && pin.requireCanonical === true && Object.keys(pin).length === 2;
  let valid = false;
  if (method === 'eth_getCode') valid = params.length === 2 && address.test(params[0]);
  if (method === 'eth_getStorageAt') valid = params.length === 3 && address.test(params[0]) && Object.values(SLOTS).includes(params[1]);
  if (method === 'eth_call') {
    const [call, , override] = params;
    if (params.length === 2) {
      valid = Object.keys(call).length === 2 && address.test(call.to) && /^0x[0-9a-f]+$/.test(call.data) &&
        reads.get(call.data.slice(0, 10)) === call.data.length;
    } else {
      // The single permitted override adds the reviewed probe; no existing account or token state is altered.
      const positive = value => /^0x[1-9a-f][0-9a-f]{0,31}$/.test(value);
      valid = params.length === 3 && positive(call.value) && BigInt(call.value) <= MAX_TRADE && positive(call.gasPrice) &&
        /^0x[0-9a-f]{200}$/.test(call.data) && Object.values(ROUTERS).some(router => JSON.stringify([call, override]) ===
          JSON.stringify(tradeProbe(router, `0x${call.data.slice(-40)}`, BigInt(call.value), BigInt(call.gasPrice))));
    }
  }
  if (!valid || !pinned) throw new Error('Only pinned, allowlisted token risk reads are permitted');
}

export const createRiskRpc = options => createGuardedRpc(validateRiskRead, options);

// With `block`, evidence is read at that exact block instead of the current finalized one.
export async function collectTokenEvidence(rpc, token, { nowMs = Date.now(), block = null } = {}) {
  if (!address.test(token) || token === WETH || BURN.includes(token)) throw new Error('Use a lowercase token address other than WETH');
  if (await rpc('eth_chainId') !== '0x1') throw new Error('Expected Ethereum mainnet');
  const header = await rpc('eth_getBlockByNumber', [block ? hex(block.number) : 'finalized', false]);
  if (!/^0x[0-9a-f]{64}$/.test(header?.hash)) throw new Error('Finalized block unavailable');
  if (block && header.hash !== block.hash) throw new Error('Requested block is no longer canonical');
  const observedAtMs = quantity(header.timestamp) * 1000;
  if (nowMs < observedAtMs || nowMs - observedAtMs > 30 * 60_000) throw new Error('Finalized block timestamp is stale or in the future');
  const gasPrice = BigInt(quantity(header.baseFeePerGas)) + GAS_ASSUMPTIONS.priorityFeeWei;
  const pin = { blockHash: header.hash, requireCanonical: true };
  const codeAt = async target => {
    const code = await rpc('eth_getCode', [target, pin]);
    if (typeof code !== 'string' || !/^0x(?:[0-9a-f]{2})*$/.test(code)) throw new Error('Invalid code response');
    return code;
  };
  // A token controls its own replies: a revert or malformed answer is null, while transport failure aborts.
  const tryWords = async (to, data, count = 1) => {
    let result;
    try { result = await rpc('eth_call', [{ to, data }, pin]); }
    catch (error) { if (error.reverted) return null; throw error; }
    try { return words(result, count); } catch { return null; }
  };
  const toAddress = value => value !== null && value !== undefined && value < 2n ** 160n ? `0x${value.toString(16).padStart(40, '0')}` : null;
  const balance = async (asset, holder) => (await tryWords(asset, `0x70a08231${addressWord(holder)}`))?.[0] ?? null;

  const code = await codeAt(token);
  let proxy = null;
  const clone = code.match(clonePattern);
  if (clone) proxy = { kind: 'eip1167-clone', implementation: `0x${clone[1]}` };
  else if (code !== '0x') {
    for (const [kind, slot] of Object.entries(SLOTS)) {
      const [value] = words(await rpc('eth_getStorageAt', [token, slot, pin]), 1);
      if (!value) continue;
      let implementation = toAddress(value);
      if (implementation && kind === 'eip1967-beacon') implementation = toAddress((await tryWords(implementation, '0x5c60da1b'))?.[0]);
      proxy = { kind, implementation };
      break;
    }
  }
  const implementationCode = proxy?.implementation ? await codeAt(proxy.implementation) : null;

  const ownerAddress = toAddress((await tryWords(token, '0x8da5cb5b'))?.[0]);
  const owner = { state: ownerAddress === null ? 'unreadable' : BURN.includes(ownerAddress) ? 'renounced' : 'held', address: ownerAddress };
  const ownerHolders = owner.state === 'held' && ownerAddress !== token ? [ownerAddress] : [];
  owner.balance = ownerHolders.length ? await balance(token, ownerAddress) : null;
  const selfBalance = await balance(token, token);
  const totalSupply = (await tryWords(token, '0x18160ddd'))?.[0] ?? null;

  const pools = [];
  for (const [venue, factory] of Object.entries(VENUES)) {
    const pair = toAddress((await tryWords(factory, `0xe6a43905${addressWord(token)}${addressWord(WETH)}`))?.[0]);
    if (pair === null) throw new Error('Factory pair lookup failed');
    if (pair === ZERO) continue;
    // The pair is factory code, so a missing answer here is a source failure rather than token behavior.
    const must = value => { if (value === null) throw new Error('Pool read failed'); return value; };
    const token0 = toAddress(must(await tryWords(pair, '0x0dfe1681'))[0]);
    const [reserve0, reserve1] = must(await tryWords(pair, '0x0902f1ac', 3));
    const [lpSupply] = must(await tryWords(pair, '0x18160ddd'));
    const sum = async holders => {
      let total = 0n;
      for (const holder of holders) total += must(await balance(pair, holder));
      return total;
    };
    pools.push({ venue, address: pair, wethReserve: token0 === WETH ? reserve0 : reserve1,
      tokenReserve: token0 === WETH ? reserve1 : reserve0, lpSupply, lpBurned: await sum(BURN), 
      lpOwner: await sum(ownerHolders), lpToken: await sum([token]) });
  }

  const deepest = pools.reduce((best, p) => !best || p.wethReserve > best.wethReserve ? p : best, null);
  // Trading at most 0.1% of the pool keeps price impact out of the measured loss.
  const amountIn = deepest ? [deepest.wethReserve / 1000n, MAX_TRADE].reduce((a, b) => a < b ? a : b) : 0n;
  let simulation = null;
  if (amountIn > 0n) {
    const [call, override] = tradeProbe(ROUTERS[deepest.venue], token, amountIn, gasPrice);
    try {
      const result = words(await rpc('eth_call', [call, pin, override]), 5);
      if (result[0] <= 5n) {
        simulation = { venue: deepest.venue, amountIn, stage: Number(result[0]), quotedBuy: result[1], received: result[2],
          quotedSell: result[3], returned: result[4] };
      }
    } catch (error) { if (!error.reverted && error.message !== 'Invalid ABI response') throw error; }
  }
  const confirmed = await rpc('eth_getBlockByNumber', [header.number, false]);
  if (confirmed?.hash !== header.hash) throw new Error('Canonical block changed during collection');
  return { token, blockNumber: quantity(header.number), blockHash: header.hash, observedAtMs, capturedAtMs: nowMs,
    code, proxy, implementationCode, owner, totalSupply, selfBalance, pools, simulation };
}

// Checks every non-reference token in a discovery report at the report's own block.
export async function assessReportTokens(rpc, report, { clock = Date.now, concurrency = 3 } = {}) {
  const block = { number: report.blockNumber, hash: report.blockHash };
  const reference = new Set(QUOTE_TOKENS.map(q => q.address));
  const tokens = [...new Set([...report.discoveries, ...report.followUps, ...(report.marketPairs ?? [])]
    .flatMap(entry => entry.tokens ?? [entry.baseToken, entry.quoteToken]))].filter(token => !reference.has(token));
  const results = new Array(tokens.length);
  let next = 0;
  const worker = async () => {
    while (next < tokens.length) {
      const index = next++, token = tokens[index];
      try { results[index] = { status: 'assessed', ...assessTokenRisk(await collectTokenEvidence(rpc, token, { nowMs: clock(), block })) }; }
      // One unreadable token must not discard the scan, and must not look checked either.
      catch { results[index] = { status: 'unavailable', token, reason: 'RISK_READ_FAILED' }; }
    }
  };
  await Promise.all(Array.from({ length: concurrency }, worker));
  return results;
}
