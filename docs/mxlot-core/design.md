# mxlot_core design

**Status.** The first milestone is implemented. See the [CLI quickstart](../../apps/mxlot_cli/README.md), [package boundaries](../architecture.md#package-boundaries), and [runtime configuration](../agent-runtime.md#configuration-layout).

## First milestone

Run one Portfolio request through Codex. Portfolio submits a forecast request to ML and a research question to Research. Each role runs in its own Codex thread. The operator gets a recommendation with references to both consultation results, or an abstention with the reason. Use a pinned forecast fixture and a fixed set of research source documents to verify the workflow without live data feeds, model training, or trading credentials.

PostgreSQL stores dispatch, dependencies, and accepted result references. Workspace files hold inputs, guidance, and evidence. The runner stops at a recommendation. Human approval, the risk recheck, and HCT execution remain outside the runner.

Data handoffs, ML experiment batches, live integrations, and the Claude adapter are later milestones. They use the same task envelope. The first milestone does not implement their handlers or run an MCP server.

## Tech stack

| Layer | Proposed for v1 |
| --- | --- |
| Language and packaging | Python 3.12 and a [uv workspace](https://docs.astral.sh/uv/concepts/projects/workspaces/) with `mxlot_core` and `mxlot_cli` as separate packages. |
| CLI | Python `argparse` and `json`. The app parses flags and input files, then calls core with typed Python values. |
| Agent execution | `AsyncCodex` from the [Codex Python SDK](https://learn.chatgpt.com/docs/codex-sdk#python-library) (`openai-codex`) behind one async adapter port. Each attempt gets a separate thread in v1. |
| Workflow storage | PostgreSQL via [SQLAlchemy 2 Core async](https://docs.sqlalchemy.org/en/20/orm/extensions/asyncio.html#synopsis-core), with Psycopg 3 as the driver. Use SQL migrations. PostgreSQL is also the job queue. |
| Workspace and validation | Local filesystem for immutable inputs and results. YAML for deployment configuration and JSON Schema to validate internal tool and handoff payloads. |

V1 runs one local worker. It does not need Redis, a separate broker, or an HTTP service. The [hosted MCP and HTTP components](../architecture.md#future-components) are later work.

### Async is required

- **Python I/O.** The core operations that perform I/O, the worker loop, the database access layer, and the harness adapter use `async def`. Await database and SDK calls. Offload blocking workspace file I/O so the event loop can renew leases and handle cancellation. The CLI owns the event loop for each command. Core can also be awaited by an app that already has an event loop.
- **Task requests.** CLI submission returns a run ID after the request is committed. Agent consultation tools return a child request ID after commit. Neither waits for the task result. PostgreSQL tracks completion. The worker releases the parent slot while it waits for its children.

Async I/O does not require multiple workers or parallel agent sessions in v1.

## Operator entry point

Use the local CLI to submit and inspect runs or start the worker:

```text
mxlot submit portfolio --input request.json
mxlot worker
mxlot status <run_id>
mxlot cancel <run_id>
```

`submit` returns a run ID after persisting the request. `worker` processes ready requests; start one worker locally. `status` reports child states, failure reasons, and the final result reference. For tracing, it includes the attempt IDs, harness, and session IDs that are available. `cancel` stops admission and publication for unfinished work. It does not remove accepted results. The final Portfolio result is terminal and cannot be cancelled.

Use the same PostgreSQL queue for all roles. Do not run the child inline in a tool call or keep the parent session open while waiting for its result.

### Portfolio request JSON

`request.json` is a local file written by the caller. The filename is arbitrary. A relative `--input` path is resolved from the directory where you run the CLI. This file is the input to one Portfolio run, not a runner setting or a child-agent handoff.

This example uses a fixture snapshot ID. The CLI parses the file and passes typed input to core. It is not a public core API or a versioned public format.

```json
{
	"as_of": "2026-12-23T09:00:00Z",
	"horizon": "next_session",
	"portfolio_snapshot_id": "demo-portfolio-v1",
	"question": "Should we hold the current position for the next session?"
}
```

| Required field | Meaning |
| --- | --- |
| `as_of` | RFC 3339 timestamp in UTC. Forecast and research use it as their evidence cutoff. It is not the worker deadline. |
| `horizon` | Forecast horizon. V1 accepts `next_session`. |
| `portfolio_snapshot_id` | Logical ID of an accessible position snapshot. Core resolves and pins the snapshot. Do not pass a filesystem path. |
| `question` | Non-empty question for Portfolio. Portfolio forms the forecast and research child requests from the validated input. |

In v1 the pinned portfolio snapshot identifies the one position to evaluate and its market instrument. Core rejects a snapshot with no target or multiple targets rather than inferring the instrument from the question. Core rejects invalid input or an unknown or inaccessible snapshot before creating a run. On success, core pins a validated copy in the workspace and records its reference on the root request. The worker does not read the original file again. Credentials, run IDs, and harness settings are not part of this file.

## How a run advances

1. The runner validates the Portfolio request and pins the input, guidance, schemas, and role configuration for the run. Before launch, it resolves the attempt's model, permissions, and deadline from the pinned run. The worker does not read the current configuration when replaying an attempt or starting a child of an existing run.
2. Portfolio calls `request_forecast` and `request_research`. Each tool persists a child request and its dependency before returning a request ID. The first milestone allows one request of each type per Portfolio run. The same slot and payload return the existing ID. A different payload for an occupied slot is rejected.
3. When Portfolio ends its initial turn, the runner checks the two persisted requests and puts the parent in `waiting` unless both children are already terminal. If either request is missing, the turn fails and the runner cancels any unfinished child. The parent releases its worker slot. ML and Research run independently in their configured sessions.
4. When both children reach a terminal state, the runner schedules one continuation with their accepted result references or failure reasons. Portfolio continues in a fresh thread from stored inputs. The continuation cannot submit new consultations. The runner rejects a recommendation if either child failed, timed out, or returned a valid abstention. Portfolio must return an abstention in those cases. Each child has a deadline capped by the overall run deadline. If the overall run deadline expires first, the runner marks the run timed out rather than starting a continuation.

PostgreSQL stores the Portfolio phase separately from its status. The phase changes from dispatch to synthesis once. A worker that restarts in dispatch receives any consultation receipts already stored, so it can finish dispatch without creating duplicate children. Synthesis starts only after both children are terminal. Parking the parent and settling a child serialize on the same parent row. Each transition checks the dependencies within its transaction, so a child that finishes before the parent parks cannot leave it waiting forever.

## How agents communicate

Agents call runner-owned tools, not another agent's session. Each tool call queues a child request and returns a request ID after PostgreSQL commits it. Core makes the child's validated result visible to the parent through a registered workspace reference. Agents do not read each other's staging folders or native transcripts.

The sequence shows one successful run with one worker. The CLI and worker run in separate processes. Both call the same core library and share PostgreSQL. ML and Research are independent requests. The order below is an example, not a dependency between the two.

```mermaid
sequenceDiagram
	participant CLI as mxlot_cli
	participant Core as mxlot_core
	participant DB as PostgreSQL
	participant P as Portfolio
	participant ML as ML
	participant R as Research

	CLI->>Core: Submit validated Portfolio input
	Core->>DB: Save run and root request
	Core-->>CLI: Return run ID
	Core->>P: Open dispatch session with pinned input
	P->>Core: request_forecast
	Core->>DB: Save forecast request and dependency
	Core-->>P: Return forecast request ID
	P->>Core: request_research
	Core->>DB: Save research request and dependency
	Core-->>P: Return research request ID
	P-->>Core: End dispatch turn
	Core->>DB: Park parent and release worker slot
	Core->>ML: Run forecast in a separate session
	ML-->>Core: Return candidate forecast from fixture
	Core->>DB: Register validated forecast reference
	Core->>R: Run research in a separate session
	R-->>Core: Return candidate findings and citations
	Core->>DB: Register research reference and queue synthesis
	Core->>P: Open fresh synthesis session with both results
	P-->>Core: Return recommendation or abstention
	Core->>DB: Register final result reference
	CLI->>Core: Read status by run ID
	Core-->>CLI: Return final status and result reference
```

If a child fails, synthesis receives its recorded failure instead of a result reference. Portfolio abstains when either consultation fails or abstains. Later, ML can use the same request-and-result flow to ask Data for a dataset or to start experiment tasks. Changing a role's harness does not change the handoff format.

## Internal messages and module ownership

See the [PostgreSQL ERD](erd.md) for table relationships, keys, and lifecycle constraints.

| Record | Required information |
| --- | --- |
| Request | Run ID, request ID, optional parent request ID, role, task type, deadline, and pinned input and guidance references. A request is the logical unit of work across attempts. |
| Attempt | Attempt ID, request ID, pinned role settings, model, effective scope, and lease. Record the harness per attempt, plus the runtime version, native session ID, and trace reference when available. A retry gets a new attempt ID. See [how to trace a run](erd.md#trace-a-run-to-its-harness-sessions). |
| Outcome | A candidate payload with artifact references, or a failure with a typed reason. Record tool events and timing against the attempt. Only the runner validates and accepts the candidate against the pinned schema. |

The internal forecast request identifies the instrument from the pinned snapshot, the cutoff, and the horizon. Its result records the model version, snapshot reference, expected move with units, and uncertainty, or an explicit abstention. The internal research request records the question. Its result includes findings, source URLs, publication and retrieval times, and any conflicting evidence. A valid forecast abstention is a result, not a retryable error.

The Python entry point is `apps/mxlot_cli/src/mxlot_cli/main.py`. The other modules below live under `packages/mxlot_core/src/mxlot_core/`:

| Module | Responsibility |
| --- | --- |
| CLI `main.py` | Bind the `mxlot` commands to core and format their responses. |
| `workflow.py` | Own run operations and the worker loop. Resolve config and permissions, dispatch role tools, and decide when Portfolio can continue. |
| `store.py` | Use explicit async SQLAlchemy transactions to claim ready work, update leases, persist dependencies, and register outcomes in PostgreSQL. |
| `workspace.py` | Resolve pinned inputs and validate and stage artifacts for publication. |
| `adapters/codex.py` | Implement the runner's adapter port using the [Codex Python SDK](https://learn.chatgpt.com/docs/codex-sdk#python-library). Translate Codex threads and events here. |

The adapter port takes a resolved attempt and its tool bindings. It returns a candidate result or a failure. It does not mutate the queue or publish accepted results. Deployment settings stay under `config/`. The `mxlot_core` package ships its own JSON schemas and pins a copy when it accepts a new run.

## Recovery and permissions

- **Claim and retry.** Claim work in PostgreSQL with a lease. Do not hold a database transaction open while Codex runs. A lost lease permits a new attempt with the same pinned inputs and a fresh thread. Use a bounded retry policy for transient worker or SDK failures. Invalid output and denied permissions are recorded failures. Do not switch harnesses automatically.
- **Publish once.** The runner validates output and seals the files in a runner-owned, immutable location outside agent staging. In one database transaction it accepts the result only if the run permits publication, the attempt still owns the request, its lease and deadline are valid, and no result is registered. Record completion and any newly ready continuation in that transaction. Consumers read only registered files. A crash before registration leaves unreferenced files. After registration, a retry reads the accepted result without rerunning the request.
- **Cancel versus complete.** Cancellation invalidates unfinished attempts in PostgreSQL before asking Codex to stop. Registration and cancellation serialize on the run row. If registration wins, the accepted result stays, even if the rest of the run is later cancelled. If cancellation wins, a late SDK response cannot publish or dispatch another request.
- **Enforce role access.** Portfolio, Market Research, and Data use isolated Codex threads without built-in tools or inherited MCP tools. ML uses a full-access Codex thread rooted at the checkout so it can invoke local inference in `apps/ml_models`. The forecast fixture contract still applies. Runner-owned consultation tools check role and attempt scope on every call. Keep HCT credentials out of the worker's environment.

## Implementation order and acceptance

1. **Contracts and storage.** Define the schemas and PostgreSQL transitions. Verify duplicate tool submissions and restart after a worker dies between dispatch and waiting. Force a child to finish before the parent parks. Verify that synthesis is scheduled once and that a stale attempt cannot replace the active attempt's result.
2. **Codex and tool access.** Pin a Python SDK version. Verify the actual Portfolio tool binding, isolated file access, denied tools, and cancellation behavior before integrating the adapter into the worker. Verify which native trace locations the adapter can discover and that attempt events remain available without a native trace. The adapter must not rely on SDK cancellation to block publication.
3. **Portfolio end to end.** Run the CLI workflow with PostgreSQL, Codex, and pinned fixtures. Verify that the final result links both child results. From the run ID, identify the native sessions for both Portfolio phases and the consultations. Restart the worker with Portfolio waiting and verify that it continues once. Repeat with invalid output, timeout, and cancellation. Verify that a cancelled attempt cannot publish and that an accepted result remains readable. Verify that the worker has no trading tool or credentials.

The storage checks and the SDK checks can run independently once the task and tool contracts are fixed. Integrate one worker after both pass. The worker uses PostgreSQL for shared transitions, and each attempt has its own staging directory.

## Decisions for review

- **First milestone.** Use fixture-backed forecast and research to prove orchestration. Connect live sources after the handoff and recovery checks pass.
- **Operator interface.** Start with a thin CLI and one local worker. Keep shared operations in core so the future MCP server can use the same workflow and queue.
- **Missing evidence.** Require both consultation results for a recommendation. Otherwise return an abstention with the recorded reason.
