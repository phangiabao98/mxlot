# mxlot_cli

Run Data requests or the fixture-backed Portfolio workflow locally with Python 3.12, uv, PostgreSQL, and Codex credentials.

From the repository root, set `MXLOT_DATABASE_URL` to your PostgreSQL connection URL, and set `OPENAI_API_KEY` for Codex. The database user must be able to apply the runner's SQL migrations. The CLI applies pending migrations on startup.

```sh
uv sync --locked
uv run mxlot submit portfolio --input apps/mxlot_cli/examples/request.json
uv run mxlot worker --once
uv run mxlot status <run_id>
```

Use the ID returned by `submit`. Without `--once`, the worker keeps polling. Use `uv run mxlot cancel <run_id>` to cancel an unfinished run. A cancelled run retains any consultation results it already accepted.

Result references in the status JSON are relative to `workspace/`. Use `MXLOT_WORKSPACE` to override that directory and `MXLOT_PROJECT_ROOT` to point at a checkout from another directory. Set `MXLOT_CODEX_HOME` to use a dedicated Codex home instead of the temporary one.

## Fetch chart history

Choose an exact TradingView symbol before submitting. For general silver analysis, the [reference symbol skill](../../skills/tradingview-symbol/SKILL.md) selects `CAPITALCOM:XAGUSD`. If the commodity has no reference and you did not specify an instrument, choose the symbol before proceeding.

Save this request as `data-request.json` to fetch the latest 100 hourly candles:

```json
{"symbol":"CAPITALCOM:XAGUSD","interval":"60","count":100}
```

```sh
uv run mxlot submit data --input data-request.json
uv run mxlot worker --once
uv run mxlot status <run_id>
```

The fetch script uses its built-in TradingView endpoint. After the run succeeds, open the JSON at `result_ref` relative to the workspace root. Read `parquet.ref` for the raw Parquet file, also relative to the workspace root. The file is shared across runs and may include a candle that is still open. It is not a validated ML snapshot. See the [workspace layout](../../docs/agent-runtime.md#workspace-storage-layout) for how subsequent runs reuse history.

## Develop and test

The worker does not need trading credentials. Keep them out of its environment because the Codex SDK subprocess inherits that environment.

Run `uv run --locked pytest` with Docker running. Testcontainers creates a PostgreSQL 17 container. The runtime tests use a local Responses endpoint and a local chart WebSocket. No live Codex or TradingView credentials are needed for the test suite.

- [Core and CLI design](../../docs/mxlot-core/design.md)
- [PostgreSQL ERD](../../docs/mxlot-core/erd.md)
