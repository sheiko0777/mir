// USD values use 8 decimals. The scenario model never sends a transaction.
const WAD = 10n ** 18n, BPS = 10000n;
const requireValue = (ok, message) => { if (!ok) throw Error(message); };
function uint(x, min = 0n, max = 2n ** 256n - 1n) {
  requireValue(typeof x === 'string' && /^(0|[1-9]\d{0,77})$/.test(x) &&
    BigInt(x) >= min && BigInt(x) <= max, 'Invalid unsigned integer or basis points');
  return BigInt(x);
}
const bp = x => uint(x, 0n, BPS);
const cmp = (a,b) => a < b ? -1 : a > b ? 1 : 0;
const address = x => typeof x === 'string' && /^0x[\da-f]{40}$/i.test(x) && BigInt(x) !== 0n;
export const boundaries = ['<1','1–1.01','1.01–1.02','1.02–1.05','1.05–1.10','≥1.10'];
export function bucket(hf) {
  return [100n,101n,102n,105n,110n].filter(n => hf >= n * WAD / 100n).length;
}
function depth(s) {
  if (s.route == null) return null;
  const r = s.route;
  requireValue(r.blockHash === s.blockHash && address(r.pool) && Array.isArray(r.points) &&
    r.points.length > 0 && r.points.length <= 128,'Invalid route or mixed blocks');
  const ref = uint(r.referenceWad,1n);
  let prev = 0n, last = 0n;
  const limits = [50,100,200].map(bps => ({bps, capacity:null}));
  for (const point of r.points) {
    const x = uint(point.inputWei,1n), y = uint(point.outputWei,1n);
    requireValue(x > prev && y >= last,'Invalid quote ladder');
    for (const limit of limits) {
      if (y * WAD * BPS >= ref * x * (BPS - BigInt(limit.bps))) limit.capacity = x;
    }
    prev = x; last = y;
  }
  return limits;
}

export function analyze(s) {
  requireValue(s?.version === 1 && s.chainId === 42161 && ['synthetic','snapshot'].includes(s.kind) &&
    typeof s.blockHash === 'string' && /^0x[a-f0-9]{64}$/.test(s.blockHash) &&
    Number.isSafeInteger(s.block) && s.block > 0 && Number.isSafeInteger(s.fromBlock) &&
    s.fromBlock > 0 && s.fromBlock <= s.block && Number.isFinite(Date.parse(s.timestamp)) &&
    ['WETH','all',undefined].includes(s.borrowFilter) && s.oracleValid === true && Number.isSafeInteger(s.failedReads) && s.failedReads >= 0 &&
    Array.isArray(s.accounts) && s.accounts.length > 0 && s.accounts.length <= 50000,
    'Missing or invalid snapshot, block, cohort or oracle status');
  const price = uint(s.wstEthUsd,1n), close = uint(s.closeBps,1n,BPS);
  const fee = bp(s.feeBps), seen = new Set(), ladder = depth(s);
  const accounts = s.accounts.map(a => {
    requireValue(address(a.id) && !seen.has(a.id.toLowerCase()) && a.blockHash === s.blockHash,
      'Duplicate or invalid borrower, or mixed blocks');
    seen.add(a.id.toLowerCase());
    if (a.debtDeltaUsd8 !== undefined) requireValue(/^-?(?:10|[0-9])$/.test(String(a.debtDeltaUsd8)), "Debt reconciliation failed");
    const weth = uint(a.wethDebt), debt = uint(a.otherDebt);
    return {id:a.id.toLowerCase(), weth, debt, balance:uint(a.enabledWstWei), wstDebt:uint(a.wstDebtWei),
      weighted:uint(a.otherWeighted), threshold:bp(a.thresholdBps), bonus:bp(a.bonusBps),
      hf:weth + debt + BigInt(a.wstDebtWei) ? uint(a.hfWad) : null};
  });
  let parityFailures = 0;
  const scenarios = [0,1,3,5,10,20].map(shock => {
    const px = price * BigInt(100-shock) / 100n;
    requireValue(px > 0n,'Invalid stressed price');
    const bins = boundaries.map(() => 0), rows = [];
    let exposed = 0n, repay = 0n, sale = 0n;
    for (const a of accounts) {
      const debt = a.debt + a.weth + (a.wstDebt * px + WAD - 1n) / WAD;
      if (!debt) continue;
      const col = a.balance * px / WAD;
      const weighted = a.weighted + col * a.threshold;
      const hf = weighted * WAD / (debt * BPS);
      if (!shock && (hf > a.hf + WAD/10000n || hf + WAD/10000n < a.hf ||
          (hf < WAD) !== (a.hf < WAD))) parityFailures++;
      bins[bucket(hf)]++;
      let cover = 0n, offered = 0n;
      if (hf < WAD) {
        exposed += debt;
        if (a.threshold > 0n) {
          const cap = col * BPS / (BPS + a.bonus);
          const target = a.weth * close / BPS;
          cover = cap < target ? cap : target;
          const bonus = cover * a.bonus / BPS;
          offered = (cover + bonus - bonus * fee / BPS) * WAD / px;
          repay += cover; sale += offered;
        }
      }
      rows.push({id:a.id,hf,debt,cover,offered});
    }
    rows.sort((a,b) => cmp(a.hf,b.hf) || cmp(a.id,b.id));
    return {shock,bins,near:bins.slice(1,5).reduce((x,y)=>x+y),exposed,repay,sale,rows,
      zeroDebt:accounts.length-rows.length};
  });
  requireValue(!parityFailures, 'Baseline HF parity failed for '+parityFailures+' account(s). Review inputs.');
  return JSON.parse(JSON.stringify({model:'mir-screen-v1',
    debtDifferences:s.accounts.filter(a=>Number(a.debtDeltaUsd8)).length,
    debtChecked:s.accounts.every(a=>a.debtDeltaUsd8!==undefined),
    pairs:accounts.filter(a=>a.balance && a.weth).length,borrowFilter:s.borrowFilter??'unspecified',kind:s.kind,chainId:s.chainId,block:s.block,
    blockHash:s.blockHash,timestamp:s.timestamp,fromBlock:s.fromBlock,failedReads:s.failedReads,
    closeBps:s.closeBps,feeBps:s.feeBps,pool:s.route?.pool ?? null,ladder,scenarios},
    (_,v) => typeof v === 'bigint' ? v.toString() : v));
}

export function positionsCsv(report) {
  return ['kind,block,shock_pct,address,hf_wad,debt_usd8,repay_usd8,offered_wei',
    ...report.scenarios.flatMap(s=>s.rows.map(r=>[report.kind,report.block,s.shock,r.id,r.hf,r.debt,r.cover,r.offered].join(',')))].join('\n');
}
