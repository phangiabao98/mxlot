# mxlot architecture

[![mxlot architecture: agent runtime, shared workspace, handoffs, and execution boundary](architecture.png)](architecture.html)

See [file handoffs and order approval](how-it-works.md) for how data moves through the system, or the [agent runtime](agent-runtime.md) for harness configuration and execution.

## Package boundaries

| Path | Owns |
| --- | --- |
| `packages/mxlot_core` | Shared Python library. Owns use cases, workflow state, PostgreSQL storage, workspace artifacts, role permissions, and harness adapters. Core does not import the apps. |
| `apps/mxlot_cli` | First client of core. Parses arguments, loads deployment settings, formats output, and starts the local worker. It does not query PostgreSQL directly or duplicate workflow rules. |
| `apps/mxlot_mcp` | Future MCP interface for hosts such as ChatGPT and Claude. It maps authenticated tool calls to core operations. |
| `apps/mxlot_server` | Future authenticated HTTP API for per-user configuration, provider credentials, and usage. It does not own another workflow or queue. |

CLI and MCP import the same core operations for submitting requests and reading status and results. Core also exposes cancellation and the worker loop to the CLI. Core's public types do not expose SQL, Codex, CLI, or MCP types.

## Future components

[![Future components: CLI and MCP submit runs to mxlot_core. The HTTP API manages per-user configuration, credentials, and usage.](future-components.png)](future-components.html)

The [first milestone](mxlot-core/design.md#first-milestone) runs locally through CLI and core. Account ownership, credential metadata, and usage records belong to the later hosted deployment, not the [v1 ERD](mxlot-core/erd.md).

### Future MCP server

The first MCP tools submit a Portfolio request, return its run ID, and read status and results by that ID. Calls do not wait for the worker to finish. MCP uses the same database, workspace, and queue as the worker. It does not start its own worker.

An OAuth authorization server handles sign-in and issues access tokens for the MCP server. `mxlot_mcp` validates each token and maps the caller to an mxlot account. Callers can read only authorized runs and evidence. MCP tools return scoped results, not raw workspace paths. The [MCP authorization specification](https://modelcontextprotocol.io/specification/2026-07-28/basic/authorization) describes the OAuth boundary.

The first MCP tools do not expose cancellation, internal agent tools, or trade execution. This client interface is separate from the Claude Agent SDK adapter that may run internal roles.

### Future HTTP API

`mxlot_server` validates callers separately from MCP. It manages account settings, provisions or revokes provider credentials, and reports usage by account and run. An MCP access token is not a provider credential or an access token for the HTTP configuration API.

For hosted runs, core pins the account's config revision and credential reference at submission. The worker resolves the reference through the HTTP API when it calls a provider. Secrets stay server-side and out of MCP responses, logs, and run artifacts. The worker uses scoped, short-lived credentials when supported by the provider. Usage records include the provider and model, plus token counts when reported. Cross-account access is denied.
