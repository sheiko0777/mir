import { mkdir } from 'node:fs/promises';
import { resolve } from 'node:path';
import { parseArgs } from 'node:util';
import { setTimeout as delay } from 'node:timers/promises';
import { createReadRpc, FACTORY } from '../../packages/adapters/uniswap-v2.mjs';
import { openStore } from '../../packages/storage/index.mjs';
import { monitorCycle } from '../../packages/storage/monitor.mjs';

const source = 'ethereum-uniswap-v2-rpc';
const { values } = parseArgs({ options: { watch: { type: 'boolean', default: false }, status: { type: 'boolean', default: false },
  start: { type: 'string' }, count: { type: 'string' }, database: { type: 'string', default: 'data/monitor/mir.sqlite' } } });
const file = resolve(values.database);
await mkdir(resolve(file, '..'), { recursive: true });
const store = openStore(file);
// Without explicit arguments a restart resumes the last monitored window.
const previous = store.lastWindow();
const startIndex = Number(values.start ?? previous?.startIndex ?? 0);
const count = Number(values.count ?? previous?.count ?? 3);
if (!Number.isSafeInteger(startIndex) || startIndex < 0 || !Number.isInteger(count) || count < 1 || count > 10) {
  throw new Error('Invalid discovery window');
}

if (values.status) {
  const { snapshot, ...latest } = store.latest({ source, factory: FACTORY, startIndex, count, nowMs: Date.now() });
  console.log(JSON.stringify({ status: 'monitor-status', window: { startIndex, count }, ...latest,
    blockNumber: snapshot?.blockNumber ?? null, blockHash: snapshot?.blockHash ?? null, observedAtMs: snapshot?.observedAtMs ?? null,
    orphanedBlocks: store.orphanedBlocks().length,
    pools: (snapshot?.pools ?? []).map(p => ({ address: p.address, history: store.poolHistory(p.address, { limit: 10 }) })) }, null, 2));
} else {
  const rpc = createReadRpc({ url: process.env.MIR_PUBLIC_RPC_URL });
  do {
    // The stored retry time survives restarts, so a restart loop cannot hammer a failing source.
    if (values.watch) await delay(Math.min(Math.max(store.sourceHealth(source).nextAttemptAtMs - Date.now(), 0), 15 * 60_000));
    const result = await monitorCycle(rpc, store, { source, startIndex, count });
    if (result.ok) {
      console.log(JSON.stringify({ status: `snapshot-${result.outcome}`, mode: 'read-only', blockNumber: result.snapshot.blockNumber,
        pools: result.snapshot.pools.length, excluded: result.snapshot.excluded.length, orphanedBlocks: result.orphaned.length,
        qualifiedOpportunities: 0, database: file }));
    } else {
      // No provider URL, response body or credentials are logged.
      console.error(JSON.stringify({ status: 'source-unavailable', code: result.code, message: result.message, health: result.health }));
    }
    process.exitCode = result.ok ? 0 : 1;
  } while (values.watch);
}
store.close();
