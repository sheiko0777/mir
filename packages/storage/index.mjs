import { createHash } from 'node:crypto';
import { DatabaseSync } from 'node:sqlite';

const SCHEMA_VERSION = 1;
const MAX_AGE_MS = 30 * 60_000;
const BASE_DELAY_MS = 60_000;
const MAX_DELAY_MS = 15 * 60_000;
const DOWN_AFTER = 3;
const hashPattern = /^0x[0-9a-f]{64}$/;
const addressPattern = /^0x[0-9a-f]{40}$/;
const uintPattern = /^(?:0|[1-9]\d{0,77})$/;
const natural = value => Number.isSafeInteger(value) && value >= 0;
const digestOf = text => createHash('sha256').update(text).digest('hex');

const schema = `
  CREATE TABLE blocks (
    chain_id INTEGER NOT NULL, hash TEXT NOT NULL, number INTEGER NOT NULL, observed_at_ms INTEGER NOT NULL,
    orphaned_at_ms INTEGER, PRIMARY KEY (chain_id, hash)) STRICT;
  CREATE UNIQUE INDEX one_canonical_block ON blocks (chain_id, number) WHERE orphaned_at_ms IS NULL;
  CREATE TABLE snapshots (
    id INTEGER PRIMARY KEY, chain_id INTEGER NOT NULL, block_hash TEXT NOT NULL, factory TEXT NOT NULL,
    start_index INTEGER NOT NULL, requested_count INTEGER NOT NULL, captured_at_ms INTEGER NOT NULL,
    evidence_digest TEXT NOT NULL, payload TEXT NOT NULL, payload_digest TEXT NOT NULL,
    UNIQUE (chain_id, block_hash, factory, start_index, requested_count),
    FOREIGN KEY (chain_id, block_hash) REFERENCES blocks (chain_id, hash)) STRICT;
  CREATE TABLE reserves (
    snapshot_id INTEGER NOT NULL REFERENCES snapshots (id), pool TEXT NOT NULL,
    base_reserve TEXT NOT NULL, quote_reserve TEXT NOT NULL, PRIMARY KEY (snapshot_id, pool)) STRICT;
  CREATE INDEX reserves_by_pool ON reserves (pool);
  CREATE TABLE sources (
    source TEXT PRIMARY KEY, consecutive_failures INTEGER NOT NULL, last_success_at_ms INTEGER,
    last_failure_at_ms INTEGER, last_failure_code TEXT, next_attempt_at_ms INTEGER NOT NULL) STRICT;`;

// Fixes key order, so equal evidence always has equal bytes; bigint amounts become decimal strings.
function serialize(value) {
  return JSON.stringify(value, (_, v) => typeof v === 'bigint' ? v.toString() :
    v && typeof v === 'object' && !Array.isArray(v) ? Object.fromEntries(Object.entries(v).sort(([a], [b]) => a < b ? -1 : 1)) : v);
}

function validateSnapshot(s) {
  if (!s || s.schemaVersion !== 1 || s.mode !== 'read-only' || s.chainId !== 1 || !natural(s.blockNumber) ||
      !hashPattern.test(s.blockHash) || !addressPattern.test(s.factory) || !natural(s.observedAtMs) ||
      !natural(s.capturedAtMs) || s.capturedAtMs < s.observedAtMs || !natural(s.startIndex) ||
      !Number.isInteger(s.requestedCount) || s.requestedCount < 1 || s.requestedCount > 10 ||
      !Array.isArray(s.pools) || !Array.isArray(s.excluded) ||
      s.pools.length + s.excluded.length > s.requestedCount) throw new Error('Invalid snapshot');
  for (const p of s.pools) {
    if (p.chainId !== s.chainId || p.blockNumber !== s.blockNumber || p.blockHash !== s.blockHash ||
        p.observedAtMs !== s.observedAtMs || p.factory !== s.factory || p.finality !== 'finalized' ||
        !addressPattern.test(p.address) || !uintPattern.test(String(p.baseReserve)) || !uintPattern.test(String(p.quoteReserve))) {
      throw new Error('Invalid pool provenance');
    }
  }
  if (new Set(s.pools.map(p => p.address)).size !== s.pools.length) throw new Error('Duplicate pool');
}

