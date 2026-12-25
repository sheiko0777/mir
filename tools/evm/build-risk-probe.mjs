// Rebuilds the simulated-call bytecode from source, or with --check verifies the committed files match.
// solc is not a project dependency; install it in a separate directory and pass its path.
import { createRequire } from 'node:module';
import { readFile, writeFile } from 'node:fs/promises';
import { resolve } from 'node:path';

const [solcDirectory, flag] = process.argv.slice(2);
if (!solcDirectory || (flag && flag !== '--check')) throw new Error('Usage: build-risk-probe.mjs <directory with solc@0.8.30 installed> [--check]');
const solc = createRequire(resolve(solcDirectory, 'package.json'))('solc');
if (!solc.version().startsWith('0.8.30+')) throw new Error(`Expected solc 0.8.30, found ${solc.version()}`);
const settings = { optimizer: { enabled: true, runs: 200 }, evmVersion: 'paris', metadata: { bytecodeHash: 'none', appendCBOR: false } };

async function build(name, output, select) {
  const source = `tools/evm/contracts/${name}`;
  const content = await readFile(new URL(`contracts/${name}`, import.meta.url), 'utf8');
  const result = JSON.parse(solc.compile(JSON.stringify({ language: 'Solidity', sources: { [name]: { content } },
    settings: { ...settings, outputSelection: { '*': { '*': ['evm.deployedBytecode.object'] } } } })));
  if (result.errors?.some(e => e.severity === 'error')) throw new Error(result.errors.map(e => e.formattedMessage).join('\n'));
  const code = Object.fromEntries(Object.entries(result.contracts[name])
    .filter(([, c]) => c.evm.deployedBytecode.object).map(([n, c]) => [n, `0x${c.evm.deployedBytecode.object}`]));
  const text = `${JSON.stringify({ source, compiler: 'solc-js 0.8.30', settings, runtimeBytecode: select(code) }, null, 2)}\n`;
  const target = new URL(output, import.meta.url);
  if (!flag) await writeFile(target, text);
  else if (await readFile(target, 'utf8') !== text) throw new Error(`${output} does not match its source`);
}

await build('TokenTradeProbe.sol', '../../packages/risk/trade-probe.json', code => code.TokenTradeProbe);
await build('RouteGasProbe.sol', '../../packages/adapters/route-gas-probe.json', code => code.RouteGasProbe);
await build('HostileTokens.sol', 'contracts/hostile-tokens.json', code => code);
console.log(flag ? 'Committed bytecode matches its source' : 'Bytecode rebuilt');
