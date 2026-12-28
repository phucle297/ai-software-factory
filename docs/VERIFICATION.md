# Independent verification

The operator defines executable checks before work starts. A worker's success response submits a result for verification. Only the verifier records gate outcomes. Keep assertions in a trusted plan or a separate, protected test suite. A zero exit code only demonstrates that the chosen command returned success. The operator is responsible for meaningful checks and honest coverage.

## Define checks

For a simple goal, `--check` takes a JSON argument array. For a plan, attach `gates` to the task. For example, this task verifies a file that should already exist in the project.

```json
{
  "id": "check-greeting",
  "objective": "Validate the greeting",
  "acceptance": ["The greeting is Hello!"],
  "gates": [
    {
      "name": "unit",
      "argv": ["python3", "-I", "-c", "from pathlib import Path; assert Path('greeting.txt').read_text().strip() == 'Hello!'"],
      "covers": ["The greeting is Hello!"],
      "critical": true
    }
  ]
}
```

Use unique names. Every item in `covers` must exactly match a criterion in `acceptance`. Use an empty array for a supplemental check. A gate is critical by default. The same command interface supports type checking, lint, unit and integration suites, builds, security checks, regression suites and review policies. Supply the commands for your project. A review gate could validate a trusted review record and fail for unresolved findings. The harness does not supply those project-specific tools or infer review quality.

A task with `"risk":"high"` also needs successful gates named `security` and `review`. The default policy imposes no additional gate names for `normal` or `low`. Python integrations can replace this map with `Verifier(project, required={"high": {"security", "review", "integration"}})`.

## Gate environment

Gates, the `check` tool and `setup` start with only a system `PATH`, `LANG` and `PYTHONDONTWRITEBYTECODE`. Most toolchains need more. Set a trusted `gate_env` in `harness.json`.

```json
{
  "gate_env": {
    "pass": ["HOME", "JAVA_HOME"],
    "set": {"PATH": "/home/me/.nvm/versions/node/v22.0.0/bin:/usr/local/bin:/usr/bin:/bin", "CI": "1"}
  }
}
```

`pass` lists names to inherit from the shell that starts the harness. A name that is not set there is skipped. `set` gives literal, non-secret values and wins over `pass`. Commands are looked up in the resulting `PATH`. Gates run code written by the agent, so every value you pass is readable by that code. See [SECURITY.md](../SECURITY.md#what-the-harness-does-not-contain).

In a git project, each distinct gate command runs once after `setup` and before the first model call, and the worktree is then restored. This preflight ignores test results, because a gate normally fails before the work is done. A command that cannot start or exits with status 126 or 127 blocks the run without calling a model. Fix it and use `--resume RUN`. A gate script must therefore exist before the run starts. The preflight runs until it succeeds once.

During verification the same launch failures leave the result `UNVERIFIED` and block the task without starting another attempt. Resume with `--answer` to verify the same work again.

## Interpret results

| Status | Meaning |
| --- | --- |
| `VERIFIED` | All configured checks passed, required gates passed, every criterion was covered and the project snapshot stayed stable. |
| `PARTIALLY_VERIFIED` | Only noncritical checks failed, criteria are uncovered or required gate names are missing. |
| `UNVERIFIED` | No gates ran, a command could not start, checks were interrupted or a stable snapshot was unavailable. |
| `FAILED` | A critical check failed or exceeded its bounds. |

Only `VERIFIED` can satisfy the task. A result of the `check` tool never does. Inspect the run's `test_evidence` artifacts for missing gates, uncovered criteria and individual checks. For each attempted check, the verifier records the name, critical flag, coverage, UTC start time, elapsed milliseconds, exit code when available and SHA-256 hashes of the JSON argument array and both output streams. A status of `failed` with no exit code can include a bounded execution error. It also keeps a redacted tail of each stream, at most 8 KiB, in `stdout_tail` and `stderr_tail`. Recognized secrets become `[REDACTED]`. Output that cannot be redacted reliably is withheld and never stops the run. The rest of the stream is discarded.

The next attempt receives the failed checks from the latest evidence in a separate `failure` context section marked `"untrusted": true`. The [context budget](CONTEXT_ENGINE.md) shortens the tails when necessary.

## Clean final verification

In a git project, gates in the run's worktree can read ignored files that the commit will not contain, such as an edited dependency. Before asking for the final approval, the harness therefore checks out the exact final tree in a temporary worktree at `FACTORY_HOME/worktrees/<run-id>.final`, runs `setup` there and then runs every gate of every task. The approval is bound to that tree. This also happens when a run ends without a change to deliver.

- A failed gate sends its task back for another attempt with the failure output. This uses the normal attempt limit.
- A failed `setup` blocks the run without using an attempt. Resume after fixing the cause.
- The result is stored as `test_evidence` with `"clean": true` and is reused as long as the tree stays the same.
- The temporary worktree is removed afterwards. After a hard kill, the next `--resume` of that run removes it.

Plan for the time and disk space of a second `setup`. Caches outside the worktree, such as a package manager's cache in your home directory, are shared with `setup` and are not verified.

## Execution boundaries

Checks run sequentially in the project directory with a restricted environment and no implicit shell. The environment sets `PYTHONDONTWRITEBYTECODE=1`, but `python3 -I` ignores it. Add `-B` to such gates when they import project code. Otherwise Python can reuse stale bytecode after a quick edit of the same size and report the wrong result. Use absolute tool paths or [`gate_env`](#gate-environment) for executables outside the system search path. Set [`gate_prefix`](../SECURITY.md#what-the-harness-does-not-contain) to run every gate through a container wrapper. The batch shares the task timeout as its own execution budget. Each process has a 4 MiB combined output cap. Without git, keep verbose logs and build products outside the measured tree. See [process trust](../SECURITY.md).

The verifier fingerprints relative names, file modes, file contents and symbolic link targets before and after checks. It does not follow links. In a git project it covers tracked files, including deleted ones, and untracked files that git does not ignore, except in `__pycache__` directories. Dependencies and caches must therefore be ignored. Each scan is limited to 200,000 files, 2 GiB and 60 seconds. Other projects are walked in full except for `.git` and `__pycache__` directories, up to 25,000 entries, 256 MiB and ten seconds. An exceeded limit is named in the evidence reason. Special files, unreadable trees, nested repositories and modified submodules prevent verification.

A persistent change during a check invalidates its evidence, and `changed` lists up to 50 affected paths. In a worktree, the files are restored after every verification. New files left by a gate, such as test reports, are removed, listed in `created` and do not affect the result. Changed or deleted project files still prevent verification. A file that a gate puts back after the task deleted it counts as changed. If a gate changes or creates a file in one of the task's `protected_paths`, the attempt fails, because a new file there could influence a later gate. Ignored files are not restored. The engine can recheck freshness using `current(evidence)`. Keep harness state outside the project.

Snapshots cannot detect transient changes reverted between scans, external dependencies, data behind symbolic links or changes after final delivery. A saved report describes the past run. For larger projects or external build systems, implement the `Verification` port with a suitably scoped freshness strategy.