function evidenceDigest(snapshot) {
  // Capture time is the only field that may differ between two reads of one immutable block.
  return digestOf(serialize({ ...snapshot, capturedAtMs: null, pools: snapshot.pools.map(p => ({ ...p, capturedAtMs: null })) }));
}

export function openStore(file) {
  const db = new DatabaseSync(file, { timeout: 5000 });
  const transaction = work => {
    db.exec('BEGIN IMMEDIATE');
    try { const result = work(); db.exec('COMMIT'); return result; }
    catch (error) { if (db.isTransaction) db.exec('ROLLBACK'); throw error; }
  };
  try {
    db.exec('PRAGMA journal_mode = WAL; PRAGMA foreign_keys = ON;');
    transaction(() => {
      const { user_version: version } = db.prepare('PRAGMA user_version').get();
      if (version > SCHEMA_VERSION) throw new Error('Store was written by a newer schema version');
      if (version === 0) db.exec(`${schema} PRAGMA user_version = ${SCHEMA_VERSION};`);
    });
  } catch (error) { db.close(); throw error; }

  const decode = row => {
    if (digestOf(row.payload) !== row.payload_digest) throw new Error('Stored snapshot failed its digest check');
    const snapshot = JSON.parse(row.payload);
    if (snapshot.blockHash !== row.block_hash) throw new Error('Stored snapshot failed its identity check');
    return snapshot;
  };
  const tip = () => db.prepare(`SELECT number, hash FROM blocks WHERE chain_id = 1 AND orphaned_at_ms IS NULL
    ORDER BY number DESC LIMIT 1`).get() ?? null;
  const sourceHealth = source => {
    const row = db.prepare('SELECT * FROM sources WHERE source = ?').get(source);
    const failures = row?.consecutive_failures ?? 0;
    return { source, status: !row ? 'unknown' : !failures ? 'healthy' : failures < DOWN_AFTER ? 'degraded' : 'down',
      consecutiveFailures: failures, lastSuccessAtMs: row?.last_success_at_ms ?? null,
      lastFailureAtMs: row?.last_failure_at_ms ?? null, lastFailureCode: row?.last_failure_code ?? null,
      nextAttemptAtMs: row?.next_attempt_at_ms ?? 0 };
  };

  return {
    tip, sourceHealth,
    close: () => db.close(),

    recordSnapshot(snapshot) {
      validateSnapshot(snapshot);
      return transaction(() => {
        const { chainId, blockHash, blockNumber, factory, startIndex, requestedCount } = snapshot;
        const evidence = evidenceDigest(snapshot);
        const block = db.prepare('SELECT * FROM blocks WHERE chain_id = ? AND hash = ?').get(chainId, blockHash);
        if (block && (block.number !== blockNumber || block.observed_at_ms !== snapshot.observedAtMs)) throw new Error('Block identity conflict');
        const current = tip();
        if (current && blockNumber < current.number) throw new Error('Snapshot is behind the stored tip');
        if (current && blockNumber === current.number && blockHash !== current.hash) throw new Error('Unreconciled block at the stored tip');
        if (!block) db.prepare('INSERT INTO blocks VALUES (?, ?, ?, ?, NULL)').run(chainId, blockHash, blockNumber, snapshot.observedAtMs);
        else if (block.orphaned_at_ms !== null) {
          db.prepare('UPDATE blocks SET orphaned_at_ms = NULL WHERE chain_id = ? AND hash = ?').run(chainId, blockHash);
        }
        const existing = db.prepare(`SELECT evidence_digest FROM snapshots WHERE chain_id = ? AND block_hash = ?
          AND factory = ? AND start_index = ? AND requested_count = ?`).get(chainId, blockHash, factory, startIndex, requestedCount);
        if (existing) {
          if (existing.evidence_digest !== evidence) throw new Error('Conflicting evidence for one block');
          return 'unchanged';
        }
        const payload = serialize(snapshot);
        const { lastInsertRowid } = db.prepare(`INSERT INTO snapshots (chain_id, block_hash, factory, start_index,
          requested_count, captured_at_ms, evidence_digest, payload, payload_digest) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)`)
          .run(chainId, blockHash, factory, startIndex, requestedCount, snapshot.capturedAtMs, evidence, payload, digestOf(payload));
        const insert = db.prepare('INSERT INTO reserves VALUES (?, ?, ?, ?)');
        for (const p of snapshot.pools) insert.run(lastInsertRowid, p.address, String(p.baseReserve), String(p.quoteReserve));
        return 'saved';
      });
    },

    // Evidence of a reorged block is kept for audit but leaves every canonical query.
    orphanBlock(hash, nowMs) {
      if (!natural(nowMs)) throw new Error('Invalid orphan time');
      return db.prepare('UPDATE blocks SET orphaned_at_ms = ? WHERE chain_id = 1 AND hash = ? AND orphaned_at_ms IS NULL')
        .run(nowMs, hash).changes === 1;
    },
    orphanedBlocks: () => db.prepare(`SELECT number, hash, orphaned_at_ms AS orphanedAtMs FROM blocks
      WHERE chain_id = 1 AND orphaned_at_ms IS NOT NULL ORDER BY number, hash`).all().map(r => ({ ...r })),

    recordAttempt(source, { ok, code = null, nowMs }) {
      if (typeof source !== 'string' || !source || typeof ok !== 'boolean' || !natural(nowMs) ||
          (ok ? code !== null : !/^[A-Z_]{1,40}$/.test(code))) throw new Error('Invalid source attempt');
      return transaction(() => {
        const previous = sourceHealth(source);
        const failures = ok ? 0 : previous.consecutiveFailures + 1;
        const wait = ok ? BASE_DELAY_MS : Math.min(BASE_DELAY_MS * 2 ** Math.min(failures, 10), MAX_DELAY_MS);
        db.prepare('INSERT OR REPLACE INTO sources VALUES (?, ?, ?, ?, ?, ?)').run(source, failures,
          ok ? nowMs : previous.lastSuccessAtMs, ok ? previous.lastFailureAtMs : nowMs,
          ok ? previous.lastFailureCode : code, nowMs + wait);
        return sourceHealth(source);
      });
    },

    lastWindow() {
      const row = db.prepare('SELECT start_index, requested_count FROM snapshots ORDER BY id DESC LIMIT 1').get();
      return row ? { startIndex: row.start_index, count: row.requested_count } : null;
    },

    // Usable means current canonical evidence. It never qualifies a route or implies a safe token.
    latest({ source, factory, startIndex, count, nowMs }) {
      if (!natural(nowMs)) throw new Error('Invalid read time');
      const row = db.prepare(`SELECT s.* FROM snapshots s JOIN blocks b ON b.chain_id = s.chain_id AND b.hash = s.block_hash
        WHERE b.orphaned_at_ms IS NULL AND s.factory = ? AND s.start_index = ? AND s.requested_count = ?
        ORDER BY b.number DESC LIMIT 1`).get(factory, startIndex, count);
      const snapshot = row ? decode(row) : null;
      const health = sourceHealth(source);
      const reasons = [];
      if (!snapshot) reasons.push('SNAPSHOT_MISSING');
      else if (nowMs < snapshot.capturedAtMs || nowMs - snapshot.observedAtMs > MAX_AGE_MS) reasons.push('STALE_OR_FUTURE_SNAPSHOT');
      if (health.status === 'down' || health.status === 'unknown') reasons.push('SOURCE_UNHEALTHY');
      return { usable: reasons.length === 0, reasons, qualifiedOpportunities: 0, snapshot, health };
    },

    poolHistory(pool, { limit = 100 } = {}) {
      if (!addressPattern.test(pool) || !Number.isInteger(limit) || limit < 1 || limit > 1000) throw new Error('Invalid history query');
      // One block can be captured through several overlapping windows.
      return db.prepare(`SELECT DISTINCT b.number AS blockNumber, b.hash AS blockHash, b.observed_at_ms AS observedAtMs,
        r.base_reserve AS baseReserve, r.quote_reserve AS quoteReserve FROM reserves r JOIN snapshots s ON s.id = r.snapshot_id
        JOIN blocks b ON b.chain_id = s.chain_id AND b.hash = s.block_hash
        WHERE r.pool = ? AND b.orphaned_at_ms IS NULL ORDER BY b.number DESC LIMIT ?`).all(pool, limit).map(r => ({ ...r }));
    }
  };
}
