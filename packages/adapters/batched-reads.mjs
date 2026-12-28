import { createHash } from 'node:crypto';
import { addressWord, createGuardedRpc, validateRead } from './uniswap-v2.mjs';

// Multicall3 is a deployed, stateless contract that performs many reads inside one call. Those reads come
// from its address, so only factory and pair reads belong in a batch: their answers ignore the caller.
export const MULTICALL3 = '0xca11bde05977b3631167028862be2a173976ca11';
const CODE_SHA256 = '2756d7c52baee85cacb504f6ee1df7aad6809ac8d94a4a111d76991f90d36d6e';
const AGGREGATE3 = '0x82ad56cb';
const word = value => value.toString(16).padStart(64, '0');

// aggregate3((address target, bool allowFailure, bytes callData)[]), every read allowed to fail alone.
function encodeCalls(calls) {
  let offset = calls.length * 32, heads = '', bodies = '';
  for (const { to, data } of calls) {
    const bytes = data.slice(2);
    const body = addressWord(to) + word(1) + word(96) + word(bytes.length / 2) + bytes.padEnd(Math.ceil(bytes.length / 64) * 64, '0');
    heads += word(offset);
    bodies += body;
    offset += body.length / 2;
  }
  return AGGREGATE3 + word(32) + word(calls.length) + heads + bodies;
}

// Re-encoding must reproduce the payload exactly, so nothing can hide between the reads that are checked.
function decodeCalls(payload) {
  const slice = (from, length) => payload.slice(10 + from * 64, 10 + from * 64 + length);
  const count = Number(`0x${slice(1, 64)}`), calls = [];
  if (count > 0 && count * 384 <= payload.length) {
    for (let i = 0, position = 2 + count; i < count; i++) {
      const size = Number(`0x${slice(position + 3, 64)}`);
      calls.push({ to: `0x${slice(position, 64).slice(24)}`, data: `0x${slice(position + 4, size * 2)}` });
      position += 4 + Math.ceil(size / 32);
    }
  }
  if (!calls.length || encodeCalls(calls) !== payload) throw new Error('Only pinned, allowlisted batches are permitted');
  return calls;
}

function validateBatch(method, params) {
  const [call, pin] = params;
  if (method === 'eth_getCode' ? call !== MULTICALL3 : method !== 'eth_call' || call?.to !== MULTICALL3) return validateRead(method, params);
  if (params.length !== 2 || !/^0x[0-9a-f]{64}$/.test(pin?.blockHash) || pin.requireCanonical !== true ||
      method === 'eth_call' && (Object.keys(call).length !== 2 || typeof call.data !== 'string')) {
    throw new Error('Only pinned, allowlisted batches are permitted');
  }
  if (method === 'eth_call') for (const read of decodeCalls(call.data)) validateRead('eth_call', [read, pin]);
}
export const createBatchRpc = options => createGuardedRpc(validateBatch, options);

// (bool success, bytes returnData)[], laid out one after another as the compiler encodes it.
function decodeResults(result, count) {
  const invalid = () => { throw new Error('Invalid batch response'); };
  if (typeof result !== 'string' || !/^0x[0-9a-f]*$/.test(result)) invalid();
  const at = index => {
    const value = result.slice(2 + index * 64, 66 + index * 64);
    return value.length === 64 ? Number(`0x${value}`) : invalid();
  };
  if (at(0) !== 32 || at(1) !== count) invalid();
  const values = [];
  let position = 2 + count;
  for (let i = 0; i < count; i++) {
    const success = at(position), size = at(position + 2), start = 2 + (position + 3) * 64;
    if (at(2 + i) !== (position - 2) * 32 || success > 1 || at(position + 1) !== 64 || start + size * 2 > result.length) invalid();
    values.push(success ? `0x${result.slice(start, start + size * 2)}` : null);
    position += 3 + Math.ceil(size / 32);
  }
  if (result.length !== 2 + position * 64) invalid();
  return values;
}

export async function verifyMulticall(rpc, pin) {
  const code = await rpc('eth_getCode', [MULTICALL3, pin]);
  if (typeof code !== 'string' || createHash('sha256').update(code.slice(2), 'hex').digest('hex') !== CODE_SHA256) {
    throw new Error('Unexpected Multicall3 bytecode');
  }
}

// Returns each read's raw answer in order, or null where that read alone failed.
export async function readBatched(rpc, calls, pin, { size = 1000, concurrency = 4 } = {}) {
  const results = [];
  let next = 0;
  const worker = async () => {
    while (next < calls.length) {
      const start = next, part = calls.slice(start, next += size);
      try {
        const values = decodeResults(await rpc('eth_call', [{ to: MULTICALL3, data: encodeCalls(part) }, pin]), part.length);
        values.forEach((value, i) => { results[start + i] = value; });
      } catch (error) { next = calls.length; throw error; }
    }
  };
  await Promise.all(Array.from({ length: concurrency }, worker));
  return results;
}
