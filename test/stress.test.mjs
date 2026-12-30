import test from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {analyze,bucket,positionsCsv} from '../apps/web/stress-engine.js';
const sample=()=>JSON.parse(readFileSync(new URL('../apps/web/stress-demo.json',import.meta.url)));
test('raw health boundaries have no gap or overlap',()=>{
  for(const [i,n] of [100n,101n,102n,105n,110n].entries()){
    const edge=n*10n**16n;
    assert.equal(bucket(edge-1n),i);
    assert.equal(bucket(edge),i+1);
    assert.equal(bucket(edge+1n),i+1);
  }
});
test('control, shocks, single-route depth, and replay',()=>{
  const s=sample(),r=analyze(s);
  assert.deepEqual(r,analyze(s));
  assert.deepEqual(r.scenarios.map(x=>x.shock),[0,1,3,5,10,20]);
  assert.deepEqual(r.ladder.map(x=>x.capacity),[400,800,1600].map(x=>x+'000000000000000000'));
  assert.equal(positionsCsv(r).split('\n').length,73);
  const base=r.scenarios[0];
  assert.equal(base.bins[0],1);
  assert.equal(base.near,8);
  assert.equal(base.repay,'101500000000000');
  assert.equal(base.sale,'424270000000000000000');
  for(const row of r.scenarios) assert.equal(row.bins.reduce((a,b)=>a+b),12);
});
test('mixed blocks, duplicates, bad prices and mismatched baseline stop the run',()=>{
  for(const change of [s=>s.accounts.push(s.accounts[0]),s=>s.accounts[0].blockHash='other',
    s=>s.route.blockHash='other',s=>s.oracleValid=false,s=>s.wstEthUsd='0',s=>s.accounts[0].hfWad='0',
    s=>s.route.points.reverse(),s=>s.accounts[0].wethDebt='-1']){
    const s=sample();change(s);assert.throws(()=>analyze(s));
  }
});
test('zero debt, missing quotes, and collateral cap',()=>{
  const s=sample();
  s.route=null;
  s.accounts[1].wethDebt='0';
  s.accounts[0].enabledWstWei='1000000000000000000';
  s.accounts[0].hfWad=String(10n**18n/1015n);
  const r=analyze(s);
  assert.equal(r.ladder,null);
  assert.equal(r.scenarios[0].zeroDebt,1);
  assert.ok(BigInt(r.scenarios[0].sale)<=10n**18n);
});
test('relative shocks reprice debt too and leave independent collateral intact',()=>{
  const s=sample(),a=s.accounts[0];
  Object.assign(a,{wethDebt:'0',wstDebtWei:a.enabledWstWei,enabledWstWei:'0',
    otherWeighted:'2500000000000000000',hfWad:'1000000000000000000'});
  const row=analyze(s).scenarios.at(-1).rows.find(r=>r.id===a.id);
  assert.equal(row.hf,'1250000000000000000');
  assert.equal(row.cover,'0');
});
