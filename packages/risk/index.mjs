// Risk indicators from pinned evidence. An absent indicator is never proof that a token is safe.
export const RISK_POLICY = Object.freeze({ minWethReserve: 5n * 10n ** 18n, minBurnedLpBps: 9500n,
  maxOwnerBps: 1000n, reportedLossBps: 100n, extremeLossBps: 5000n });

// Selectors checked against an independent keccak-256 implementation.
export const PRIVILEGED_SELECTORS = Object.freeze({
  mint: { '40c10f19': 'mint(address,uint256)', 'a0712d68': 'mint(uint256)', '4e6ec247': '_mint(address,uint256)',
    'cc872b66': 'issue(uint256)' },
  restrict: { 'f9f92be4': 'blacklist(address)', '404e5129': 'blacklist(address,bool)', '0ecb93c0': 'addBlackList(address)',
    '455a4396': 'blacklistAddress(address,bool)', '153b0d1e': 'setBlacklist(address,bool)', 'ad2bb1b3': 'blockAddress(address)',
    'b515566a': 'setBots(address[])', 'd34628cc': 'addBots(address[])', 'ffecf516': 'addBot(address)',
    '342aa8b5': 'setBot(address,bool)', '8d1fdf2f': 'freeze(address)' },
  pause: { '8456cb59': 'pause()', 'c2e5ec04': 'setTradingEnabled(bool)', '16c38b3c': 'setPaused(bool)',
    '17700f01': 'disableTrading()', '8f70ccf7': 'setTrading(bool)' },
  tradingTerms: { '69fe0e2d': 'setFee(uint256)', '0b78f9c0': 'setFees(uint256,uint256)', 'c647b20e': 'setTaxes(uint256,uint256)',
    '2e5bb6ff': 'setTax(uint256)', '6db79437': 'updateFees(uint256,uint256)', '8095d564': 'updateBuyFees(uint256,uint256,uint256)',
    'c17b5b8c': 'updateSellFees(uint256,uint256,uint256)', '8cd09d50': 'setSellTax(uint256)', 'dc1052e2': 'setBuyTax(uint256)',
    'cec10c11': 'setFees(uint256,uint256,uint256)', 'c0324c77': 'setParams(uint256,uint256)', 'ec28438a': 'setMaxTxAmount(uint256)',
    '203e727e': 'updateMaxTxnAmount(uint256)', 'c18bc195': 'updateMaxWalletAmount(uint256)', 'ea1644d5': 'setMaxWalletSize(uint256)',
    'd543dbeb': 'setMaxTxPercent(uint256)', '3aa633aa': 'setRule(bool,address,uint256,uint256)' }
});

// Walks opcodes so that bytes inside push data are not mistaken for instructions.
export function scanBytecode(code) {
  if (typeof code !== 'string' || !/^0x(?:[0-9a-f]{2})*$/.test(code)) throw new Error('Invalid bytecode');
  let bytes = Buffer.from(code.slice(2), 'hex');
  const size = bytes.length;
  if (size > 2) {
    // The compiler appends CBOR metadata whose hash bytes are not instructions.
    const start = size - 2 - bytes.readUInt16BE(size - 2);
    if (start > 0 && bytes[start] >= 0xa1 && bytes[start] <= 0xa4) bytes = bytes.subarray(0, start);
  }
  const selectors = new Set();
  let delegates = false;
  for (let i = 0; i < bytes.length; i++) {
    const op = bytes[i];
    if (op === 0xf4 || op === 0xf2) delegates = true;
    if (op >= 0x60 && op <= 0x7f) {
      if (op === 0x63) selectors.add(bytes.subarray(i + 1, i + 5).toString('hex'));
      i += op - 0x5f;
    }
  }
  return { size, delegates, selectors };
}

const bps = (part, whole) => part * 10000n / whole;
const lossBps = (actual, quoted) => actual >= quoted ? 0n : bps(quoted - actual, quoted);

