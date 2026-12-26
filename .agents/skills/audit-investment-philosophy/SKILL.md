---
name: audit-investment-philosophy
description: Audit mxlot's investment philosophy when its rules or the ML design, forecasts, or Portfolio entry decisions change. Check the daily trend, price-level probabilities, and entry conditions for consistency. Do not use for market analysis or trading signals.
---

# Audit the mxlot investment philosophy

The [investment philosophy](../../../knowledge/investment/investment-philosophy.md) is the source of truth. Read the current version for the rules and the previous version to identify what changed. Do not duplicate the horizons or entry rules in this skill.

## Define the scope

1. Compare against the baseline the user specifies. Otherwise, use `HEAD` for uncommitted changes. When reviewing a branch with a known target, use its merge base with the target branch. Include staged, unstaged, and new files. If you cannot identify a baseline, audit the current version and report that you could not verify its change history.
2. List the affected rules by their IDs in the investment philosophy. For a full audit, check every rule. Distinguish requested changes to the philosophy from wording that accidentally changes its meaning and design details that remain open.
3. Trace each rule through the components that produce, pass, and consume the result. Start with the [ML Agent](../../../config/agents/ml.md), [Portfolio Agent](../../../config/agents/portfolio.md), [handoff schemas](../../../packages/mxlot_core/src/mxlot_core/contracts/handoffs), and [runtime design](../../../docs/mxlot-core/design.md). Look for relevant labels, data, models, decision logic, fixtures, and tests if they exist. Review relevant files outside the diff.

## Check each rule

| Rule | What to verify |
| --- | --- |
| TREND | Check that the labels, forecast, and Portfolio agree on the trend horizon's unit and meaning. Distinguish a sideways trend from insufficient evidence. Test an uptrend with an attractive short-term short opportunity, then test the reverse. Check opening, increasing, reversing, reducing, and closing positions against the current rules. |
| MOVE | Check that inputs, labels, and results agree on what counts as reaching a level, the reference price, the units, and the start and end of the horizon. Test a price path that reaches both levels and one that reaches neither. Do not substitute probabilities of closing at a level, reaching it first, or the complement of the other event unless the current definition allows it. |
| ENTRY | Check that Portfolio enforces entry and position-increase conditions on every decision path, including when Research gives a conflicting signal or forecast data is missing. Verify that the forecast matches the instrument and cutoff and is traceable to its data and model version. Verify that ML neither makes trade decisions nor submits orders. |
| EVAL | If a pipeline exists, check data availability at the cutoff, label-window boundaries, and out-of-sample evaluation. Check calibration evidence for each probability against the event it predicts. Do not use trend classification accuracy as a substitute for evaluating price-level probabilities. |

Use tests or small examples to verify implemented behavior. If only a design exists, check concrete scenarios and report that the behavior could not be run. A demo fixture that differs from the target requirements is an expected gap if the system documents the limitation and does not treat the fixture as a forecast that meets the philosophy.

## Report and resolve findings

- Mark each affected rule as **Pass**, **Fail**, or **Unverified**. Cite the file and line and give the observed behavior or a counterexample. Report design-only or unimplemented behavior separately. Mark runtime behavior as passing only after testing the relevant execution path.
- If the task is to make changes, update the affected components within scope and verify them again. If the task is audit only, report the findings and recommend fixes. Do not change the philosophy to justify existing code. Do not turn the demo into live trading or expand the implementation scope to pass the audit.
