# How mxlot would work

See the [system architecture](architecture.md) for package boundaries and diagrams, or the [agent runtime](agent-runtime.md#how-agents-communicate-across-harnesses) for how agent sessions exchange requests.

## File handoffs

- **Data today.** A standalone chart history request pins the TradingView symbol, interval, and count. The result's `parquet.ref` points to a raw export in the [shared workspace](agent-runtime.md#workspace-storage-layout).
- **Data ↔ ML (planned).** The dataset request names the contracts, fields, and cutoff. The result points to a validated Parquet snapshot or reports a failure. A standalone chart history export is not such a snapshot.
- **Portfolio ↔ ML.** The forecast request names the contract, cutoff, and horizon. The result identifies the model version, snapshot, expected move, and uncertainty, or gives a reason to abstain.
- **Portfolio ↔ Research.** Portfolio asks a market question. Research reads public sources and returns findings with source URLs, publication and retrieval times, and any conflicting evidence.
- **Workspace.** Pin guidance revisions per run. Publish an immutable request and result under the same request ID. The runner tracks progress in PostgreSQL. Workspace files do not authorize trades.

## Decision to live order

1. Before asking for approval, save the exact proposal revision, decision rationale, risk result, and both consultation traces in PostgreSQL. Link the ML forecast to its request, result, model version, and snapshot. Link the research to its request, result, and cited sources.
2. Show the saved decision and evidence to the approver. If they approve, recheck risk and submit the exact approved order through [HCT, an MXV trading member](https://en.mxv.com.vn/member/ho-chi-minh-city-commodity-trading-joint-stock-company-m13.html), to MXV.
3. Sync order status, fills, and positions from HCT. If submission is ambiguous, reconcile first instead of sending another order. Confirm the HCT order and reconciliation interfaces before implementation.
