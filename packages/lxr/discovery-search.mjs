import { QUOTE_TOKENS, analyzeDiscoveredPair } from './discovery.mjs';
import { compareSizes } from './sizing.mjs';
import { GAS_ASSUMPTIONS } from './costs.mjs';

// Research only: retain unsuccessful pairs and never treat unknown costs as zero.
export function searchDiscoveredMarket(snapshot, nowMs = Date.now()) {
  const discovery = analyzeDiscoveredPair(snapshot, { nowMs });
  const first = snapshot.pools[0];
  const quote = QUOTE_TOKENS.find(q => first && [first.baseToken, first.quoteToken].includes(q.address));
  if (!quote || snapshot.pools.length < 2) return { discovery, sizing: null,
    status: !quote ? 'unsupported-or-empty-pair' : 'missing-second-venue' };
  const pools = snapshot.pools.map(pool => pool.quoteToken === quote.address ? { ...pool } : {
    ...pool, baseToken: pool.quoteToken, quoteToken: pool.baseToken,
    baseReserve: pool.quoteReserve, quoteReserve: pool.baseReserve,
    baseDecimals: pool.quoteDecimals, quoteDecimals: pool.baseDecimals,
  });
  const inputsQuote = [1n, 2n, 4n, 8n, 16n, 32n, 64n, 128n].map(n => quote.input * n / 8n);
  // snapshot.routeGas, when present, is the simulated cost of this pair's best route.
  const measured = snapshot.routeGas?.status === 'measured' ?
    { gasUnits: snapshot.routeGas.gasUnits, gasUnitsSource: 'simulated-route' } : {};
  const sizing = compareSizes({ ...snapshot, pools }, { inputsQuote,
    ...GAS_ASSUMPTIONS, ...measured, fxPool: snapshot.gasPool ?? null, bufferBps: 50 }, nowMs);
  // A route that fails when simulated has no net to show, whatever the reserves suggest.
  if (snapshot.routeGas?.status === 'route-failed') return { discovery, status: 'route-failed',
    sizing: { ...sizing, status: 'route-failed', bestScenario: null } };
  return { discovery, sizing, status: sizing.status };
}

// The part of a sized search a saved discovery report keeps: one modeled result, in quote-token units.
export function summarizeScenario(sizing, routeGas = null) {
  if (!sizing) return null;
  const { costScenario: cost } = sizing;
  const failed = routeGas?.status === 'route-failed', best = sizing.bestScenario;
  return { status: failed ? 'route-failed' : !cost.available ? 'cost-unknown' : best ? 'costed' : 'no-size-fits',
    quoteToken: sizing.quoteToken, gasQuote: cost.gasQuote, gasNativeWei: cost.gasNativeWei,
    gasUnits: cost.assumptions.gasUnits, gasUnitsSource: cost.assumptions.gasUnitsSource, priorityFeeWei: cost.assumptions.priorityFeeWei,
    baseFeePerGasWei: cost.baseFeePerGasWei ?? null, conversionPool: cost.conversion?.pool ?? null,
    bufferBps: sizing.policy.bufferBps, inputQuote: best?.inputQuote ?? null,
    grossQuote: best?.grossAfterPoolFeesQuote ?? null, bufferQuote: best?.bufferQuoteScenario ?? null,
    netQuote: best?.scenarioNetQuote ?? null, buyVenue: best?.buyVenue ?? null, sellVenue: best?.sellVenue ?? null,
    reasons: [...cost.reasons, ...(failed ? ['ROUTE_SIMULATION_FAILED'] : cost.available && !best ? ['NO_TESTED_SIZE_FITS'] : []),
      ...(routeGas?.status === 'unavailable' ? ['GAS_SIMULATION_UNAVAILABLE'] : []),
      ...(best && best.scenarioNetQuote <= 0n ? ['SCENARIO_NET_BELOW_THRESHOLD'] : [])] };
}
