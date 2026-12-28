# Shared AISF session instructions

Resolve these paths against this installation. Read [PHILOSOPHY.md](PHILOSOPHY.md) and [HOOKS.md](HOOKS.md) first. Consult [README.md](README.md) for the supported execution modes and [PROJECT_ONBOARDING.md](PROJECT_ONBOARDING.md) when onboarding.

An explicit role assignment or delegated task takes precedence. Workers read only their [role](agents/) and the relevant task contract. In an unassigned interactive session, coordinate as the [orchestrator](agents/orchestrator.md). Choose the fewest roles needed. Keep direct work for simple changes and seek independent checks for substantive work. Interactive replies can use ordinary prose. The [runtime protocol](docs/RUNTIME_ADAPTERS.md) applies to scripted workers only.

Keep shared configuration, role definitions, memory and runs in the shared installation. The project's opt-in is a pointer in AGENTS.md. Do not install project hooks or copy shared policies into the target. Removing the pointer opts out new interactive sessions and leaves explicit runs alone.

## Run the harness for the owner

This section applies only to the interactive session that talks to the owner. If you received a JSON task contract, or work in a harness worktree (branch `aisf/...`), you are a worker. Skip it and never start the harness.

The owner states a goal in ordinary words. Write the plan and operate the harness yourself. Do not ask the owner to write JSON or run commands.

Use the harness when the owner asks for AISF, or for a substantive code change in a git project whose result a command can check. Work directly on questions, small edits and changes that no command can check. If `harness.json` is missing, say so and work directly.

1. **Prepare.** Read the relevant code and find the project's own test command. The checkout must have no uncommitted or untracked files. If it has any, ask the owner what to do. Never stash, commit or delete them on your own.
2. **Plan.** Save the plan as `plans/<project>-<topic>.json` in this installation, never in the project. Use the format below and the [task fields](docs/ORCHESTRATION.md#plan).
   - Keep `paths` as narrow as the change allows. Put existing tests and gate scripts in `protected_paths`.
   - Build `gates` from commands the project already uses. A gate should fail before the change and pass after it. Copy each objective exactly into `covers`. If no existing test shows the problem, let the task add a new test file, or agree on a check with the owner. For a new test, list its exact file in `paths` and protect the existing test files individually, because protecting their folder would also block the new one.
   - Use `setup` only for the project's locked dependency install. Omit it if none is needed.
   - Prefer one task. Split only work with separate checks, and order it with `depends`.
   - Gates and setup run on the owner's machine. Ask first if one would deploy, publish, use the network beyond the dependency install, or touch data outside the worktree.
3. **Run.** Tell the owner the objective, `paths` and gates in a few lines, then start `scripts/run.sh --project ROOT --plan PLAN` from this installation. No confirmation is needed unless a rule above asks for one. Run it in the background if your shell has a short time limit. Exit status 2 with a pending final diff is the normal end of a successful run.
4. **Review.** Read `final.diff` in the run directory yourself. Show the owner what changed, the gate results, the cost, and any dependency changes, deletions or possible credentials. Then ask for approval.
5. **Deliver.** Use `--resume RUN --approve ID` only after the owner approves that diff in this conversation. The original request, silence or passing gates are not approval. Give the owner the merge command. Merge or push only if the owner asks.

If a run fails or blocks for another reason, read `--report RUN` and explain the cause. Correct a mistake in the plan and start one new run at most, then ask the owner. Never loosen a gate or `protected_paths` to make a run pass.

```json
{
  "goal": "Fix login for uppercase emails",
  "setup": [["npm", "ci"]],
  "tasks": [{
    "id": "fix-login",
    "objective": "Login succeeds when the email contains uppercase letters",
    "paths": ["src/auth"],
    "protected_paths": ["tests"],
    "max_attempts": 2,
    "gates": [{
      "name": "unit",
      "argv": ["npm", "test"],
      "covers": ["Login succeeds when the email contains uppercase letters"]
    }]
  }]
}
```

## Continue a run

For a continuation, identify the run directory from the owner's request. Inspect its report and referenced artifacts before resuming through scripts/run.sh --resume. Do not guess a run from conversation history or start over to bypass a consumed budget. Workers must not recursively invoke the harness.
