import {readFile,mkdir,writeFile} from 'node:fs/promises';
import {createHash} from 'node:crypto';
import {join} from 'node:path';
import {analyze,positionsCsv} from '../../apps/web/stress-engine.js';
const [, ,file,dir] = process.argv;
if (!file || !dir) throw Error('Usage: npm run stress -- input.json new-directory');
const raw = await readFile(file);
const report = analyze(JSON.parse(raw));
const digest = data => createHash('sha256').update(data).digest('hex');
const web = name => readFile(new URL('../../apps/web/'+name,import.meta.url),'utf8');
const [template,engine,ui,demo] = await Promise.all(['stress.html','stress-engine.js','stress.js','stress-demo.json'].map(web));
// Embed data as a JS string with HTML delimiters escaped. Never execute input.
const embed = json => JSON.stringify(String(json)).replaceAll('<','\\u003c');
const script = engine.replaceAll('export function ','function ')+'\n'+
  ui.slice(ui.indexOf('\n')).replace("async()=> (await fetch('stress-demo.json')).json()",()=> 'async()=>JSON.parse('+embed(demo)+')')+
  '\nload(async()=>JSON.parse('+embed(raw)+'));';
const html = template.replace(/<a href="index.html">.*?<\/a><a href="lab.html">.*?<\/a>/,'<strong>MIR / RISK</strong>')
  .replace('<script type="module" src="stress.js"></script>',()=>'<script type="module">'+script+'</script>');
const scenarios = ['kind,block,shock_pct,below_one,near,exposed_usd8,repay_usd8,sale_wei',
  ...report.scenarios.map(s=>[report.kind,report.block,s.shock,s.bins[0],s.near,s.exposed,s.repay,s.sale].join(','))].join('\n');
await mkdir(dir);
const files = {'report.html':html,'scenarios.csv':scenarios,'input.json':raw,'report.json':JSON.stringify(report,null,2),'positions.csv':positionsCsv(report)};
const manifest = {};
for (const [name,data] of Object.entries(files)) {
  await writeFile(join(dir,name),data);
  manifest[name] = digest(data);
}
await writeFile(join(dir,'manifest.json'),JSON.stringify(manifest,null,2));
console.log(report.kind, report.block, dir);
