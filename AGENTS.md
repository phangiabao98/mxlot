# Local Git worktrees

Use the current local checkout by default. Create a new Git worktree only when the user explicitly requests one.

When requested, use `git worktree add` with an explicit destination under `.mxlot/<task-name>` in the main checkout, not in a sibling `mxlot.worktrees/` directory. Work in the new checkout. Do not move worktrees used by other chats.

# Investment philosophy changes

When changing [the investment philosophy](knowledge/investment/investment-philosophy.md) or the behavior that implements it, use the [audit-investment-philosophy skill](.agents/skills/audit-investment-philosophy/SKILL.md) in the same change. Report any drift or unverified behavior before calling the change complete.
