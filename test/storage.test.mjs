import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, readFile, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { DatabaseSync } from 'node:sqlite';
import { FACTORY } from '../packages/adapters/uniswap-v2.mjs';
import { openStore } from '../packages/storage/index.mjs';
import { monitorCycle } from '../packages/storage/monitor.mjs';

const source = 'test-rpc';
const pool = `0x${'1'.repeat(40)}`;
const token0 = `0x${'2'.repeat(40)}`;
const token1 = `0x${'3'.repeat(40)}`;
const start = 1_800_000_000_000;
const hashOf = (number, fork) => `0x${fork}${number.toString(16).padStart(63, '0')}`;
const encode = (...numbers) => `0x${numbers.map(n => BigInt(n).toString(16).padStart(64, '0')).join('')}`;
const timeOf = number => start + (number - 100) * 12_000;
const window = { source, startIndex: 0, count: 1 };
const query = { ...window, factory: FACTORY };

// A scripted chain: `forks` maps a height to its canonical fork label.
function fakeChain() {
  const chain = { head: 100, chainId: '0x1', forks: () => 'a', fail: null, reserve: 10n ** 18n, calls: 0 };
  chain.now = () => timeOf(chain.head) + 60_000;
  chain.rpc = async (method, [first] = []) => {
    chain.calls++;
    if (chain.fail) throw new Error(chain.fail);
    if (method === 'eth_chainId') return chain.chainId;
    if (method === 'eth_getBlockByNumber') {
      const number = first === 'finalized' ? chain.head : Number(first);
      if (number > chain.head) return null;
      return { number: `0x${number.toString(16)}`, hash: hashOf(number, chain.forks(number)), timestamp: `0x${(timeOf(number) / 1000).toString(16)}` };
    }
    return ({ '0x574f2ba3': encode(1), '0x1e3dd18b': encode(pool), '0xc45a0155': encode(FACTORY),
      '0x0dfe1681': encode(token0), '0xd21220a7': encode(token1), '0xe6a43905': encode(pool),
      '0x0902f1ac': encode(chain.reserve, 2000n * 10n ** 6n, 900), '0x313ce567': encode(18) })[first.data.slice(0, 10)];
  };
  chain.cycle = store => monitorCycle(chain.rpc, store, { ...window, now: chain.now });
  return chain;
}
async function withFile(work) {
  const directory = await mkdtemp(path.join(tmpdir(), 'mir-store-'));
  try { await work(path.join(directory, 'mir.sqlite')); } finally { await rm(directory, { recursive: true, force: true }); }
}

test('restart resumes window, history and retry time; repeated finalized block is stored once', () => withFile(async file => {
  const chain = fakeChain();
  let store = openStore(file);
  assert.equal(store.lastWindow(), null);
  assert.equal((await chain.cycle(store)).outcome, 'saved');
  assert.equal((await chain.cycle(store)).outcome, 'unchanged');
  store.close();
  store = openStore(file);
  assert.deepEqual(store.lastWindow(), { startIndex: 0, count: 1 });
  assert.equal(store.sourceHealth(source).nextAttemptAtMs, chain.now() + 60_000);
  chain.head = 105;
  chain.reserve = 2n ** 111n;
  assert.equal((await chain.cycle(store)).outcome, 'saved');
  assert.deepEqual(store.poolHistory(pool).map(h => [h.blockNumber, h.baseReserve]), [[105, String(2n ** 111n)], [100, String(10n ** 18n)]]);
  const latest = store.latest({ ...query, nowMs: chain.now() });
  assert.equal(latest.usable, true);
  assert.equal(latest.qualifiedOpportunities, 0);
  assert.equal(latest.snapshot.pools[0].tokenChecksPassed, null);
  store.close();
}));

test('reorg orphans only replaced blocks, keeps their evidence and leaves canonical reads clean', async () => {
  const chain = fakeChain();
  const store = openStore(':memory:');
  for (chain.head of [100, 110, 120]) await chain.cycle(store);
  chain.forks = number => number > 105 ? 'b' : 'a';
  chain.head = 125;
  const result = await chain.cycle(store);
  assert.deepEqual(result.orphaned.map(b => b.number), [120, 110]);
  assert.deepEqual(store.poolHistory(pool).map(h => h.blockHash), [hashOf(125, 'b'), hashOf(100, 'a')]);
  assert.deepEqual(store.orphanedBlocks().map(b => b.hash), [hashOf(110, 'a'), hashOf(120, 'a')]);
  store.close();
});

test('replaced tip at the same height is recorded, and a block that returns becomes canonical again', async () => {
  const chain = fakeChain();
  const store = openStore(':memory:');
  await chain.cycle(store);
  chain.forks = () => 'b';
  assert.equal((await chain.cycle(store)).outcome, 'saved');
  assert.equal(store.tip().hash, hashOf(100, 'b'));
  chain.forks = () => 'a';
  assert.equal((await chain.cycle(store)).outcome, 'unchanged');
  assert.equal(store.tip().hash, hashOf(100, 'a'));
  store.close();
});

