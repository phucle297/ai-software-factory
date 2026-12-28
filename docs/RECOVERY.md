# Recovery

Set `FACTORY_HOME` consistently for each command if using a custom home. The CLI prints the run directory on standard error. Use that exact directory in place of `$RUN`.

```sh
scripts/run.sh --report "$RUN"
scripts/run.sh --resume "$RUN"
scripts/run.sh --resume "$RUN" --answer "Use the local fixture"
scripts/run.sh --resume "$RUN" --approve "$REQUEST_ID"
```

These are alternatives. Inspect the report first. A completed or exhausted run replays its historical report without running work. A cancelled or interrupted run can continue. Only a matching approval ID can authorize a pending tool call. Review the exact call and arguments in `state.json` under the task's `approval` before granting it. When several tasks await an answer, select the intended task with `--task TASK_ID` alongside `--answer`.

## What survives a stop

* `state.json` uses schema 4. The coordinator writes a temporary file, flushes it, replaces the snapshot atomically and syncs its directory. This snapshot owns task identities, budgets, results, agent transitions, approvals and artifact envelopes. Preserve the complete run directory and its name. Runs from another schema version are rejected. Finish them with the version that created them or start a new run.
* `events.jsonl` contains timestamped events including batches, invocations, usage, context pressure, transitions, retries, verification and approval decisions. Streaming events record sizes. A crash may leave events missing or ahead of the snapshot. The snapshot controls execution.
* SQLite memory is separate. A stored hypothesis does not certify success. Project files, memory, events and the run snapshot are independent writes. Protect all of them as project data.

Use the CLI or acquire `Store.locked(project, home)` around reload and execution. Local advisory locks coordinate cooperating processes sharing a home and resolved project. They cannot exclude editors, other homes, nested project roots or uncooperative commands.

## Recovery rules

A saved running invocation consumes its attempt on interruption. When usage is lost, the engine counts the reserved input and output against the budget as an estimate. Cost stays unknown without pricing. These estimates can differ from actual billing. An interrupted Claude Code or Codex invocation is inspected on resume like a completed one. Its valid edits are kept and any violation is undone. After a hard kill the CLI process can outlive the harness, so make sure it has ended before resuming. Retrying creates a durable handoff and a new instance. A saved ready continuation, tool result or checkpoint can resume the same attempt. A failed attempt waits with exponential backoff starting at 0.1 seconds, capped at 30 seconds. The original task retains its cap of at most five attempts. Exhaustion records a dead letter with the reason, attempt count and artifact IDs. Investigate the recorded failure before deciding how to proceed. The CLI cannot reopen exhausted work.

The broker records intent and consumes any approval before acting. If a process dies in that interval, the outcome may be unknown. The run blocks on recovery. Inspect the target or external service, reconcile any effects, then answer with the observation. Recovery never automatically replays that pending operation. A new high-risk request needs a new approval. There is no general exactly-once guarantee for subprocesses or external systems.

A blocked verification can be rechecked after correction without another implementation call. Missing checks or uncovered criteria still block completion. Changed project snapshots cause fresh checks for previously successful tasks on unfinished resumes and before final success. A failed recheck may require another attempt. Completed reports describe the previously checked snapshot.

## Worktrees

For a git project, the ledger also records the worktree path, its branch, the base commit and a git tree of the latest known edits. On resume the harness checks these before any work.

| Found on resume | Result |
| --- | --- |
| Worktree intact | Continue. Edits made while the run was stopped are kept, stale evidence is rechecked and the final diff includes them. |
| Clean final verification was interrupted | Remove its temporary worktree and start it again. No attempt is used. |
| A gate was interrupted | Restore the files recorded before it started. Edits made since then are undone, and their tree id is recorded as `discarded` in `events.jsonl`. |
| Creation was interrupted | Remove the unused directory and create it again. |
| Directory missing | Recreate it from the branch, restore the recorded edits and run `setup` again. |
| Recorded edits already pruned from the repository | Refuse. Start a new run. |
| Branch moved, or another directory or link at that path | Refuse without changing anything. |
| Commit made but not recorded | Adopt it if its parent and contents match the approved diff. |

Validate migrated data offline. State validation detects structural problems and inconsistent transfers, but anyone able to rewrite the local ledger or trusted configuration controls the run. No cryptographic authenticity, distributed leases, automatic rollback or old-session conversion is provided.
