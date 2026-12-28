import { MARKET_VENUES, addressWord, quantity, words } from './uniswap-v2.mjs';
import { readBatched, verifyMulticall } from './batched-reads.mjs';
import { measureRouteGas } from './route-gas.mjs';
import { QUOTE_TOKENS, analyzeDiscoveredPair } from '../lxr/discovery.mjs';
import { summarizeScenario } from '../lxr/discovery-search.mjs';
import { GAS_ASSUMPTIONS, WETH, deepestWethPool, gasScenario } from '../lxr/costs.mjs';
import { profitableRoutes } from '../lxr/market.mjs';
import { compareSizes } from '../lxr/sizing.mjs';

const BUFFER_BPS = 50;
// Less than any real two-pool trade uses, so no route is dropped before its gas is simulated.
const LEAST_GAS_UNITS = 100_000n;
const MAX_LISTED_POOLS = 50_000;
const hex = value => `0x${value.toString(16)}`;
const toAddress = value => {
  if (value >= 2n ** 160n) throw new Error('Invalid contract address');
  return `0x${value.toString(16).padStart(40, '0')}`;
};

// Every pool pair of one token on two venues, read at one block. Any missing answer stops the sweep,
// because a partial market must not be reported as the whole one.
async function collectMarket(rpc, { blockNumber, blockHash }, nowMs) {
  if (await rpc('eth_chainId') !== '0x1') throw new Error('Expected Ethereum mainnet');
  const header = await rpc('eth_getBlockByNumber', [hex(blockNumber), false]);
  if (header?.hash !== blockHash) throw new Error('Report block is no longer canonical');
  const observedAtMs = quantity(header.timestamp) * 1000;
  if (nowMs < observedAtMs || nowMs - observedAtMs > 30 * 60_000) throw new Error('Report block is stale or in the future');
  const gas = { blockNumber, blockHash, baseFeePerGasWei: BigInt(quantity(header.baseFeePerGas)), source: 'pinned-rpc-header' };
  const pin = { blockHash, requireCanonical: true };
  await verifyMulticall(rpc, pin);
  const read = async (calls, count = 1) => (await readBatched(rpc, calls, pin)).map(value => words(value, count));

  const venues = Object.entries(MARKET_VENUES).map(([venue, { factory, feeBps }]) => ({ venue, factory, feeBps }));
  const counts = await read(venues.map(v => ({ to: v.factory, data: '0x574f2ba3' })));
  venues.forEach((v, i) => { v.pairs = Number(counts[i][0]); });
  // A pair on two venues is on at least one of the smaller ones, so only those are listed in full;
  // the largest is then asked for each pair they hold.
  const [largest, ...smaller] = venues;
  if (smaller.reduce((sum, v) => sum + v.pairs, 0) > MAX_LISTED_POOLS) throw new Error('Too many pools to list');
  const entries = smaller.flatMap(venue => Array.from({ length: venue.pairs }, (_, index) => ({ venue, index })));
  const pools = await read(entries.map(e => ({ to: e.venue.factory, data: `0x1e3dd18b${e.index.toString(16).padStart(64, '0')}` })));
  const addresses = pools.map(([value]) => toAddress(value));
  const tokens = await read(addresses.flatMap(to => [{ to, data: '0x0dfe1681' }, { to, data: '0xd21220a7' }]));
  const pairs = new Map();
  entries.forEach(({ venue }, i) => {
    const [token0, token1] = [tokens[2 * i][0], tokens[2 * i + 1][0]].map(toAddress);
    const quote = QUOTE_TOKENS.find(q => [token0, token1].includes(q.address));
    if (!quote) return;
    const key = `${token0}:${token1}`;
    if (!pairs.has(key)) pairs.set(key, { tokens: [token0, token1], quote, listed: [] });
    pairs.get(key).listed.push({ venue, address: addresses[i] });
  });
  const known = [...pairs.values()];
  const matches = await read(known.map(p => ({ to: largest.factory, data: `0xe6a43905${p.tokens.map(addressWord).join('')}` })));
  known.forEach((pair, i) => { if (matches[i][0]) pair.listed.unshift({ venue: largest, address: toAddress(matches[i][0]) }); });

  const shared = known.filter(p => p.listed.length > 1);
  const reserves = (await read(shared.flatMap(p => p.listed.map(({ address }) => ({ to: address, data: '0x0902f1ac' }))), 3)).values();
  for (const pair of shared) {
    const { tokens: [token0, token1], quote } = pair, quoteIsFirst = token0 === quote.address;
    pair.pools = pair.listed.map(({ venue: { venue, factory, feeBps }, address }) => {
      const [reserve0, reserve1, reserveTimestamp] = reserves.next().value;
      if (reserve0 >= 2n ** 112n || reserve1 >= 2n ** 112n || reserveTimestamp >= 2n ** 32n) throw new Error('Invalid reserve widths');
      const [quoteReserve, baseReserve] = quoteIsFirst ? [reserve0, reserve1] : [reserve1, reserve0];
      return { chainId: 1, address, factory, venue, model: 'constant-product', baseToken: quoteIsFirst ? token1 : token0,
        quoteToken: quote.address, baseDecimals: null, quoteDecimals: quote.decimals, baseReserve, quoteReserve,
        reserveTimestamp: Number(reserveTimestamp), feeBps, blockNumber, blockHash, observedAtMs, capturedAtMs: nowMs,
        finality: 'finalized', tokenChecksPassed: null, source: `ethereum-${venue}-rpc` };
    }).filter(pool => pool.baseReserve && pool.quoteReserve);
  }
  return { snapshot: { chainId: 1, blockNumber, blockHash, capturedAtMs: nowMs, gas }, pin,
    venues: venues.map(({ venue, factory, pairs: count }) => ({ venue, factory, pairs: count })), pairs: shared.filter(p => p.pools.length > 1) };
}

