import { mkdir, writeFile } from 'node:fs/promises';
import { resolve } from 'node:path';
import { parseArgs } from 'node:util';
import { performance } from 'node:perf_hooks';
import { createReadRpc } from '../../packages/adapters/uniswap-v2.mjs';
import { scanNewPools } from '../../packages/adapters/new-pools.mjs';
import { searchDiscoveredMarket } from '../../packages/lxr/discovery-search.mjs';
import { createRouteGasRpc } from '../../packages/adapters/route-gas.mjs';
import { measureRpc } from '../../packages/adapters/rpc-metrics.mjs';
import { cachePinnedReads } from '../../packages/adapters/pinned-cache.mjs';

const { values } = parseArgs({ options: { limit: { type: 'string', default: '3' } } });
const limit = Number(values.limit);
if (!Number.isInteger(limit) || limit < 1 || limit > 10) throw new Error('Limit must be 1..10 per factory');
const readRpc = createReadRpc(), gasRpc = createRouteGasRpc();
const measured = measureRpc((method, params) => (method === 'eth_simulateV1' ? gasRpc : readRpc)(method, params));
const { rpc, metrics: cacheMetrics } = cachePinnedReads(measured.rpc);
const metrics = measured.metrics;
try {
  // Independent one-shot sample: never advances discovery or paper checkpoints.
  const collectionStarted = performance.now();
  const scan = await scanNewPools(rpc, { limit, gasRpc: rpc });
  const collectionMs = performance.now() - collectionStarted;
  const evaluatedAtMs = Date.now();
  const analysisStarted = performance.now();
  const markets = scan.marketSnapshots.map(snapshot => ({ snapshot,
    analysis: searchDiscoveredMarket(snapshot, evaluatedAtMs) }));
  const timing = { collectionMs, analysisMs: performance.now() - analysisStarted, rpc: metrics(), cache: cacheMetrics(),
    scope: 'collection-and-analysis-excludes-report-write', eventToEvaluationMs: null };
  const report = { schemaVersion: 1, mode: 'bounded-discovery-size-research',
    discovery: scan.report, evaluatedAtMs, rpcCalls: timing.rpc.admitted, timing, markets,
    qualifiedOpportunities: 0, actualFills: 0,
    limitations: ['Ethereum Uniswap V2 and Sushi V2 only; recent factory entries are not verified new tokens.',
      'One-shot bounded sample, not a complete market search or continuous monitor.',
      'Gas units are simulated where possible, otherwise assumed; the priority fee and buffer are assumptions; unknown token behavior and execution costs prevent qualification.',
      'USDC gas is valued at the same-block WETH/USDC reserve ratio; it stays unknown if no such pool exists.'] };
  const directory = resolve('data/discovery-search');
  await mkdir(directory, { recursive: true });
  const file = resolve(directory, `${scan.report.blockNumber}-${Date.now()}-${process.pid}.json`);
  await writeFile(file, JSON.stringify(report, (_, value) => typeof value === 'bigint' ? value.toString() : value, 2), { flag: 'wx' });
  console.log(JSON.stringify({ file, rpcCalls: timing.rpc.admitted, timing, discoveries: scan.report.discoveries.length,
    pairs: markets.length, statuses: markets.map(m => m.analysis.status), qualified: 0, actualFills: 0 }));
} catch (error) {
  console.error(JSON.stringify({ status: 'research-unavailable', timing: { rpc: metrics(), cache: cacheMetrics() }, reason: error.message }));
  process.exitCode = 1;
}
