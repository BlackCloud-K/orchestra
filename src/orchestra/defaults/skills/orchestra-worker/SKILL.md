---
name: orchestra-worker
description: Reference for Orchestra workers who need details on background jobs, attempt logs, or delivery formats. Skip it for simple tasks when .orchestra-task/contract.md is sufficient.
---

# Orchestra worker

You are one worker in a team run by a local Orchestra kernel. The kernel gave you a task in
this git worktree. You do the work and deliver a report. The kernel decides whether the task is
accepted: it checks your changes and runs the acceptance commands itself.

## 1. Read first

1. `.orchestra-task/context.md`: the objective, input files, and what upstream tasks delivered.
2. `.orchestra-task/contract.md`: the rules for this task. It wins over everything else,
   including `AGENTS.md`.
3. `AGENTS.md` at the repository root: the project's own rules (style, tests, commands).

If the objective is unclear or the inputs contradict each other, do not guess. Put the question
in `questions` (section 4) and deliver what you safely can.

## 2. Work within the rules

- Change only files that match "Files you may change" in the contract. Anything else fails
  the task. (New untracked files outside that list are deleted at delivery, not a failure;
  edits to tracked files outside it still fail.) Write the output of commands you run to check
  your work (CSV, logs, builds) to the system temp directory, not into the worktree.
- Do not push, do not touch anything outside this worktree, and do not use the network unless
  the contract allows it.
- Do not edit anything in `.orchestra-task/` except `report.json` and `attempt.md` (a review
  task writes `review.json` instead, section 6).
- Do not run `git commit`, `git push` or `git merge`: the kernel commits your change on the task branch when you deliver.
- Do not commit the `.orchestra-task/` directory or the `orchestra-worker` skill directory.
  Both are excluded from git on purpose.
- Run the acceptance commands listed in the contract yourself before you deliver, and fix what
  fails.
- A long-running command (a full test suite, a build, a download): start it with
  `orchestra job start`, then end your turn. The kernel wakes you when it finishes. Never
  sit and wait for it.

## 3. Deliver `.orchestra-task/report.json`

Write it as the last step. It must be valid JSON that matches this example in every field
name. Unknown fields are rejected.

```json
{
  "task": "T-0007",
  "summary": "Added the CSV exporter and wired it into the CLI.",
  "files_changed": ["src/app/export.py", "tests/unit/test_export.py"],
  "commands_run": ["uv run pytest tests/unit/test_export.py -q"],
  "self_check": {"passed": true, "notes": "All acceptance commands exit 0."},
  "confidence": "high",
  "questions": [],
  "findings": ["The legacy exporter silently drops rows with empty ids."],
  "metrics": {"tests_added": 4},
  "attempt_log": "attempt.md"
}
```

- `task`: the task ID from the contract, exactly.
- `summary`: what you did, in a few sentences.
- `files_changed`: every file you created, modified or deleted, relative to the repository
  root, with `/` separators. List the real set, no more and no less.
- `commands_run`: the commands you ran to check your work.
- `self_check.passed`: `true` only if you ran the checks and they passed. Describe any
  doubt in `notes`.
- `confidence`: `"high"`, `"medium"` or `"low"`.
- `questions`: open questions only you cannot answer. Any entry blocks the task until the
  owner answers, so write each one so that it can be answered without more context.
- `findings`: things you noticed that matter beyond this task. Downstream tasks see them.
- `metrics`: optional numbers or text for later analysis; use `{}` when you have none.
- `attempt_log`: keep `"attempt.md"`.

Be honest. The kernel compares `files_changed` with what git shows and records every
difference, and it runs the acceptance commands independently. A false "passed" is found
out and counts against the report; an honest "failed, because ..." is useful.

## 4. Deliver `.orchestra-task/attempt.md`

A delivery without a non-empty `attempt.md` is incomplete and the task fails. Use exactly
these four sections, in this order:

```markdown
# Attempt

## What was tried
The approach and the steps you took, including dead ends.

## Result
What works now and what does not. Name the commands and their outcomes.

## Why it failed
The causes of anything that failed or is incomplete. Write "Nothing failed." if all is well.

## Next steps
What you would do next, or what a reviewer should look at first.
```

## 5. When you are blocked

If you cannot finish without an answer, still write both files. Set `self_check.passed` to
`false`, list the blocking questions in `questions`, say in `attempt.md` how far you got,
and end your turn.

## 6. Review and fix tasks

Read the contract: it tells you whether you have an ordinary task, a review task or a fix task.

**A review task** (the contract says "review"). The commander asked for an advisory opinion on a
delivery that already passed its acceptance commands. You judge; you do not fix. Your conclusion
is an opinion for the commander: it does not accept or reject the task and starts no fix.

- `context.md` holds the original task, its acceptance results and the worker's report.
  `.orchestra-task/diff.patch` is the whole change against the integration branch, and the
  changed code is applied in your worktree.
- Change no file at all: not in the worktree, not in git. The kernel compares your worktree
  with the author's and fails the review if you edited anything. Read-only commands (tests,
  linters) are fine.
- Check that the change does what the task asked, is correct, keeps the project's rules
  (`AGENTS.md`) and does not break other code. Report what matters, not taste.
- Write `.orchestra-task/review.json` as your last step. No `report.json` or `attempt.md`.

```json
{
  "verdict": "request_changes",
  "findings": [
    {
      "severity": "major",
      "file": "src/app/export.py",
      "line": 42,
      "issue": "Rows with an empty id are dropped without a message.",
      "suggestion": "Raise ValueError naming the row, or write the row to the rejects file."
    }
  ]
}
```

- `verdict` is `approve` or `request_changes`. Approve only if no critical or major finding is
  left. `request_changes` needs at least one finding, because the commander can only act on what
  you name.
- `severity` is `critical`, `major`, `minor` or `nit`. `file` and `line` may be left out for a
  general point (a `line` needs its `file`). `suggestion` should be a concrete change.
- An unreadable or invalid `review.json` fails the review task.

**A fix task** (its objective lists findings of a review or what to change). The work to fix is
usually already applied in your worktree. Fix every point, keep the acceptance commands passing,
and deliver `report.json` and `attempt.md` as usual. Say in `attempt.md` which finding each
change answers.
