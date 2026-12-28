import { open, realpath } from 'node:fs/promises';
import path from 'node:path';
import { MARKET_VENUES } from '../../packages/adapters/uniswap-v2.mjs';

const ADDRESS = /^0x[0-9a-f]{40}$/i;
const HASH = /^0x[0-9a-f]{64}$/i;
const REPORT_NAME = /^\d+-\d+-\d+\.json$/;
const QUOTES = new Map([
  ['0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2', { label: 'WETH', decimals: 18 }],
  ['0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48', { label: 'USDC', decimals: 6 }]
]);
export const MAX_CAPTURE_AGE_MS = 30 * 60_000;
const RISK_LEVELS = ['HIGH', 'ELEVATED', 'INCOMPLETE', 'NO_INDICATORS_FOUND'];
const CODE = /^[A-Z0-9_]{1,80}$/;
const integer = n => Number.isSafeInteger(n) && n >= 0;
function atomic(value) {
  if (typeof value !== 'string' || !/^\d{1,512}$/.test(value)) throw new Error('Invalid numeric report field');
  return value;
}
export async function readJson(file, directory) {
  const resolved = await realpath(file);
  const base = await realpath(directory);
  if (path.dirname(resolved) !== base) throw new Error('Invalid report location');
  const handle = await open(resolved, 'r');
  try {
    if ((await handle.stat()).size > 8 * 1024 * 1024) throw new Error('Report exceeds size limit');
    const content = await handle.readFile('utf8');
    if (Buffer.byteLength(content) > 8 * 1024 * 1024) throw new Error('Report exceeds size limit');
    return JSON.parse(content);
  } finally { await handle.close(); }
}

function normalizeScenario(scenario, prices) {
  // Absent in older reports and for pairs without two priced venues.
  if (scenario == null) return null;
  const units = v => typeof v === 'string' && /^\d{1,78}$/.test(v);
  const signed = v => typeof v === 'string' && /^-?\d{1,78}$/.test(v);
  const { status, gasQuote, inputQuote, grossQuote, bufferQuote, netQuote } = scenario;
  const quoteToken = scenario.quoteToken?.toLowerCase();
  const venues = [scenario.buyVenue, scenario.sellVenue];
  const costed = status === 'costed';
  // Reports saved before gas was simulated carry no source; their units were assumed.
  const gasUnitsSource = scenario.gasUnitsSource ?? 'user-scenario-not-estimated';
  if (!['costed', 'no-size-fits', 'cost-unknown', 'route-failed'].includes(status) ||
      !['user-scenario-not-estimated', 'simulated-route'].includes(gasUnitsSource) || !QUOTES.has(quoteToken) ||
      prices.length < 2 || prices.some(p => p.quoteToken?.toLowerCase() !== quoteToken) ||
      !units(scenario.gasUnits) || !units(scenario.priorityFeeWei) || !integer(scenario.bufferBps) ||
      (status === 'cost-unknown' ? gasQuote !== null : !units(gasQuote)) ||
      !Array.isArray(scenario.reasons) || scenario.reasons.some(r => !CODE.test(r)) ||
      (costed ? !units(inputQuote) || !signed(grossQuote) || !units(bufferQuote) || !signed(netQuote) ||
          venues.some(v => !Object.hasOwn(MARKET_VENUES, v)) ||
          // The displayed net must follow from the displayed costs.
          BigInt(netQuote) !== BigInt(grossQuote) - BigInt(gasQuote) - BigInt(bufferQuote) :
        [inputQuote, grossQuote, bufferQuote, netQuote].some(v => v !== null))) throw new Error('Invalid net scenario');
  const { label, decimals } = QUOTES.get(quoteToken);
  return { status, quoteLabel: label, quoteDecimals: decimals, gasUnits: scenario.gasUnits, gasUnitsSimulated: gasUnitsSource === 'simulated-route', priorityFeeWei: scenario.priorityFeeWei,
    bufferBps: scenario.bufferBps, gasQuote, inputQuote, grossQuote, bufferQuote, netQuote,
    buyVenue: scenario.buyVenue, sellVenue: scenario.sellVenue, reasons: scenario.reasons };
}