export function assessTokenRisk(evidence, policy = RISK_POLICY) {
  const { code, proxy, implementationCode, owner, totalSupply, pools, simulation } = evidence;
  const checks = [];
  const add = (id, status, reason, details = {}, critical = false) => checks.push({ id, status, reason, critical, details });
  const own = scanBytecode(code);
  const logic = proxy ? implementationCode && scanBytecode(implementationCode) : own;
  // An account delegating under EIP-7702 carries a 23-byte marker, not a token contract.
  if (!own.size || code.startsWith('0xef0100')) add('CONTRACT_CODE', 'fail', 'NOT_A_CONTRACT', { size: own.size }, true);
  else add('CONTRACT_CODE', 'pass', 'CODE_PRESENT', { size: own.size });

  if (proxy && proxy.kind !== 'eip1167-clone') add('UPGRADEABILITY', 'fail', 'UPGRADEABLE_PROXY', { ...proxy });
  else if (!logic || logic.delegates) add('UPGRADEABILITY', 'unknown', 'DELEGATECALL_PRESENT', { ...proxy });
  else add('UPGRADEABILITY', 'pass', 'NO_PROXY_PATTERN_FOUND', { ...proxy });

  if (owner.state === 'renounced') add('OWNERSHIP', 'pass', 'OWNER_IS_ZERO_ADDRESS');
  else add('OWNERSHIP', 'unknown', owner.state === 'held' ? 'OWNER_ACTIVE' : 'OWNER_NOT_READABLE', { owner: owner.address });

  for (const [power, known] of Object.entries(PRIVILEGED_SELECTORS)) {
    const id = `POWER_${power.replace(/[A-Z]/g, c => `_${c}`).toUpperCase()}`;
    const found = logic ? Object.keys(known).filter(s => logic.selectors.has(s)).map(s => known[s]) : [];
    if (!logic) add(id, 'unknown', 'IMPLEMENTATION_UNAVAILABLE');
    else if (!found.length) add(id, 'pass', 'NO_KNOWN_FUNCTION_FOUND');
    // Without an owner the function may be dead, or controlled by a role this check cannot see.
    else add(id, owner.state === 'held' ? 'fail' : 'unknown', owner.state === 'held' ? 'OWNER_MAY_CONTROL' : 'CONTROLLER_UNKNOWN', { functions: found });
  }

  const pool = pools.reduce((best, p) => !best || p.wethReserve > best.wethReserve ? p : best, null);
  if (!pool) {
    add('LIQUIDITY_DEPTH', 'unknown', 'NO_SUPPORTED_WETH_POOL');
    add('LP_CUSTODY', 'unknown', 'NO_SUPPORTED_WETH_POOL');
  } else {
    const deep = pool.wethReserve >= policy.minWethReserve;
    add('LIQUIDITY_DEPTH', deep ? 'pass' : 'fail', deep ? 'ABOVE_POLICY_MINIMUM' : 'BELOW_POLICY_MINIMUM',
      { venue: pool.venue, pool: pool.address, wethReserve: pool.wethReserve, minimum: policy.minWethReserve });
    if (!pool.lpSupply) add('LP_CUSTODY', 'unknown', 'LP_SUPPLY_EMPTY', { pool: pool.address });
    else {
      const burnedBps = bps(pool.lpBurned, pool.lpSupply), ownerBps = bps(pool.lpOwner, pool.lpSupply);
      const tokenBps = bps(pool.lpToken, pool.lpSupply);
      const details = { pool: pool.address, burnedBps, ownerBps, tokenBps };
      if (ownerBps >= policy.maxOwnerBps) add('LP_CUSTODY', 'fail', 'LP_HELD_BY_OWNER', details);
      else if (burnedBps >= policy.minBurnedLpBps) add('LP_CUSTODY', 'pass', 'LP_BURNED', details);
      // Often a deliberate burn, but only the token's own code decides whether it can be withdrawn.
      else if (burnedBps + tokenBps >= policy.minBurnedLpBps) add('LP_CUSTODY', 'unknown', 'LP_HELD_BY_TOKEN_CONTRACT', details);
      else add('LP_CUSTODY', 'unknown', 'LP_HOLDERS_UNIDENTIFIED', details);
    }
  }

  if (!simulation || simulation.stage < 4) {
    add('BUY_SELL_SIMULATION', 'unknown', ['NO_QUOTE', 'BUY_REVERTED', 'BUY_RETURNED_NOTHING', 'APPROVE_REVERTED'][simulation?.stage] ??
      (pool ? 'SIMULATION_UNAVAILABLE' : 'NO_SUPPORTED_WETH_POOL'), { ...simulation });
  } else if (simulation.stage === 4) add('BUY_SELL_SIMULATION', 'fail', 'SELL_REVERTED', { ...simulation }, true);
  else {
    const buyLossBps = lossBps(simulation.received, simulation.quotedBuy);
    const sellLossBps = simulation.quotedSell ? lossBps(simulation.returned, simulation.quotedSell) : 10000n;
    const worst = buyLossBps > sellLossBps ? buyLossBps : sellLossBps;
    const details = { ...simulation, buyLossBps, sellLossBps };
    if (worst >= policy.extremeLossBps) add('BUY_SELL_SIMULATION', 'fail', 'EXTREME_TRANSFER_LOSS', details, true);
    else if (worst >= policy.reportedLossBps) add('BUY_SELL_SIMULATION', 'fail', 'TRANSFER_LOSS', details);
    else add('BUY_SELL_SIMULATION', 'pass', 'ROUND_TRIP_COMPLETED', details);
  }

  const share = balance => totalSupply && balance !== null ? bps(balance, totalSupply) : null;
  const holders = { ownerBps: share(owner.balance), tokenBps: share(evidence.selfBalance) };
  if (holders.ownerBps !== null && holders.ownerBps >= policy.maxOwnerBps) add('HOLDER_CONCENTRATION', 'fail', 'OWNER_HOLDS_SUPPLY', holders);
  else add('HOLDER_CONCENTRATION', 'unknown', 'HOLDER_LIST_UNAVAILABLE', holders);
  add('TOKEN_AGE', 'unknown', 'ARCHIVE_ACCESS_REQUIRED');

  const count = status => checks.filter(c => c.status === status).length;
  const failed = checks.filter(c => c.status === 'fail');
  return { schemaVersion: 1, platform: 'MIR', engine: 'LXR', mode: 'read-only-token-risk', chainId: 1, token: evidence.token,
    blockNumber: evidence.blockNumber, blockHash: evidence.blockHash, observedAtMs: evidence.observedAtMs, capturedAtMs: evidence.capturedAtMs,
    level: failed.some(c => c.critical) ? 'HIGH' : failed.length ? 'ELEVATED' : count('unknown') ? 'INCOMPLETE' : 'NO_INDICATORS_FOUND',
    counts: { pass: count('pass'), fail: count('fail'), unknown: count('unknown') }, checks, policy: { ...policy },
    limitations: ['Not a security audit. A passed check means its indicator was not found, not that the token is safe.',
      'The simulated sale happens in the same block as the purchase, from a contract. Cooldown or anti-contract rules can fail it, and a trap that activates later can pass it.',
      'Function names are matched against a fixed list; renamed or hidden controls are not detected.',
      'Only WETH pools on Uniswap V2 and SushiSwap V2 are inspected.'] };
}
