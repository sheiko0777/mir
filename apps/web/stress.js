import {analyze, boundaries, positionsCsv} from './stress-engine.js';
const el = id => document.getElementById(id);
const usd = value => (Number(value)/1e8).toLocaleString('en-US',{style:'currency',currency:'USD'});
const units = value => (Number(value)/1e18).toLocaleString('en-US',{maximumFractionDigits:5});
const text = (id, value) => { el(id).textContent = value; };
let report, index = 3, generation = 0;

function render() {
  if (!report) return;
  const s = report.scenarios[index];
  const depth = report.ladder?.find(d=>d.bps===Number(el('limit').value))?.capacity;
  const coverage = row => !BigInt(row.sale) ? 'N/A' : depth ?
    (Number(depth)/Number(row.sale)).toLocaleString('en-US',{maximumFractionDigits:2})+'×' : 'Unknown';
  [...el('shocks').children].forEach((button,i)=>button.setAttribute('aria-pressed',String(i===index)));
  text('context',s.shock+'% decline · '+s.rows.length+' accounts with debt · '+s.zeroDebt+' without debt · '+report.failedReads+' failed reads · '+report.pairs+' with both assets');
  el('grid').innerHTML = [
    ['Below HF 1',s.bins[0]],['HF 1 to <1.10',s.near],['Exposed debt',usd(s.exposed)],['Depth / sale',coverage(s)]
  ].map(([label,value])=>'<div>'+label+'<b>'+value+'</b></div>').join('');
  el('matrix').innerHTML = report.scenarios.map((r,i)=>`<tr class="${i===index?'active':''}"><td>${r.shock?"−":""}${r.shock}%</td><td>${r.bins[0]}</td><td>${usd(r.exposed)}</td><td>${usd(r.repay)}</td><td>${units(r.sale)}</td><td>${coverage(r)}</td></tr>`).join('');
  text('depth',el('limit').value/100+'% shortfall limit · '+(depth ? 'Largest qualifying quote: '+units(depth)+' wstETH at the original block. N/A means no modeled sale.' :
    'Depth unknown. No qualifying quote supplied at this limit.'));
  el('chart').innerHTML = boundaries.map((label,i)=>`<span>${label}</span><span class="bar" style="width:${100*s.bins[i]/Math.max(1,...s.bins)}%"></span><span>${s.bins[i]}</span>`).join('');
  const rows = [...s.rows];
  if (el('sort').value==='debt') rows.sort((a,b)=>Number(BigInt(b.debt)-BigInt(a.debt)));
  el('positions').innerHTML = rows.slice(0,100).map(r=>`<tr><td>${r.id}</td><td>${(Number(r.hf)/1e18).toFixed(6)}</td><td>${usd(r.debt)}</td><td>${usd(r.cover)}</td><td>${units(r.offered)}</td></tr>`).join('');
  text('method','Showing up to 100 positions. Assumed repayment fraction: '+report.closeBps/100+'% of WETH debt. Protocol fee: '+report.feeBps/100+'% of the bonus.');
  text('source',(report.debtChecked ? report.debtDifferences+' debt differences within $0.00000010 tolerance' : 'Debt reconciliation unspecified')+' · Borrow filter: '+report.borrowFilter+' · blocks '+report.fromBlock+' through '+report.block+' · '+report.blockHash+' · pool '+(report.pool||'unknown')+' · '+report.model);
}
async function load(read) {
  const ticket=++generation;
  el('results').hidden=true;
  report=null;
  text('status','Checking snapshot…');
  try {
    const input=await read();
    if(ticket!==generation) return;
    report=analyze(input);
    index=3;
    el('shocks').replaceChildren(...report.scenarios.map((r,i)=>{
      const b=document.createElement('button');
      b.textContent=r.shock ? '−'+r.shock+'%' : 'Baseline';
      b.onclick=()=>{index=i;render();};
      return b;
    }));
    text('status',(report.kind==='synthetic'?'SYNTHETIC EXAMPLE · invented balances and quotes':'IMPORTED SAMPLE · partial coverage · '+report.timestamp)+' · Simulation only');
    render();
    el('results').hidden=false;
  } catch(e) {
    if(ticket===generation) text('status','Cannot load study. '+e.message);
  }
}
el('demo').onclick=()=>load(async()=> (await fetch('stress-demo.json')).json());
el('file').onchange=()=>load(async()=>{
  const file=el('file').files[0];
  if(!file || file.size>25000000) throw Error('Select a JSON file under 25 MB.');
  return JSON.parse(await file.text());
});
el('sort').onchange=el('limit').onchange=render;
el('print').onclick=()=>window.print();
function save(name,contents) {
  const a=document.createElement('a');
  a.href=URL.createObjectURL(new Blob([contents]));
  a.download=name;
  a.click();
  setTimeout(()=>URL.revokeObjectURL(a.href),1000);
}
el('json').onclick=()=>save('mir-risk.json',JSON.stringify(report,null,2));
el('csv').onclick=()=>save('mir-risk.csv',positionsCsv(report));