function normalizeTokenRisk(report) {
  const risks = new Map();
  // Reports saved before this check existed have no field; their tokens stay unchecked.
  if (report.tokenRisk === undefined) return risks;
  if (!Array.isArray(report.tokenRisk) || report.tokenRisk.length > 400) throw new Error('Invalid token risk evidence');
  for (const entry of report.tokenRisk) {
    if (!ADDRESS.test(entry?.token)) throw new Error('Invalid token risk evidence');
    const token = entry.token.toLowerCase();
    if (entry.status === 'unavailable') { risks.set(token, { token, status: 'unavailable', level: null, failed: [], unknown: [] }); continue; }
    if (entry.status !== 'assessed' || entry.mode !== 'read-only-token-risk' || entry.blockHash !== report.blockHash ||
        entry.blockNumber !== report.blockNumber || !RISK_LEVELS.includes(entry.level) ||
        !Array.isArray(entry.checks) || !entry.checks.length || entry.checks.length > 50 ||
        entry.checks.some(c => !CODE.test(c?.id) || !CODE.test(c.reason) || !['pass', 'fail', 'unknown'].includes(c.status))) {
      throw new Error('Invalid token risk evidence');
    }
    const pick = status => entry.checks.filter(c => c.status === status).map(c => ({ id: c.id, reason: c.reason }));
    const failed = pick('fail');
    // The displayed level must agree with the checks behind it.
    if (failed.length > 0 !== ['HIGH', 'ELEVATED'].includes(entry.level)) throw new Error('Token risk level disagrees with its checks');
    risks.set(token, { token, status: 'assessed', level: entry.level, failed, unknown: pick('unknown') });
  }
  return risks;
}

function normalizeMarket({ market, marketPairs = [] }) {
  const invalid = () => { throw new Error('Invalid market sweep'); };
  if (!Array.isArray(marketPairs)) invalid();
  // Reports saved before the sweep existed carry neither field.
  if (market === undefined) return marketPairs.length ? invalid() : null;
  if (market?.status === 'unavailable') return marketPairs.length ? invalid() : { status: 'unavailable' };
  const { status, venues, pairsCompared, candidates, routeFailed, belowCosts, unverified, passed } = market ?? {};
  if (status !== 'complete' || !Array.isArray(venues) || !venues.length || venues.some(v => !Object.hasOwn(MARKET_VENUES, v?.venue)) ||
      ![pairsCompared, candidates, routeFailed, belowCosts, unverified, passed].every(integer) ||
      // Every lead must be accounted for, and every passed one listed.
      candidates !== routeFailed + belowCosts + unverified + passed || passed !== marketPairs.length) invalid();
  return { status, venueCount: venues.length, pairsCompared, candidates, routeFailed, belowCosts, unverified, passed };
}

