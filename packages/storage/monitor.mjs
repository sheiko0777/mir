import { discoverSnapshots } from '../adapters/uniswap-v2.mjs';

const MAX_REORG_CHECKS = 256;

// Walks back from the stored tip until a stored block is still canonical.
export async function reconcileTip(rpc, store, nowMs) {
  const orphaned = [];
  if (!store.tip()) return orphaned;
  // Another network would disagree with every stored block, so identity comes first.
  if (await rpc('eth_chainId') !== '0x1') throw new Error('Expected Ethereum mainnet');
  for (let checks = 0; checks < MAX_REORG_CHECKS; checks++) {
    const tip = store.tip();
    if (!tip) return orphaned;
    const number = `0x${tip.number.toString(16)}`;
    const header = await rpc('eth_getBlockByNumber', [number, false]);
    // A lagging or malformed provider is not evidence of a reorg.
    if (!header || header.number !== number || !/^0x[0-9a-f]{64}$/.test(header.hash)) throw new Error('Stored tip could not be checked');
    if (header.hash === tip.hash) return orphaned;
    store.orphanBlock(tip.hash, nowMs);
    orphaned.push(tip);
  }
  throw new Error('Reorg check limit reached');
}

export async function monitorCycle(rpc, store, { source, startIndex, count, now = Date.now }) {
  try {
    const orphaned = await reconcileTip(rpc, store, now());
    const snapshot = await discoverSnapshots(rpc, { startIndex, count, nowMs: now() });
    const outcome = store.recordSnapshot(snapshot);
    const health = store.recordAttempt(source, { ok: true, nowMs: now() });
    return { ok: true, outcome, orphaned, snapshot, health };
  } catch (error) {
    // Only a coarse code is stored; provider details never reach the database.
    const code = /^RPC (?:transport|HTTP)/.test(error.message) ? 'SOURCE_UNAVAILABLE' : 'EVIDENCE_REJECTED';
    return { ok: false, code, message: error.message, health: store.recordAttempt(source, { ok: false, code, nowMs: now() }) };
  }
}
