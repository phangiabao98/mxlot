# Agent runtime

[![Agent runtime diagram: mxlot_core, harness adapters, shared state, and execution boundary](agent-runtime.png)](agent-runtime.html)

[Open the standalone HTML diagram](agent-runtime.html) or return to the [system architecture](architecture.md).

**Status.** The [fixture-backed Portfolio workflow](../apps/mxlot_cli/README.md) and standalone Data requests run through Codex. ML dataset delegation, plugin bindings, and the Claude adapter are planned.

See the [core and app design](mxlot-core/design.md) and [PostgreSQL ERD](mxlot-core/erd.md) for the first milestone.

## Keep the workflow independent of the harness

**One Python core, one adapter port.** `mxlot_core` owns agent roles, task routing, permissions, and durable state. A harness owns its agent loop and native session. Use the [Codex Python SDK](https://learn.chatgpt.com/docs/codex-sdk#python-library) (`openai-codex`) first. Add the [Claude Agent SDK for Python](https://code.claude.com/docs/en/agent-sdk/python) through a second adapter. Do not build a separate orchestrator or queue per app or harness.

| Boundary | Contract |
| --- | --- |
| Task in | Run, attempt, and request IDs; role and task type; pinned input and guidance references; tool and workspace scope; and deadline. |
| Result out | Validated output or a failure reason. Record tool calls, artifact references, and timing. Keep the harness, model, native session ID, and trace reference on the [attempt record](mxlot-core/erd.md#trace-a-run-to-its-harness-sessions) when available. |
| Publish | The runner, not the adapter, stages immutable workspace files and registers the result only if the attempt is still active. Downstream roles consume registered results, so a late response cannot replace an accepted result. |

Use Codex thread and event APIs inside the Codex adapter. Use SDK session and message APIs inside the Claude adapter. Translate only the features mxlot needs. Treat native session resume as optional and local to that harness. A retry starts from pinned task inputs by default. Change harnesses explicitly, with a fresh session and a separate attempt record. Do not silently fall back.

## Configuration layout

Keep settings in the repository, tasks in the workspace, and secrets in the deployment environment. Put the shared runtime in `packages/mxlot_core/`. The CLI entry point in `apps/mxlot_cli/src/mxlot_cli/main.py` imports the core runtime. A future `apps/mxlot_mcp/` server will import the same runtime.

```text
config/
  runtime.yaml                      # role → harness profile
  agents/<role>.yaml                # instructions, skills, knowledge, and feedback
  agents/<role>.md                  # role instructions
  knowledge.yaml                    # bundle descriptions, directories, and entrypoints
  plugins/<plugin-id>.yaml          # tool bundle and optional harness-specific bindings
  harnesses/codex.yaml              # Codex model and adapter-specific settings
  harnesses/claude.yaml             # future: Claude model and adapter-specific settings
skills/<skill-id>/SKILL.md           # reusable guidance selected by role
knowledge/<bundle>/                  # UTF-8 knowledge documents
packages/mxlot_core/src/mxlot_core/contracts/handoffs/*.schema.json
packages/mxlot_core/src/mxlot_core/fixtures/
apps/mxlot_cli/examples/request.json
workspace/                         # shared data and per-run artifacts
```

Each role's YAML file points to its Markdown instructions using a path relative to the repository root.
The `mxlot_core` package ships the JSON schemas and the synthetic snapshot, forecast, and research sources used by the demo. The CLI example supplies the Portfolio request.

### Share knowledge between roles

Register a bundle in [config/knowledge.yaml](../config/knowledge.yaml). Use `description` to tell agents what the bundle contains and when to consult it. Set `path` to a directory relative to the repository root and `entrypoint` to a file relative to that directory. Add the bundle ID to `knowledge` in each role's YAML. The [ML](../config/agents/ml.yaml) and [Portfolio](../config/agents/portfolio.yaml) roles both select `investment`. Research and Data do not.

On submission, core snapshots each selected directory once per run, including nested UTF-8 files and their relative paths. It stores the snapshot reference and digest with the run. Editing the directory or description affects new runs, not child requests, continuations, or retries of an existing run.

The `read_knowledge` tool advertises only the selected bundles and their descriptions. No document content is added to the initial prompt. To read the default document, call the tool with `{"bundle":"investment"}`. To read another document, include its bundle-relative `path`. The tool returns text from the pinned snapshot, not from the repository. The [investment philosophy](../knowledge/investment/investment-philosophy.md) is shared guidance for the future ML and Portfolio design. The demo still uses the next-session forecast fixture.

### Enable feedback for a role

Set `feedback: true` in the role's YAML to enable feedback. Only the [ML role](../config/agents/ml.yaml) enables it by default. Set `feedback: false` or omit the key to leave the tools disabled. The runner pins the flag on submission, so a config edit affects only new runs.

Call `read_feedback` with `{}` to read the current draft and up to five recent accepted notes from the same role. The runner does not include notes in the initial prompt. Call `write_feedback` with `{"note":"..."}` to save or replace the current attempt's draft.

The [feedback migration](../packages/mxlot_core/src/mxlot_core/migrations/003_feedback.sql) adds the note reference and digest to `task_results`. The runner saves draft text in the workspace and records the final draft's reference when it accepts the task result. Notes from failed, cancelled, or superseded attempts are not available to later runs. Use the request's `feedback_ref` in `mxlot status` to open an accepted note relative to the workspace root.

### Configure an agent's model and permissions

[Runtime routes](../config/runtime.yaml) assign a named harness profile to each role. Each [Codex profile](../config/harnesses/codex.yaml) defines the language model and permission scope. Change a role's route to use a different profile without affecting other roles. A shared profile change affects every role that uses it on subsequent runs, not runs already in progress.

- `codex/default` uses `scope: tool_only`. Portfolio, Market Research, and Data receive only the tools the runner binds for their tasks.
- `codex/ml-inference` uses `scope: full_access` and is valid only for the ML role. Codex starts from the checkout root so ML can run Bash and invoke an available entry point in `apps/ml_models`. The host account must have access to the required executable and files. The profile does not install a model or change the fixture-backed forecast contract.

The runner pins the resolved profile and the adapter checks the effective scope at session start. Feedback and knowledge settings stay in the role's YAML and do not grant host permissions. The language model in the Codex profile is separate from the local model used for price inference.

## Workspace storage layout

The workspace defaults to `workspace/` under the project root. Set `MXLOT_WORKSPACE` or pass `--workspace` to use another root.

```text
<workspace-root>/
├── shared/data/chart-history/<interval>/<series-key>/<sha256>.parquet
└── <run-id>/
    ├── inputs/<sha256>.json                    # pinned requests and guidance
    ├── staging/<attempt-id>/candles.parquet    # temporary Data export
    ├── feedback/<attempt-id>/<sha256>.json     # feedback versions for an attempt
    └── results/<attempt-id>/<sha256>.json      # result for the run
```

The runner partitions Parquet exports by interval and series. The series key isolates the exact provider symbol and feed identity. When a compatible export has enough rows, the runner requests the recent tail and uses timestamp overlap to reuse older candles. If the windows do not join, it widens the fetch up to the requested count. Each run keeps its own JSON result and coverage metadata. Sharing a file does not give an agent access beyond its tool and file scope.

### Read a Data run result

1. Run `uv run mxlot status <run-id>`. When the run status is `succeeded`, open the JSON file at `result_ref`.
2. In the result JSON, open `parquet.ref` for the raw OHLCV data. Use `parquet.digest` to verify its SHA-256 if you copy or share the file.

Resolve both paths against the workspace root, not the directory that contains the result JSON. Use the stored references rather than deriving a Parquet path from the run ID. Older results still resolve at their original paths, but unpartitioned exports do not seed incremental fetches.

| Result field | What it counts |
| --- | --- |
| `requested_count` | Candles requested for the final window. |
| `returned_count` | Rows in the published Parquet file. Compare this with `requested_count` to detect short history. |
| `fetched_count` | Rows received from TradingView across all fetches in the attempt, including overlap and any wider retry. |
| `reused_count` | Previously stored rows retained in the published Parquet file. |

For example, a six-candle request can return six rows after fetching three and reusing three. If the three-row probe cannot join the existing history and the runner then fetches all six, `fetched_count` is 9, `returned_count` is 6, and `reused_count` is 0. Neither a full window nor a cache hit guarantees that the latest candle is closed.

## How agents communicate across harnesses

The [v1 sequence diagram](mxlot-core/design.md#how-agents-communicate) shows when the runner queues each child and starts the Portfolio continuation.

Users reach Portfolio through `mxlot_cli` in v1. When `mxlot_core` starts the Portfolio session, it binds `request_forecast` and `request_research`. These tools submit a task to core, not a message to another agent's session. Core starts the target role in a separate session using that role's configured harness.

For example, Portfolio on Codex calls `request_research`. The runner validates the request, queues it in PostgreSQL, and runs Research in a separate session. Research can use Claude once that adapter is available and configured. The runner registers the result under the same request ID. In v1 a fresh Portfolio session continues from stored inputs and accepted evidence.

Use the same pattern for forecasts and dataset requests. Folder files carry content and evidence. PostgreSQL tracks dispatch, dependencies, and accepted results. No agent needs to know what harness ran a consultation.

## Scope tools by role, not by harness

Tool-only roles can access files only through runner-provided tools. Full access for ML is a host permission, not a directory restriction. Keep trading credentials out of the worker environment. The runner does not provide order approval or execution tools. Human approval and execution stay in the trading workflow.

### Select skills and plugins per agent

Select logical skill and plugin IDs in `config/agents/<role>.yaml`. The runner loads only the selected skill files and makes their instructions and needed references available to the attempt. Keep portable skills as guidance. Give code execution and service access through explicitly allowed tools, not through skill text or scripts loaded as a side effect.

The [Data role](../config/agents/data.yaml) mounts the [reference symbol skill](../skills/tradingview-symbol/SKILL.md), the [chart history skill](../skills/tradingview-chart-history/SKILL.md), and the [workspace output skill](../skills/data-workspace-output/SKILL.md). Choose the symbol before submitting the request. `mxlot submit data --input request.json` queues a standalone Data request on the existing worker. For example, `request.json` can contain `{"symbol":"CAPITALCOM:XAGUSD","interval":"60","count":100}`.

The [ML role](../config/agents/ml.yaml) also mounts the reference symbol skill so both roles use the same analytics reference. If a commodity has no reference and the request needs one, stop and ask for the exact `PROVIDER:SYMBOL` before requesting data. The current ML workflow still returns the pinned forecast fixture. The skill does not grant live data access.

The fetch script uses its built-in TradingView WebSocket endpoint and Origin. Set `MXLOT_CHART_ORIGIN` only to override the built-in Origin. The worker exposes `fetch_chart_history` only to the Data attempt and binds it to the submitted symbol, interval and count. A successful result references a raw Parquet export. The file can include a forming candle; it is not a validated ML snapshot.

For a plugin, prefer a shared tool bundle exposed through a runner-owned endpoint or MCP server. If a capability needs a native plugin, put separate, pinned Codex and Claude bindings in its manifest. The adapter activates only the matching binding in the role's isolated environment. For example, the [Claude Python SDK](https://code.claude.com/docs/en/agent-sdk/python) supports loading a plugin from a local path. Do not assume a Codex plugin package can be loaded directly by Claude. Reject the profile if a required capability is unavailable. A plugin cannot grant tools outside the role's scope.

Illustrative `config/agents/ml.yaml`:

```yaml
skills: [model-selection, experiment-design]
plugins: [ml-experiments]
delegation:
  allowed_tasks: [model_experiment]
  max_children: 3
  max_parallel: 2
  max_depth: 1
```

The `ml-experiments` manifest in `config/plugins/ml-experiments.yaml` exposes the batch request tool to ML. Its portable binding calls mxlot's batch endpoint. Any native plugin binding is a deployment detail under the same logical ID, not a different tool contract.

### Run model experiments in parallel

1. The ML Agent proposes a batch of candidate experiments. The runner validates the specs and applies the delegation limits and batch deadline. It maps `model_experiment` to the `ml_experiment` role, which has its own narrower permissions in `config/agents/ml_experiment.yaml`.
2. The runner queues one child task per candidate. Children share a read-only dataset snapshot, evaluation split, and baseline. Each child gets its own work directory and output path, and uses the training job to run its candidate. Each training attempt logs a separate MLflow run linked to the batch and child IDs.
3. When all children finish or the batch deadline expires, return completed metrics, checkpoint references, and failed or timed-out candidates to the ML Agent. It compares candidates on the same evaluation protocol and recommends a checkpoint. Running a batch does not change the deployed inference model.

Track parent and child tasks in PostgreSQL so the batch can resume after a worker restart. The parent need not keep a worker slot while waiting. Native subagents can perform local exploration, but use runner-managed children for experiments whose results must be traced, compared, or retried across harnesses.

## Add harnesses in order

1. **Codex first.** Run the forecast and research handoffs end to end. Check cancellation or timeout, invalid output, denied tools, and duplicate or late results.
2. **Claude next.** Run the same contract checks. Switch a single role and confirm the other roles still consume its files and evidence unchanged.
3. **Later harnesses.** Require the same schema, permission, and lifecycle checks before routing a role to a new adapter.
