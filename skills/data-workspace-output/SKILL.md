---
name: data-workspace-output
description: Follow the mxlot Data Agent workspace layout and report the shared Parquet path for a chart history request.
---

# Publish chart history in the workspace

The runner manages the workspace. Paths below are relative to the workspace root, which defaults to `workspace/` under the project root. `--workspace` or `MXLOT_WORKSPACE` can change the root.

```text
<workspace-root>/
├── shared/data/chart-history/<interval>/<series-key>/<parquet-sha256>.parquet
└── <run-id>/
    ├── inputs/<sha256>.json                          # pinned request or agent guidance
    ├── staging/<attempt-id>/candles.parquet           # temporary export from fetch_chart_history
    └── results/<attempt-id>/<sha256>.json             # published response for this run
```

## Reuse a series across runs

Each partition contains exports for one interval and series. The series key hashes the exact provider symbol, the built-in TradingView feed identity, and any Origin override. It is not a symbol label. `D`, `W`, and `M` share partitions with `1D`, `1W`, and `1M`, respectively. Do not derive a file path from a symbol or mix intervals. Older exports from configurable endpoints remain readable by reference but do not seed this partition.

The runner checks this partition before fetching. For time-based charts, it tries a small recent window when a prior export has enough rows. A matching candle timestamp lets it join the cached prefix to the fresh window; fresh rows replace overlap, including the last candle if it is still open. If the windows do not join or the prior export is too short, the tool widens the fetch up to the requested count. It does not fill gaps, assume market hours, or revalidate older cached prices outside the overlap. The published Parquet is the full result, not just the new rows.

## Return the result

1. After `fetch_chart_history` succeeds, return only `{"kind":"chart_history"}` to the runner. The model response schema does not accept paths or candle rows.
2. The runner publishes the Parquet under the interval partition and the JSON response under the run ID. `requested_count` and `returned_count` describe the final window. `fetched_count` counts all provider rows received, including overlap and wider requests. `reused_count` counts cached rows kept in the final window. `parquet.ref` is the workspace-relative path and `parquet.digest` is the SHA-256 digest.
3. To use the file from another run in the same workspace, open the first run's JSON from `mxlot status <run-id>` → `result_ref`. Resolve `parquet.ref` against the workspace root, not the JSON's directory. Use the stored reference verbatim. It can still point inside the run ID for older results. Do not copy the file into the new run or use a staging path.

The shared path identifies the exact Parquet bytes. It does not mean that a new request can skip its fetch or that the data is a validated snapshot.

Path fields in the published chart history response:

```json
{
  "kind": "chart_history",
  "parquet": {
    "ref": "shared/data/chart-history/60/<series-key>/<parquet-sha256>.parquet",
    "digest": "<parquet-sha256>"
  }
}
```
