# How mxlot would work

[![mxlot architecture diagram: agent runtime, shared workspace, handoffs, and execution boundary](architecture.png)](architecture.html)

[Open the standalone HTML diagram](architecture.html) in a browser for readable labels.

See the [agent runtime diagram](agent-runtime.md) for how Codex and future harnesses run the same agent roles, or jump to the [configuration layout](agent-runtime.md#configuration-layout) and [cross-harness handoffs](agent-runtime.md#how-agents-communicate-across-harnesses).

## File handoffs

- **Data ↔ ML.** The dataset request names the contracts, fields, and cutoff. The result points to a validated Parquet snapshot or reports a failure.
- **Portfolio ↔ ML.** The forecast request names the contract, cutoff, and horizon. The result identifies the model version, snapshot, expected move, and uncertainty, or gives a reason to abstain.
- **Portfolio ↔ Research.** Portfolio asks a market question. Research reads public sources and returns findings with source URLs, publication and retrieval times, and any conflicting evidence.
- **Workspace.** Pin guidance revisions per run. Publish an immutable request and result under the same request ID. The runner tracks progress in PostgreSQL. Workspace files do not authorize trades.

## Decision to live order

1. Before asking for approval, save the exact proposal revision, decision rationale, risk result, and both consultation traces in PostgreSQL. Link the ML forecast to its request, result, model version, and snapshot. Link the research to its request, result, and cited sources.
2. Show the saved decision and evidence to the approver. If they approve, recheck risk and submit the exact approved order through [HCT, an MXV trading member](https://en.mxv.com.vn/member/ho-chi-minh-city-commodity-trading-joint-stock-company-m13.html), to MXV.
3. Sync order status, fills, and positions from HCT. If submission is ambiguous, reconcile first instead of sending another order. Confirm the HCT order and reconciliation interfaces before implementation.
