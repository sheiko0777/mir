import { readFileSync } from 'node:fs';
import { createGuardedRpc, addressWord, words } from './uniswap-v2.mjs';
import { QUOTE_TOKENS } from '../lxr/discovery.mjs';
import { GAS_ASSUMPTIONS } from '../lxr/costs.mjs';

const { runtimeBytecode: CODE } = JSON.parse(readFileSync(new URL('./route-gas-probe.json', import.meta.url), 'utf8'));
// Arbitrary addresses with no key or deployed code; they exist only inside a simulation.
export const TRADER = '0x4d4952526f75746547617350726f626500000001';
const SENDER = '0x4d4952526f75746547617350726f626500000002';
// keccak256(TRADER . balance mapping slot): WETH keeps balances at slot 3, USDC at slot 9.
const BALANCE_SLOTS = {
  [QUOTE_TOKENS[0].address]: '0x35488396d6645d8941485cd7d61d0262215a08a7786930869161cc30992d15b9',
  [QUOTE_TOKENS[1].address]: '0xac0aa170ce0133f7c98eb07c9001aa2253b363f5f92773eddd7036a055ad2707'
};
const FUNDS = 2n ** 96n;
const GAS_LIMIT = 10_000_000n;
const address = /^0x[0-9a-f]{40}$/;
const uint = value => value.toString(16).padStart(64, '0');
const hex = value => `0x${value.toString(16)}`;
const SELECTOR = '0xe3e7840b';

// The trade pays the scenario's own gas price. A node charges nothing by default, and some tokens
// check for that: they trade freely in a simulation and block the same trade when gas is paid.
function simulation(quoteToken, data, baseFee) {
  return { blockStateCalls: [{ blockOverrides: { baseFeePerGas: hex(baseFee) },
    stateOverrides: { [TRADER]: { code: CODE }, [SENDER]: { balance: hex(FUNDS) },
      [quoteToken]: { stateDiff: { [BALANCE_SLOTS[quoteToken]]: `0x${uint(FUNDS)}` } } },
    calls: [{ from: SENDER, to: TRADER, gas: hex(GAS_LIMIT), gasPrice: hex(baseFee + GAS_ASSUMPTIONS.priorityFeeWei), data }] }],
  validation: false };
}

// Only the reviewed probe, holding an imaginary quote balance, may be simulated on a pinned block.
function validateSimulation(method, params) {
  const [body, pin] = params;
  const [block] = body?.blockStateCalls ?? [];
  const data = block?.calls?.[0]?.data, baseFee = block?.blockOverrides?.baseFeePerGas;
  const quoteToken = Object.keys(BALANCE_SLOTS).find(token => typeof data === 'string' && data.startsWith(SELECTOR + addressWord(token)));
  if (method !== 'eth_simulateV1' || params.length !== 2 || !quoteToken || !/^0x[0-9a-f]{456}$/.test(data) ||
      !/^0x(?:0|[1-9a-f][0-9a-f]{0,31})$/.test(baseFee) ||
      JSON.stringify(body) !== JSON.stringify(simulation(quoteToken, data, BigInt(baseFee))) ||
      !/^0x[0-9a-f]{64}$/.test(pin?.blockHash) || pin.requireCanonical !== true || Object.keys(pin).length !== 2) {
    throw new Error('Only the pinned route gas simulation is permitted');
  }
}
export const createRouteGasRpc = options => createGuardedRpc(validateSimulation, options);

// Gas used by one transaction that buys on `route.buyPool` and sells on `route.sellPool`.
export async function measureRouteGas(rpc, route, snapshot) {
  const { quoteToken, buyPool, sellPool, inputQuote, baseOut, outputQuote } = route;
  const pool = snapshot.pools.find(p => p.address === buyPool);
  const baseToken = pool?.baseToken === quoteToken ? pool.quoteToken : pool?.baseToken;
  if (!BALANCE_SLOTS[quoteToken] || ![baseToken, buyPool, sellPool].every(a => address.test(a))) throw new Error('Invalid gas route');
  const data = SELECTOR + [quoteToken, buyPool, sellPool].map(addressWord).join('') +
    [inputQuote, baseOut, outputQuote, baseToken < quoteToken ? 1n : 0n].map(uint).join('');
  const unavailable = { status: 'unavailable', gasUnits: null };
  const baseFee = snapshot.gas?.baseFeePerGasWei;
  if (typeof baseFee !== 'bigint') return unavailable;
  let result;
  try { result = await rpc('eth_simulateV1', [simulation(quoteToken, data, baseFee), { blockHash: snapshot.blockHash, requireCanonical: true }]); }
  // The provider may not offer this method; the caller then keeps its labelled assumption.
  catch { return unavailable; }
  const [block] = Array.isArray(result) && result.length === 1 ? result : [];
  const [call] = block?.calls?.length === 1 ? block.calls : [];
  if (block?.parentHash !== snapshot.blockHash || call?.status !== '0x1' || !/^0x[1-9a-f][0-9a-f]{0,7}$/.test(call.gasUsed)) return unavailable;
  let stage, received;
  try { [stage, received] = words(call.returnData, 2); } catch { return unavailable; }
  const gasUnits = BigInt(call.gasUsed);
  // Stage 1 means the imaginary balance was not accepted, which says nothing about the route.
  if (stage < 2n || stage > 4n || gasUnits < 21000n || gasUnits > GAS_LIMIT) return unavailable;
  if (stage !== 4n || received !== outputQuote) return { status: 'route-failed', gasUnits: null, stage: Number(stage) };
  return { status: 'measured', gasUnits };
}
