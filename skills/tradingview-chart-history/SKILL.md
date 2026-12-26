---
name: tradingview-chart-history
description: Fetch raw historical OHLCV for the mxlot Data Agent from an authorized endpoint compatible with the legacy TradingView chart WebSocket protocol. Use when the dataset request selects this source.
---

# Fetch chart history

In an mxlot Data attempt, call `fetch_chart_history` with `{}`. The tool checks the shared history for the pinned series, fetches a recent tail when it can reuse older candles, and stages the full requested window as raw Parquet. See the [workspace output skill](../data-workspace-output/SKILL.md) for reuse and fallback rules. Outside mxlot, [fetch_candles.py](scripts/fetch_candles.py) fetches directly and does not read the workspace.

The worker uses the TradingView endpoint built into the script. Use the [reference symbol skill](../tradingview-symbol/SKILL.md) when preparing a commodity analysis request without a specified feed or contract. For a specific contract, use its exact provider symbol and expiry. Do not substitute a continuous futures series for a dated contract. [TradingView's standard terms](https://www.tradingview.com/policies/) restrict automated collection via its undocumented endpoints and machine-driven use of the data. A TradingView login or market data subscription does not by itself authorize this workflow.

## Choose an interval

Send a TradingView [resolution string](https://www.tradingview.com/charting-library-docs/latest/ui_elements/Resolution/#resolution-format), not the chart menu label. The venue, symbol, data feed, and account determine which intervals are available.

| Interval | Format | Examples |
| --- | --- | --- |
| Seconds | `<n>S` | `1S`, `5S`, `10S`, `15S`, `30S`, `45S` |
| Minutes | `<n>` | `1`, `5`, `15`, `30` |
| Hours | Minutes without a suffix | `60` for 1 hour, `240` for 4 hours |
| Days | `<n>D` | `1D` or `D` for 1 day |
| Weeks | `<n>W` | `1W` or `W` for 1 week |
| Months and years | `<n>M` | `1M` or `M` for 1 month, `12M` for 1 year |

Use uppercase suffixes. `1` is one minute; `1M` is one month. TradingView also defines tick (`<n>T`) and range (`<n>R`) resolutions. They are not time intervals, so the Data Agent does not use timestamp-based reuse for them. Do not silently substitute another interval if the requested one is unavailable.

## Run the script directly

To query TradingView directly outside mxlot, run from the repository root:

```sh
uv run skills/tradingview-chart-history/scripts/fetch_candles.py --symbol CAPITALCOM:XAGUSD --interval 1D --count 5
```

For a standalone test against a compatible server, pass `--endpoint`:

```sh
uv run skills/tradingview-chart-history/scripts/fetch_candles.py --endpoint ws://127.0.0.1:8765 --symbol TEST:CLZ26 --interval 60 --count 120
```

The second example assumes a compatible local test server. Add `--to 2026-12-24T00:00:00Z` for a server-side history anchor. It is not an as-of or bar-finality guarantee. If a custom endpoint requires an Origin header, set `MXLOT_CHART_ORIGIN` or pass `--origin`. Use `--timeout` to keep the call within the attempt deadline.

The script writes one JSON object to stdout on success. `candles` contains unique bars in ascending `open_time` order. All timestamps are UTC; `open_time` is Unix seconds. `requested_count` and `returned_count` identify short history. The last bar may still be open; `volume` can be null. On failure, the script exits nonzero with a diagnostic on stderr and no dataset on stdout.

Treat the response as input to validation, not as an accepted snapshot. Check contract identity, expected coverage, bar finality, and the request cutoff before staging data for the [Data-to-ML handoff](../../docs/how-it-works.md#file-handoffs). Do not fill missing bars, silently switch sources, or publish to the registered snapshot directory from this skill.