async function sweep(rpc, block, { gasRpc = null, minGapBps = 100, nowMs = Date.now(), maxSimulations = 80 } = {}) {
  const { snapshot, pin, venues, pairs } = await collectMarket(rpc, block, nowMs);
  const usdc = QUOTE_TOKENS.find(q => q.label === 'USDC');
  const conversion = pairs.find(p => p.tokens.includes(WETH) && p.tokens.includes(usdc.address));
  if (!conversion) throw new Error('No WETH/USDC pool to value gas with');
  const gasPool = { ...deepestWethPool(conversion.pools), baseDecimals: usdc.decimals };
  const leastCost = new Map(QUOTE_TOKENS.map(q => [q.address, gasScenario(snapshot, { ...GAS_ASSUMPTIONS, quoteToken: q.address,
    quoteDecimals: q.decimals, gasUnits: LEAST_GAS_UNITS, fxPool: gasPool }).gasQuote]));
  const candidates = pairs.flatMap(pair => profitableRoutes(pair.pools, { bufferBps: BUFFER_BPS, gasQuote: leastCost.get(pair.quote.address) })
    .map(route => ({ pair, route })));
  // Best first, measured in multiples of the gas cost because WETH and USDC amounts cannot be compared directly.
  const weight = (a, b) => a.route.modeledNetQuote * leastCost.get(b.route.quoteToken);
  candidates.sort((a, b) => weight(a, b) > weight(b, a) ? -1 : weight(a, b) < weight(b, a) ? 1 : 0);

  // Reserves only suggest a profit. Each one must then complete as a trade on the real pools and pay its own gas.
  const check = async ({ pair, route }, index) => {
    if (!gasRpc || index >= maxSimulations) return { outcome: 'unverified' };
    const traded = [route.buyPool, route.sellPool].map(address => pair.pools.find(p => p.address === address));
    const routeGas = await measureRouteGas(gasRpc, route, { ...snapshot, pools: traded });
    if (routeGas.status === 'route-failed') return { outcome: 'route-failed', stage: routeGas.stage };
    if (routeGas.status !== 'measured') return { outcome: 'unverified' };
    let decimals;
    try { [decimals] = words(await rpc('eth_call', [{ to: traded[0].baseToken, data: '0x313ce567' }, pin]), 1); }
    catch { return { outcome: 'unverified' }; }
    if (decimals > 255n) return { outcome: 'unverified' };
    const market = { ...snapshot, pools: traded.map(pool => ({ ...pool, baseDecimals: Number(decimals) })) };
    const sizing = compareSizes(market, { ...GAS_ASSUMPTIONS, gasUnits: routeGas.gasUnits, gasUnitsSource: 'simulated-route',
      inputsQuote: [route.inputQuote], fxPool: gasPool, bufferBps: BUFFER_BPS, maxInputBps: null }, nowMs);
    if (!(sizing.bestScenario?.scenarioNetQuote > 0n)) return { outcome: 'below-costs' };
    return { outcome: 'passed', analysis: { ...analyzeDiscoveredPair(market, { minGapBps, nowMs }), netScenario: summarizeScenario(sizing, routeGas) } };
  };
  const results = [];
  let next = 0;
  await Promise.all(Array.from({ length: 4 }, async () => {
    while (next < candidates.length) { const index = next++; results[index] = await check(candidates[index], index); }
  }));
  if ((await rpc('eth_getBlockByNumber', [hex(block.blockNumber), false]))?.hash !== block.blockHash) throw new Error('Canonical block changed during sweep');

  const count = outcome => results.filter(r => r.outcome === outcome).length;
  const paired = candidates.map((candidate, i) => ({ ...candidate, ...results[i] }));
  return {
    market: { status: 'complete', venues, pairsCompared: pairs.length, candidates: candidates.length, routeFailed: count('route-failed'),
      belowCosts: count('below-costs'), unverified: count('unverified'), passed: count('passed'),
      rejected: paired.filter(c => c.outcome !== 'passed').map(({ pair, route, outcome, stage = null }) => ({ tokens: pair.tokens, ...route, outcome, stage })) },
    marketPairs: paired.filter(c => c.outcome === 'passed').map(({ pair, route, analysis }) => ({ id: `1:${route.buyPool}:${route.sellPool}`,
      tokens: pair.tokens, classification: 'MARKET_SWEEP', status: 'unqualified', tokenAge: 'unknown', analysis }))
  };
}

// Compares every WETH and USDC pair that at least two venues hold, at the report's own block.
// A failed sweep keeps the rest of the report, and must not look like a market without opportunities.
export async function sweepMarket(rpc, block, options) {
  try { return await sweep(rpc, block, options); }
  catch (error) { return { market: { status: 'unavailable', reason: error.message }, marketPairs: [] }; }
}
