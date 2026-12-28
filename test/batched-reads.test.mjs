import test from 'node:test';
import assert from 'node:assert/strict';
import { MULTICALL3, createBatchRpc, readBatched, verifyMulticall } from '../packages/adapters/batched-reads.mjs';

const hash = `0x${'a'.repeat(64)}`, pin = { blockHash: hash, requireCanonical: true };
const address = n => `0x${n.toString(16).padStart(40, '0')}`;
const word = n => BigInt(n).toString(16).padStart(64, '0');
const factory = address(0xfac), count = { to: factory, data: '0x574f2ba3' }, entry = i => ({ to: factory, data: `0x1e3dd18b${word(i)}` });
// Written out from the ABI specification: aggregate3((address,bool,bytes)[]) with two calls.
const TWO_CALLS = `0x82ad56cb${[0x20, 2, 0x40, 0xe0].map(word).join('')}` +
  `${[0xfac, 1, 0x60, 4].map(word).join('')}574f2ba3${'0'.repeat(56)}` +
  `${[0xfac, 1, 0x60, 36].map(word).join('')}1e3dd18b${word(7)}${'0'.repeat(56)}`;
// (bool,bytes)[]: the first read returns 9, the second reverted without data.
const TWO_RESULTS = `0x${[0x20, 2, 0x40, 0xc0, 1, 0x40, 32, 9, 0, 0x40, 0].map(word).join('')}`;
// Answers each allPairs(i) in a batch with i, in order.
const echo = data => {
  const indexes = [...data.matchAll(/1e3dd18b([0-9a-f]{64})/g)].map(m => m[1]);
  return `0x${[0x20, indexes.length, ...indexes.map((_, i) => indexes.length * 32 + i * 128)].map(word).join('')}` +
    indexes.map(i => word(1) + word(0x40) + word(32) + i).join('');
};

test('many reads travel as one pinned call, and one failed read stays separate', async () => {
  const sent = [];
  const results = await readBatched(async (...request) => { sent.push(request); return TWO_RESULTS; }, [count, entry(7)], pin);
  assert.deepEqual(sent, [['eth_call', [{ to: MULTICALL3, data: TWO_CALLS }, pin]]]);
  assert.deepEqual(results, [`0x${word(9)}`, null]);
  assert.deepEqual(await readBatched(async () => assert.fail('nothing to read'), [], pin), []);
});

test('batches are bounded and results keep the order of the reads', async () => {
  const sizes = [];
  const rpc = async (_, [{ data }]) => { const size = data.match(/1e3dd18b/g).length; sizes.push(size);
    // Later batches answer first.
    await new Promise(resolve => setTimeout(resolve, 12 - 4 * sizes.length)); return echo(data); };
  const results = await readBatched(rpc, Array.from({ length: 25 }, (_, i) => entry(i)), pin, { size: 10 });
  assert.deepEqual(sizes, [10, 10, 5]);
  assert.deepEqual(results.map(BigInt), Array.from({ length: 25 }, (_, i) => BigInt(i)));
});

test('a malformed batch answer is rejected instead of being read as missing data', async () => {
  const read = result => readBatched(async () => result, [count, entry(7)], pin);
  const words = TWO_RESULTS.slice(2).match(/.{64}/g), changed = (i, value) => `0x${words.with(i, word(value)).join('')}`;
  for (const result of [null, '0x', TWO_RESULTS.slice(0, -64), `${TWO_RESULTS}${word(0)}`, changed(0, 0x40), changed(1, 1), changed(1, 3),
    changed(2, 0x60), changed(3, 0x40), changed(4, 2), changed(5, 0x60), changed(6, 64), changed(6, 2n ** 200n)]) {
    await assert.rejects(read(result), /Invalid batch response/);
  }
});

test('the batch transport carries only pinned, allowlisted reads', async () => {
  let sent = 0;
  const rpc = createBatchRpc({ pause: async () => {}, fetchImpl: async (_, { body }) => { sent++;
    return Response.json({ jsonrpc: '2.0', id: JSON.parse(body).id, result: TWO_RESULTS }); } });
  await rpc('eth_call', [{ to: MULTICALL3, data: TWO_CALLS }, pin]);
  await rpc('eth_call', [count, pin]);
  await rpc('eth_getCode', [MULTICALL3, pin]);
  assert.equal(sent, 3);
  const batch = (data, extra = {}) => ['eth_call', [{ to: MULTICALL3, data, ...extra }, pin]];
  for (const request of [
    // The second read becomes transfer(address,uint256), an ignored failure flag changes, or bytes are appended.
    batch(TWO_CALLS.replace('1e3dd18b', 'a9059cbb')), batch(TWO_CALLS.replace(word(1), word(0))), batch(`${TWO_CALLS}00`),
    batch(TWO_CALLS.replace('82ad56cb', 'c3077fa9')), batch('0x82ad56cb'), batch(TWO_CALLS, { value: '0x1' }), batch(TWO_CALLS, { from: address(1) }),
    ['eth_call', [{ to: MULTICALL3, data: TWO_CALLS }, 'latest']], ['eth_call', [{ to: MULTICALL3, data: TWO_CALLS }, { ...pin, requireCanonical: false }]],
    ['eth_call', [{ to: address(5), data: TWO_CALLS }, pin]], ['eth_call', [{ to: MULTICALL3, data: TWO_CALLS }, pin, {}]],
    ['eth_getCode', [address(5), pin]], ['eth_getCode', [MULTICALL3, 'latest']], ['eth_sendRawTransaction', ['0x00']]]) {
    await assert.rejects(rpc(...request), /allowlisted/);
  }
  assert.equal(sent, 3);
});

test('a different contract at the batching address stops the sweep', async () => {
  for (const code of ['0x', '0x6080604052', null]) await assert.rejects(verifyMulticall(async () => code, pin), /Multicall3 bytecode/);
});
