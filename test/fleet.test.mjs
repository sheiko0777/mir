import test from 'node:test';
import assert from 'node:assert/strict';
import { createMirServer } from '../apps/server/server.mjs';

test('fleet exposes only aggregate status and fails closed', async t => {
  let calls = 0;
  const server = createMirServer({ fleetFetch: async (url, options) => {
    calls++;
    assert.equal(url, 'http://127.0.0.1:8050/api/fleet');
    assert.equal(options.redirect, 'error');
    if (calls === 2) return Response.json({ bots: [] });
    if (calls > 2) throw new Error('private details');
    return Response.json({ mode: 'PAPER', wallet: 'private',
      bots: [{ status: 'RUNNING' }, { status: 'STOPPED' }] });
  } });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  t.after(() => server.close());
  const url = 'http://127.0.0.1:' + server.address().port + '/api/fleet';
  assert.equal((await fetch(url, { method: 'POST' })).status, 405);
  assert.equal(calls, 0);
  assert.deepEqual(await (await fetch(url)).json(), { mode: 'PAPER', total: 2, running: 1 });
  for (let i = 0; i < 2; i++) {
    const response = await fetch(url);
    assert.equal(response.status, 503);
    assert.deepEqual(await response.json(), { error: 'Fleet unavailable' });
  }
});
