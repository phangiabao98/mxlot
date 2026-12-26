# mxlot_core

Async Python library for the fixture-backed Portfolio workflow. The library queues a forecast and a research consultation, then runs Portfolio synthesis with the accepted results.

Use `Workflow.submit` with a typed `PortfolioInput` to enqueue work. Await `Workflow.worker` in the worker process. Use `Workflow.status` and `Workflow.cancel` to inspect or cancel a run. Construct the workflow with a `Store`, a `Workspace`, and a `CodexAdapter` or a test adapter. Apply migrations with `Store.migrate` and dispose of the connection pool with `Store.close`.

On Windows, run core on an asyncio selector event loop, which Psycopg requires. The CLI selects the loop automatically.

`Store` owns leases, dependencies, and accepted result references. `Workspace` pins inputs and verifies file digests. Codex uses a separate session for each attempt. ML has full host access for local inference; Portfolio, Market Research, and Data stay tool-only. Only Portfolio dispatch receives consultation tools. This version does not execute orders.

See the [CLI quickstart](../../apps/mxlot_cli/README.md) to run the demo and integration tests.

- [Core design](../../docs/mxlot-core/design.md)
- [PostgreSQL ERD](../../docs/mxlot-core/erd.md)
