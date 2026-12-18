# AGENTS.md

This project is managed with Orchestra.

## Worker Rules

1. Only modify files listed in `constraints.paths_allowed` of your task spec.
2. Do not push, delete files outside your worktree, or perform external side effects.
3. Use `orchestra job start` for long-running commands, then finish your turn.
4. Write `.orchestra-task/report.json` and `.orchestra-task/attempt.md` when done.
5. Record blocking questions in `questions` instead of guessing.
