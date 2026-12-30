# Aave V3 Arbitrum stress study

Use Node 24. The optional collector reads Arbitrum One without credentials, signing, trading or access to the fleet. It requests the public Arbitrum endpoint unless MIR_ARB_RPC specifies another HTTPS RPC. Historical calls may need an archive provider.

```sh
mkdir -p data
node tools/stress/capture.mjs data/sample.json 500000 538184401 weth
npm run stress -- data/sample.json data/study
npm start
```

Open /stress.html and select sample.json. Alternatively, open the generated report.html in a browser. The export directory also contains raw input, CSV files, a JSON report and SHA-256 checksums. Treat the directory as private until reviewed. Use a new input filename and output directory for every capture. For an offline run use apps/web/stress-demo.json instead of data/sample.json. The demo is invented.

## Scope

Arguments after the filename are block count (1–500000), inclusive end block (default head minus 64), and optional weth filter. The filter applies to the Borrow event reserve. This cohort includes onBehalfOf accounts, even when the debt was subsequently repaid. Historical borrowers outside the range can be missing. No debt-coverage percentage or census is inferred. Split ranges above 250 accounts. Do not add counts from overlapping cohorts.

The collector checks chain ID, reads the pool and oracle at one height and checks the header hash again before writing. It uses variable debt, enabled aToken balances and eMode collateral parameters. Each debt valuation rounds up to USD8. The absolute difference from Aave totalDebtBase must be at most 10 USD8 units ($0.00000010), with identical zero status. Per-account differences are saved. HF parity must be within 0.0001 with no change in eligibility at 1. Imported files are user assertions. Block labels, oracle validity and aggregate inputs require independent review. Oracle validity here checks positive prices and units only. It does not certify freshness.

## Model

Amounts ending in Wei are 18-decimal units. Dollar fields are USD8 integers. otherWeighted is the sum of each other enabled collateral value in USD8 multiplied by its effective threshold in basis points. otherDebt excludes WETH and wstETH. bonusBps is the incremental bonus. All token amounts, rates and HF values are decimal strings. Rounding for display never determines a bin.

Reprice wstETH debt and collateral relative to unchanged ETH. Use [1,1.10) for near accounts and HF below 1 separately. Exposed debt includes the full debt of every account below 1. Repay is a screening approximation with a fixed fraction of WETH debt capped by enabled wstETH divided by one plus bonus. Deduct the protocol share of bonus from collateral offered. This omits the deployment-specific close factor, residual rules, liquidation grace periods, gas and execution ordering. No profit or bad debt is inferred.

The collector uses Uniswap V3 factory getPool and QuoterV2 quoteExactInputSingle for one 100-fee route. Compare outputs to the original oracle ratio. The largest passing sampled size at 50, 100 or 200 bps is not an estimate of maximum depth. It is not shocked liquidity. No quote means unknown. No modeled sale means coverage is undefined. LXR's existing chain-1 sizing policy remains unchanged.

## Release checks

Run npm test. Verify the manifest against the files, rerun from input.json in a new directory, and compare reports. Before publication independently check oracle freshness, contract versions, one position and one pool quote. A new capture can differ due to an RPC error or reorg. Never replace a failed capture with the example.

## Arbitrum case study · 30 December 2026

[Market brief](studies/538188840/MIR-market-brief.pdf) · [Scenario results](studies/538188840/scenarios.csv) · [Proposed pilot scope](studies/538188840/MIR-pilot-offer.pdf)

Blocks 537,688,841 through 538,188,840 cover 500,000 blocks. The WETH Borrow filter identified 17 beneficiaries. The liquidation event search covered all pairs in the same Aave pool. Those populations differ. The CSV reports debt and repayment in units of 10^-8 USD and collateral sales in wei. The pilot fee is a proposal.

To repeat the position study with an archive RPC, run the following from the repository root with an existing data directory and fresh output paths.

```sh
node tools/stress/capture.mjs data/study-538188840.json 500000 538188840 weth
npm run stress -- data/study-538188840.json data/replay-538188840
diff docs/studies/538188840/scenarios.csv data/replay-538188840/scenarios.csv
```

The separate historical margin screen used receipt gasUsed times effectiveGasPrice and prior-block Uniswap V3 quotes at fee tier 500. Two transactions remained unresolved after screening for gas exceeding collateral and estimating swap proceeds where available. The position replay does not reproduce that separate screen.
