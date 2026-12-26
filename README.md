# mxlot

mxlot is a decision-support system for commodity trading on the Mercantile Exchange of Vietnam (MXV). Its [investment philosophy](knowledge/investment/investment-philosophy.md) uses the daily trend to constrain trade direction and short-term price-target probabilities to assess entries.

**Status.** The [local CLI](apps/mxlot_cli/README.md) runs the Portfolio workflow with a next-session forecast fixture and supports standalone TradingView history requests. The trend and price-target forecasts, automated Data-to-ML handoffs, validated market snapshots, and HCT execution are not implemented.

## Architecture

- **Market Data Agent** validates and publishes market snapshots.
- **Machine Learning Agent** develops models under `apps/mx_models`, loads the model selection handbook, compares MLflow runs, and produces forecasts with a pinned checkpoint.
- **Market Research Agent** reads public sources at the Portfolio Manager's request and returns findings with citations.
- **Portfolio Manager Agent** combines forecasts, research, the investment philosophy, and reconciled positions into trade decisions. Only the ML and Portfolio agents load the philosophy.

The shared workspace holds data, versioned guidance, and agent handoff files. PostgreSQL owns workflow state. `mxlot_cli` uses the shared Python library `mxlot_core` to run agent tasks through Codex. MLflow and order state are part of the planned architecture.

Before requesting approval, mxlot saves the decision rationale and its evidence. A separate worker rechecks risk, then sends only the approved order through HCT to MXV.

- [Architecture](docs/architecture.md) shows package boundaries and the planned hosted components.
- [Agent runtime diagram](docs/agent-runtime.md) shows Codex-first execution and how to add other harnesses.
- [File handoffs and order approval](docs/how-it-works.md) shows how data and decisions move through the system.

## Development workflow

mxlot follows **spec-driven design**: define the expected behavior, interfaces, and acceptance criteria before implementation, then verify the result against that specification. See [GitHub Spec Kit](https://github.github.com/spec-kit/) for a reference on spec-driven development.

We use [pstack for Codex](https://github.com/HustleCoding/pstack-codex) for development workflows such as planning, review, and verification. It is a contributor tool, not an mxlot runtime dependency.

### Local Git worktrees

Use the current local checkout by default. Create a new worktree only when the user explicitly requests one.

Create requested worktrees under the main checkout's `.mxlot/` directory. From the main checkout, replace `my-task` with a new task name:

```sh
git worktree add -b agents/my-task .mxlot/my-task HEAD
```

If your editor creates worktrees in a sibling `mxlot.worktrees/` directory, create the worktree with Git first and open the existing folder in the editor. Repository documentation does not change the editor's automatic worktree path.

## License

[Apache License 2.0](LICENSE).