export function normalizeDiscovery(report, nowMs = Date.now()) {
  if (!report || report.schemaVersion !== 1 || report.engine !== 'LXR' || report.mode !== 'read-only-new-pools' ||
      !integer(report.blockNumber) || !HASH.test(report.blockHash) || !integer(report.capturedAtMs) ||
      !integer(nowMs) || !Array.isArray(report.discoveries) || !Array.isArray(report.followUps ?? []) ||
      report.discoveries.length + (report.followUps?.length ?? 0) + (report.marketPairs?.length ?? 0) > 200 || report.finality !== 'finalized') {
    throw new Error('Invalid discovery report');
  }
  const ageMs = nowMs - report.capturedAtMs;
  const freshness = ageMs < 0 ? 'invalid-time' : ageMs > MAX_CAPTURE_AGE_MS ? 'stale' : 'recent-capture';
  const market = normalizeMarket(report);
  const risks = normalizeTokenRisk(report);
  const observations = new Map();
  const unpricedPairs = [];
  for (const entry of [...report.discoveries, ...(report.followUps ?? []), ...(report.marketPairs ?? [])]) {
    const tokens = entry.tokens ?? [entry.baseToken, entry.quoteToken];
    if (!Array.isArray(tokens) || tokens.length !== 2 || tokens.some(t => !ADDRESS.test(t)) ||
        tokens[0].toLowerCase() === tokens[1].toLowerCase()) throw new Error('Invalid report token pair');
    const analysis = entry.analysis;
    if (analysis && (!Array.isArray(analysis.prices) || analysis.prices.length > 10)) throw new Error('Invalid market analysis');
    const originalPool = entry.pool ?? entry.address;
    const prices = analysis?.prices ?? [];
    const scenario = normalizeScenario(analysis?.netScenario, prices);
    const selected = originalPool ? prices.filter(p => p.pool?.toLowerCase() === originalPool.toLowerCase()) : prices;
    const markets = selected.length ? selected : [{ pool: originalPool, venue: entry.venue }];
    const tokenRisk = tokens.map(t => risks.get(t.toLowerCase())).filter(Boolean);
    const level = ['HIGH', 'ELEVATED'].find(l => tokenRisk.some(r => r.level === l));
    // Some checks are always unresolved, so TOKEN_CHECKS_UNKNOWN stays even after an assessment.
    const reasons = [...new Set([...(analysis?.reasons ?? entry.reasons ?? []), ...(level ? [`TOKEN_RISK_${level}`] : []),
      ...(scenario?.reasons ?? []), 'TOKEN_CHECKS_UNKNOWN', ...(scenario?.gasQuote ? [] : ['GAS_VALUATION_UNAVAILABLE'])])];
    if (reasons.some(r => typeof r !== 'string' || !/^[A-Z_]{1,80}$/.test(r))) throw new Error('Invalid report reasons');
    if (!originalPool && !selected.length) {
      unpricedPairs.push({ tokens: tokens.map(t => t.toLowerCase()), reasons, tokenRisk, qualified: false });
      continue;
    }
    for (const market of markets) {
      if (!ADDRESS.test(market.pool) || !Object.hasOwn(MARKET_VENUES, market.venue)) throw new Error('Invalid pool provenance');
      const quote = QUOTES.get(market.quoteToken?.toLowerCase());
      if (market.quoteToken && !tokens.some(t => t.toLowerCase() === market.quoteToken.toLowerCase())) throw new Error('Quote token does not match observation');
      const spotGapBps = analysis?.spotGapBps == null ? null : atomic(analysis.spotGapBps);
      const quoteReserve = quote && market.quoteReserve != null ? atomic(market.quoteReserve) : null;
      const pool = market.pool.toLowerCase();
      observations.set(pool, { id: `1:${pool}`, chainId: 1, pool, tokens: tokens.map(t => t.toLowerCase()),
        venue: market.venue, quoteToken: quote ? market.quoteToken.toLowerCase() : null,
        quoteLabel: quote?.label ?? null, quoteDecimals: quote?.decimals ?? null, quoteReserve,
        spotGapBps, reasons, tokenRisk, scenario,
        evidence: level === 'HIGH' || reasons.includes('EMPTY_RESERVES') ? 'blocked' : level ? 'review' : 'unknown',
        tokenAge: 'unknown', blockNumber: report.blockNumber, blockHash: report.blockHash,
        capturedAtMs: report.capturedAtMs, freshness, qualified: false, netQuote: null,
        classification: [entry.classification, observations.get(pool)?.classification].includes('NEW_SINCE_CHECKPOINT') ? 'NEW_SINCE_CHECKPOINT' :
          entry.classification === 'MARKET_SWEEP' ? 'MARKET_SWEEP' : 'FOLLOW_UP' });
    }
  }
  return { schemaVersion: 1, available: true, dataset: 'saved-onchain', freshness,
    capturedAtMs: report.capturedAtMs, captureAgeMs: Math.max(0, ageMs),
    // Collection time is not a block timestamp or evidence of current market state.
    observedAtMs: null, blockNumber: report.blockNumber, blockHash: report.blockHash,
    finality: 'finalized', qualifiedOpportunities: 0, netProfitKnown: false, market,
    observations: [...observations.values()], unpricedPairs, coverage: Array.isArray(report.coverage) ? report.coverage : [],
    pendingPairCount: integer(report.pendingPairCount) ? report.pendingPairCount : null };
}

export async function loadDiscovery(directory, nowMs = Date.now()) {
  let checkpoint;
  try { checkpoint = await readJson(path.join(directory, 'checkpoint.json'), directory); }
  catch (error) {
    if (error.code === 'ENOENT') return { schemaVersion: 1, available: false, dataset: 'saved-onchain', freshness: 'unavailable', observations: [], qualifiedOpportunities: 0 };
    throw error;
  }
  if (!checkpoint?.state || checkpoint.state.chainId !== 1 || !REPORT_NAME.test(checkpoint.lastReport)) throw new Error('Invalid report checkpoint');
  const report = await readJson(path.join(directory, checkpoint.lastReport), directory);
  if (report.blockNumber !== checkpoint.state.blockNumber || report.blockHash !== checkpoint.state.blockHash) throw new Error('Checkpoint and report disagree');
  return normalizeDiscovery(report, nowMs);
}
