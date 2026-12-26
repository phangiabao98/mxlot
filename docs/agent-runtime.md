# Agent runtime

[![Agent runtime diagram: mxlot_core, harness adapters, shared state, and execution boundary](agent-runtime.png)](agent-runtime.html)

[Open the standalone HTML diagram](agent-runtime.html) or return to the [system architecture](architecture.md).

**Status.** The [fixture-backed Codex workflow](../apps/mxlot_cli/README.md) is implemented. The remaining roles, plugin bindings, and Claude adapter are planned.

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
  agents/<role>.yaml                # instruction path, skills, plugins, permissions, delegation
  agents/<role>.md                  # role instructions
  plugins/<plugin-id>.yaml          # tool bundle and optional harness-specific bindings
  harnesses/codex.yaml              # Codex model and adapter-specific settings
  harnesses/claude.yaml             # future: Claude model and adapter-specific settings
skills/<skill-id>/SKILL.md           # reusable guidance selected by role
packages/mxlot_core/src/mxlot_core/contracts/handoffs/*.schema.json
packages/mxlot_core/src/mxlot_core/fixtures/
apps/mxlot_cli/examples/request.json
workspace/                         # guidance, data, and per-run handoffs
```

Each role's YAML file points to its Markdown instructions using a path relative to the repository root.
The `mxlot_core` package ships the JSON schemas and the synthetic snapshot, forecast, and research sources used by the demo. The CLI example supplies the Portfolio request.

### Change the model for one agent

Define named profiles under each harness. A profile picks the agent's language model and any adapter-specific options. For example, use these two profiles in `config/harnesses/codex.yaml`:

```yaml
profiles:
  default:
    model: "<default-codex-model-id>"
  research:
    model: "<research-codex-model-id>"
```

Assign a `harness/profile` to each role in `config/runtime.yaml`:

```yaml
routes:
  data: codex/default
  ml: codex/default
  research: codex/research
  portfolio: codex/default
  ml_experiment: codex/default
```

Change the Research profile or its route to switch only that role. Once a Claude adapter and profile exist, `research: claude/research` switches the harness without changing the agent's skills or handoff schema. A shared profile change affects every role that uses it on subsequent runs, not attempts already in progress. The LLM in the `ml` profile controls the ML Agent. It is separate from the deployed MLflow model version used for price forecasts.

The runner resolves the role, profile, and task contract before launch. The adapter validates only its own profile settings and translates them to SDK options. Keep shared settings such as deadlines and file scopes in mxlot's role or task config. Do not try to make every SDK option portable. Reject unknown or unavailable profiles and adapters that cannot enforce the requested scope. Pin the resolved config revisions and model for each attempt. Keep personal SDK defaults and machine-specific paths out of committed profiles, and never put credentials in profiles or handoffs.

## How agents communicate across harnesses

The [v1 sequence diagram](mxlot-core/design.md#how-agents-communicate) shows when the runner queues each child and starts the Portfolio continuation.

Users reach Portfolio through `mxlot_cli` in v1. When `mxlot_core` starts the Portfolio session, it binds `request_forecast` and `request_research`. These tools submit a task to core, not a message to another agent's session. Core starts the target role in a separate session using that role's configured harness.

For example, Portfolio on Codex calls `request_research`. The runner validates the request, queues it in PostgreSQL, and runs Research in a separate session. Research can use Claude once that adapter is available and configured. The runner registers the result under the same request ID. In v1 a fresh Portfolio session continues from stored inputs and accepted evidence.

Use the same pattern for forecasts and dataset requests. Folder files carry content and evidence. PostgreSQL tracks dispatch, dependencies, and accepted results. No agent needs to know what harness ran a consultation.

## Scope tools by role, not by harness

Give each attempt only its allowed tools and files. Restrict writes to the attempt's staging area and enforce access in tool endpoints and the worker environment. Do not rely on prompt instructions or an SDK allowlist alone. Portfolio can dispatch ML and Research requests through the runner, but no harness can approve an order or call HCT to place one. Human approval and execution stay in the trading workflow.

### Select skills and plugins per agent

Select logical skill and plugin IDs in `config/agents/<role>.yaml`. The runner loads only the selected skill files and makes their instructions and needed references available to the attempt. Keep portable skills as guidance. Give code execution and service access through explicitly allowed tools, not through skill text or scripts loaded as a side effect.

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
