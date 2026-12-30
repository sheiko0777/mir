// Read-only Aave V3 Arbitrum sample. No wallet, ABI library or bot runtime.
import {writeFile} from 'node:fs/promises';
import {analyze} from '../../apps/web/stress-engine.js';
const pool='0x794a61358d6845594f94dc1db02a252b5b4814ad';
const wst='0x5979d7b546e38e414f7e9822514be443a4800529', weth='0x82af49447d8a07e3bd95bd0d56f35241523fbab1';
const borrow='0xb3d084820fb1a9decffb176436bd02558d15fac9b0ddfed8c465bc7359d7dce0';
const factory='0x1f98431c8ad98523631ae4a59f267346ea31f984', quoter='0x61ffe014ba17989e743c5f6cb21bf9697530b21e';
const hex=n=>'0x'+n.toString(16), addr=n=>'0x'+BigInt(n).toString(16).padStart(40,'0');
const wad=10n**18n;
const [, ,output,span='5000',target] = process.argv;
if (!output || !Number.isSafeInteger(+span) || +span<1 || +span>500000) throw Error('Use capture.mjs new-file.json [1..500000 blocks] [end block]');
const endpoint=process.env.MIR_ARB_RPC || 'https://arb1.arbitrum.io/rpc';
if (!endpoint.startsWith('https://')) throw Error('HTTPS required');
let seq=0;
async function rpc(method,params) {
  const id=++seq;
  for(let attempt=0; ;attempt++){
    try {
      const res=await fetch(endpoint,{method:'POST',redirect:'error',signal:AbortSignal.timeout(15000),
        headers:{'Content-Type':'application/json'},body:JSON.stringify({jsonrpc:'2.0',id,method,params})});
      if(!res.ok) throw Error('HTTP '+res.status);
      const data=await res.json();
      if(data.id!==id || data.result==null) throw Error(method+' failed '+(data.error?.code??''));
      return data.result;
    } catch(e) {
      if(attempt===2) throw e;
      await new Promise(resolve=>setTimeout(resolve,500*(attempt+1)));
    }
  }
}
if(BigInt(await rpc('eth_chainId',[]))!==42161n) throw Error('Wrong network');
const block=target?Number(target):Number(await rpc('eth_blockNumber',[]))-64;
if(!Number.isSafeInteger(block)||block<+span) throw Error('Invalid block');
const tag=hex(block), fromBlock=block-Number(span)+1;
const header=()=>rpc('eth_getBlockByNumber',[tag,false]);
const {hash:blockHash,timestamp:time}=await header();
const wethOnly=process.argv[5]==='weth';
const ids=new Set();
for(let start=fromBlock;start<=block;start+=10000) {
  const logs=await rpc('eth_getLogs',[{address:pool,topics:wethOnly?[borrow,'0x'+weth.slice(2).padStart(64,'0')]:[borrow],fromBlock:hex(start),toBlock:hex(Math.min(block,start+9999))}]);
  for(const log of logs) {
    if(log.removed || log.address.toLowerCase()!==pool || log.topics[0]!==borrow) throw Error('Invalid Borrow log');
    ids.add(addr(log.topics[2]));
  }
}
console.log('Block',block,'Borrow beneficiaries',ids.size);
if(!ids.size || ids.size>250) throw Error('Adjust the block range to include 1-250 accounts');
async function call(to,selector,...args) {
  const data='0x'+selector+args.map(x=>BigInt(x).toString(16).padStart(64,'0')).join('');
  const raw=await rpc('eth_call',[{to,data},tag]);
  if(!/^0x([0-9a-f]{64})+$/i.test(raw)) throw Error('Invalid return for '+selector);
  return raw.slice(2).match(/.{64}/g).map(x=>BigInt('0x'+x));
}
const provider=addr((await call(pool,'0542975c'))[0]);
const oracle=addr((await call(provider,'fca513a8'))[0]);
if((await call(oracle,'8c89b64f'))[0]!==100000000n) throw Error('Unsupported oracle unit');
const [offset,count,...tokens]=await call(pool,'d1946dbc');
if(offset!==32n || count!==BigInt(tokens.length)) throw Error('Malformed reserve list');
const reserves=[];
for(let i=0;i<tokens.length;i+=4) {
  reserves.push(...await Promise.all(tokens.slice(i,i+4).map(async token=>{
    const r=await call(pool,'35ea6a75',token);
    const bits=shift=>r[0]>>BigInt(shift)&65535n;
    return {asset:addr(token),id:r[7],lt:bits(16),bonus:bits(32),fee:bits(152),unit:10n**(bits(48)&255n),
      supply:addr(r[8]),variable:addr(r[10])};
  })));
}
const prices=new Map();
async function price(asset) {
  if(!prices.has(asset)) {
    const [value]=await call(oracle,'b3596f07',asset);
    if(!value) throw Error('Missing oracle price');
    prices.set(asset,value);
  }
  return prices.get(asset);
}
const w= reserves.find(r=>r.asset===wst);
if(w?.unit!==wad) throw Error('wstETH reserve missing');
const accounts=[];
for(const id of ids) {
  const [base,[config],[mode]]=await Promise.all(['bf92857c','4417a583','eddf1b79'].map(sel=>call(pool,sel,id)));
  const [ltv,modeLT,modeBonus]=mode?await call(pool,'b286f467',mode):[];
  const mask=mode?(await call(pool,'b0771dba',mode))[0]:0n;
  const category=r=>Boolean(mask & (1n<<r.id));
  let otherWeighted=0n,enabledWstWei=0n,wstDebtWei=0n,wethDebt=0n,otherDebt=0n;
  for(const r of reserves) {
    const flags=config>>(2n*r.id)&3n;
    if(!flags) continue;
    const p=await price(r.asset);
    if(flags&2n) {
      const [balance]=await call(r.supply,'70a08231',id);
      if(r===w) enabledWstWei=balance;
      else otherWeighted+=balance*p/r.unit*(category(r)?modeLT:r.lt);
    }
    if(flags&1n) {
      const [balance]=await call(r.variable,'70a08231',id);
      if(r===w) wstDebtWei=balance;
      else if(r.asset===weth) wethDebt=balance*p/r.unit;
      else otherDebt+=(balance*p+r.unit-1n)/r.unit;
    }
  }
  const debt=otherDebt+wethDebt+(wstDebtWei*await price(wst)+wad-1n)/wad;
  const debtDeltaUsd8=base[1]-debt;
  if(debtDeltaUsd8>10n || debtDeltaUsd8< -10n || Boolean(debt)!==Boolean(base[1])) throw Error('Debt delta '+(base[1]-debt)+' for '+id);
  accounts.push({id,debtDeltaUsd8,blockHash,enabledWstWei,wstDebtWei,wethDebt,otherDebt,otherWeighted,
    thresholdBps:category(w)?modeLT:w.lt,bonusBps:(category(w)?modeBonus:w.bonus)-10000n,hfWad:base[5],mode});
}
const wstEthUsd=await price(wst);
let route=null;
try {
  const tier=100;
  const [pair]=await call(factory,'1698ee82',wst,weth,tier);
  if(!pair) throw Error('No 1 bp pool');
  const points=[];
  for(const size of [1n,5n,10n,25n,50n,100n,250n,500n,1000n]) {
    const inputWei=size*wad;
    const [outputWei]=await call(quoter,'c6a5026a',wst,weth,inputWei,tier,0);
    points.push({inputWei,outputWei});
  }
  route={blockHash,pool:addr(pair),tier,referenceWad:wstEthUsd*wad/await price(weth),points};
} catch { console.warn('No complete quote ladder. Depth unknown.'); }
if((await header()).hash!==blockHash) throw Error('Block changed');
const snapshot={version:1,chainId:42161,kind:'snapshot',block,blockHash,fromBlock,
  timestamp:new Date(Number(time)*1000).toISOString(),oracleValid:true,failedReads:0,
  borrowFilter:wethOnly?'WETH':'all',oracle,pool,closeBps:'5000',feeBps:w.fee,wstEthUsd,accounts,route};
const json=JSON.stringify(snapshot,(_,v)=>typeof v==='bigint'?String(v):v,2);
const report=analyze(JSON.parse(json));
await writeFile(output,json,{flag:'wx',mode:0o600});
console.table(report.scenarios.map(({shock,bins,sale})=>({shock,belowOne:bins[0],sale})));