test('orphaned evidence stays unusable when collection fails right after the reorg', async () => {
  const chain = fakeChain();
  const store = openStore(':memory:');
  await chain.cycle(store);
  chain.forks = () => 'b';
  const { rpc } = chain;
  chain.rpc = (method, params) => method === 'eth_call' ? Promise.reject(new Error('RPC HTTP 503')) : rpc(method, params);
  assert.equal((await chain.cycle(store)).code, 'SOURCE_UNAVAILABLE');
  const latest = store.latest({ ...query, nowMs: chain.now() });
  assert.deepEqual([latest.usable, latest.snapshot, latest.reasons], [false, null, ['SNAPSHOT_MISSING']]);
  store.close();
});

test('lagging provider or wrong network never orphans stored blocks', async () => {
  const chain = fakeChain();
  const store = openStore(':memory:');
  await chain.cycle(store);
  chain.head = 90;
  assert.equal((await chain.cycle(store)).code, 'EVIDENCE_REJECTED');
  chain.head = 100;
  chain.chainId = '0x2105';
  chain.forks = () => 'c';
  assert.equal((await chain.cycle(store)).ok, false);
  assert.equal(store.tip().hash, hashOf(100, 'a'));
  assert.deepEqual(store.orphanedBlocks(), []);
  store.close();
});

test('failures back off to a cap, mark the source down, and one success restores it', async () => {
  const chain = fakeChain();
  const store = openStore(':memory:');
  assert.equal(store.sourceHealth(source).status, 'unknown');
  await chain.cycle(store);
  chain.fail = 'RPC HTTP 503';
  const waits = [];
  const statuses = [];
  for (let i = 0; i < 6; i++) {
    const { health } = await chain.cycle(store);
    waits.push((health.nextAttemptAtMs - chain.now()) / 60_000);
    statuses.push(health.status);
  }
  assert.deepEqual(waits, [2, 4, 8, 15, 15, 15]);
  assert.deepEqual(statuses, ['degraded', 'degraded', 'down', 'down', 'down', 'down']);
  assert.deepEqual(store.latest({ ...query, nowMs: chain.now() }).reasons, ['SOURCE_UNHEALTHY']);
  chain.fail = null;
  assert.equal((await chain.cycle(store)).health.status, 'healthy');
  assert.equal(store.latest({ ...query, nowMs: chain.now() }).usable, true);
  store.close();
});

test('missing, aged and future evidence is never usable', async () => {
  const chain = fakeChain();
  const store = openStore(':memory:');
  assert.deepEqual(store.latest({ ...query, nowMs: chain.now() }).reasons, ['SNAPSHOT_MISSING', 'SOURCE_UNHEALTHY']);
  await chain.cycle(store);
  const limit = timeOf(100) + 30 * 60_000;
  assert.equal(store.latest({ ...query, nowMs: limit }).usable, true);
  for (const nowMs of [limit + 1, timeOf(100)]) {
    assert.deepEqual(store.latest({ ...query, nowMs }).reasons, ['STALE_OR_FUTURE_SNAPSHOT']);
  }
  assert.deepEqual(store.latest({ ...query, startIndex: 1, nowMs: limit }).reasons, ['SNAPSHOT_MISSING']);
  store.close();
});

test('conflicting reads of one block and mixed provenance leave stored evidence unchanged', async () => {
  const chain = fakeChain();
  const store = openStore(':memory:');
  const { snapshot } = await chain.cycle(store);
  chain.reserve = 5n;
  assert.equal((await chain.cycle(store)).code, 'EVIDENCE_REJECTED');
  assert.throws(() => store.recordSnapshot({ ...snapshot, blockNumber: 101 }), /provenance/);
  assert.throws(() => store.recordSnapshot({ ...snapshot, pools: [{ ...snapshot.pools[0], finality: 'latest' }] }), /provenance/);
  assert.equal(store.poolHistory(pool)[0].baseReserve, String(10n ** 18n));
  store.close();
});

test('recorded sample replays identically and tampered payloads fail closed', () => withFile(async file => {
  const sample = JSON.parse(await readFile(new URL('../samples/ethereum-uniswap-v2-26220104.json', import.meta.url), 'utf8'));
  const read = store => ({ history: store.poolHistory(sample.pools[0].address),
    latest: store.latest({ ...query, nowMs: sample.capturedAtMs }) });
  const first = openStore(':memory:');
  const second = openStore(file);
  for (const store of [first, second]) assert.equal(store.recordSnapshot(sample), 'saved');
  assert.deepEqual(read(first), read(second));
  assert.deepEqual(read(first).latest.snapshot, sample);
  first.close();
  second.close();
  const raw = new DatabaseSync(file);
  raw.exec(`UPDATE snapshots SET payload = replace(payload, '9850353631746', '9850353631747')`);
  raw.close();
  const tampered = openStore(file);
  assert.throws(() => read(tampered), /digest/);
  tampered.close();
}));

test('a newer schema is refused without changes', () => withFile(async file => {
  const raw = new DatabaseSync(file);
  raw.exec('PRAGMA user_version = 99');
  raw.close();
  assert.throws(() => openStore(file), /newer schema/);
}));
