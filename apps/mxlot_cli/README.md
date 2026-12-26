# mxlot_cli

Run the fixture-backed Portfolio workflow locally with Python 3.12, uv, PostgreSQL, and Codex credentials.

From the repository root, set `MXLOT_DATABASE_URL` to your PostgreSQL connection URL, and set `OPENAI_API_KEY` for Codex. The database user must be able to apply the runner's SQL migrations. The CLI applies pending migrations on startup.

```sh
uv sync --locked
uv run mxlot submit portfolio --input apps/mxlot_cli/examples/request.json
uv run mxlot worker --once
uv run mxlot status <run_id>
```

Use the ID returned by `submit`. Without `--once`, the worker keeps polling. Use `uv run mxlot cancel <run_id>` to cancel an unfinished run. A cancelled run retains any consultation results it already accepted.

Result references in the status JSON are relative to `workspace/`. Use `MXLOT_WORKSPACE` to override that directory and `MXLOT_PROJECT_ROOT` to point at a checkout from another directory. Set `MXLOT_CODEX_HOME` to use a dedicated Codex home instead of the temporary one.

The worker does not need trading credentials. Keep them out of its environment because the Codex SDK subprocess inherits that environment.

Run `uv run --locked pytest` with Docker running. Testcontainers creates a PostgreSQL 17 container. The end-to-end test runs the CLI and the pinned Codex SDK against a local Responses endpoint. No live Codex credentials are needed for the test suite.

- [Core and CLI design](../../docs/mxlot-core/design.md)
- [PostgreSQL ERD](../../docs/mxlot-core/erd.md)
