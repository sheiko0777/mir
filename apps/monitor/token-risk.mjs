import { createRiskRpc, collectTokenEvidence } from '../../packages/adapters/token-risk.mjs';
import { assessTokenRisk } from '../../packages/risk/index.mjs';

try {
  const token = process.argv[2];
  if (process.argv.length !== 3 || !/^0x[0-9a-fA-F]{40}$/.test(token)) throw new Error('Usage: token-risk.mjs <token address>');
  const rpc = createRiskRpc({ url: process.env.MIR_PUBLIC_RPC_URL });
  const report = assessTokenRisk(await collectTokenEvidence(rpc, token.toLowerCase()));
  console.log(JSON.stringify(report, (_, v) => typeof v === 'bigint' ? v.toString() : v, 2));
} catch (error) {
  // No partial report: an interrupted check must not look like a clean one.
  console.error(JSON.stringify({ status: 'risk-check-unavailable', message: error.message }));
  process.exitCode = 1;
}
