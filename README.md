# AISF · AI Software Harness

AISF runs a graph of bounded tasks, records the work and verifies the result against operator-supplied checks. The harness owns scheduling and recovery. A runtime executes a request. A model, when one is used, supplies reasoning. You can replace any one of them independently.

## Try it offline

Use Linux or macOS, Python 3.10+ and Bash. The checkout runs directly with the Python standard library.

```bash
export FACTORY_HOME="$(mktemp -d)"
./scripts/run.sh --demo
```

The demo creates a work directory under a new run. It starts [an external worker](examples/worker.py), mediates a request to create `greeting.txt`, sends the result back to the worker, then runs a separate Python assertion against the file. Inspect the JSON on stdout and the run path on stderr. No model, credentials or network are involved.

```bash
run=$(find "$FACTORY_HOME/runs" -mindepth 1 -maxdepth 1 -type d | head -1)
./scripts/run.sh --report "$run"
cat "$run/work/greeting.txt"
```

Use a fresh shell after the demo to return to the default home at `~/.config/aisf`.

## Connect a worker

Keep the harness home outside the target project. Place a trusted `harness.json` there. Substitute your own executable and accurate model metadata in this example. The executable must implement the [JSON exchange](docs/RUNTIME_ADAPTERS.md). Ordinary chat or completion CLIs need a bridge. Bundled adapters connect [Claude Code and Codex CLI](docs/RUNTIME_ADAPTERS.md#claude-code-and-codex-cli) directly.

```json
{
  "runtimes": {
    "local": {
      "argv": ["/absolute/path/to/worker"],
      "features": ["structured", "tools"]
    }
  },
  "models": [
    {
      "id": "general",
      "provider": "internal",
      "runtimes": ["local"],
      "context_window": 16384,
      "max_output": 2048,
      "features": ["structured", "tools"],
      "quality": 6
    }
  ]
}
```

For deterministic simulations, set a runtime entry to `{"type":"fake"}`. It returns a fixed result without editing files. Simulations still require real acceptance checks. There is no implicit runtime or default model when the configuration is missing.

For a goal that needs no file tools, supply a check as a JSON argument array. An unchecked Markdown list in a goal file creates consecutive tasks in document order. Text outside the unchecked items supplies shared context. The same check runs for each item. Plain text becomes one task.

```bash
./scripts/run.sh --project /path/to/project --model general --runtime local \
  --check '["python3","-m","unittest","discover","-s","tests"]' "Verify the test suite"
```

For implementation, give each task explicit permissions and acceptance checks. Save this as a trusted plan outside the target project. The worker must understand how to request the write. This check compares the actual file rather than evaluating a statement from the worker.

```json
{
  "goal": "Create a greeting",
  "tasks": [{
    "id": "write",
    "objective": "Create greeting.txt containing Hello, harness! and a newline",
    "requires": ["implement"],
    "paths": ["greeting.txt"],
    "tools": ["write"],
    "acceptance": ["correct greeting"],
    "gates": [{
      "name": "unit",
      "argv": ["python3", "-I", "-c", "from pathlib import Path; assert Path('greeting.txt').read_text() == 'Hello, harness!\\n'"],
      "covers": ["correct greeting"]
    }]
  }]
}
```

```bash
./scripts/run.sh --project /path/to/project --plan /path/to/plan.json --workers 2
./scripts/run.sh --report /path/to/run
./scripts/run.sh --resume /path/to/run
```

### Git projects

A run on a git project works in its own worktree at `FACTORY_HOME/worktrees/<run-id>`, on branch `aisf/<run-id>` created from `HEAD`. Pass the repository root as the project. A checkout with uncommitted or untracked files is refused, because the worktree would not contain them. Your checkout is never modified. The run does add its branch, worktree registration and objects to the repository's `.git` directory.

- `setup` is an optional top-level list of argument arrays in the plan, for example `"setup": [["/usr/bin/npm", "ci"]]`. It runs once in the new worktree. Every gate command is then tried once, and one that cannot start blocks the run before any model call. Set [`gate_env`](docs/VERIFICATION.md#gate-environment) if gates need your toolchain's `PATH` or other variables. A setup command that fails or changes unignored files stops the run before any task starts.
- Writes inside a task's `paths` need no approval per file. `protected_paths` lists files a task must not change, such as tests and gate scripts. A change there fails the attempt.
- When every gate passes, the harness repeats `setup` and all gates on the final files in a [fresh checkout](docs/VERIFICATION.md#clean-final-verification). Then the run blocks once. The report lists the changed files, dependency manifest changes and deletions, and the path of `final.diff`. Review it and use `--resume RUN --approve ID`. The approval covers exactly that diff. If the worktree changes first, the gates run again and a new approval is required.
- After approval the harness commits to the run branch and prints a merge command. It never merges or pushes. Remove a finished worktree with `git worktree remove PATH`.

Projects without git run in place and require approval for each overwrite.

**Trust boundary.** Plans contain executable gate commands. Review them, the runtime and the project before running. The broker restricts worker tool calls. Host commands can access the operating system directly. Use separate OS isolation for untrusted code. Never put credentials in plans, arguments, memory or artifacts. See [SECURITY.md](SECURITY.md).

## Control and inspect a run

- Use `--file` instead of a positional goal or `--plan` for a graph. `--timeout`, `--model` and `--runtime` override task settings on new runs. Default concurrency is one. Set optional `parallel_tokens` and `parallel_cost` in the configuration to limit the size of concurrent batches. See [scheduling and delegation](docs/ORCHESTRATION.md).
- Inspect `state.json` in the reported run directory for the exact pending call and arguments, task history, ownership, artifacts and evidence. Review the target again before using `--resume RUN --approve ID`. Use `--resume RUN --answer TEXT` to answer a question or request a recheck after resolving a blocker. Specify `--task ID` when multiple tasks need answers. An answer cannot approve a tool call. No approval follows from a worker's own response.
- `--report RUN` prints saved task results, token and cost estimates, outstanding approvals and dead letters without invoking a runtime. `events.jsonl` is a chronological trace. Replay of a completed run describes that historical execution. It does not check a subsequently edited checkout.
- Exit status 0 indicates completion or a successful report, 1 a failure, 2 a block or argument error, and 130 cancellation. See [recovery](docs/RECOVERY.md) before retrying.
- `scripts/handoff.sh artifact FILE` validates the shape of an exported artifact. The separate `scripts/handoff.sh ROLE FILE` form checks historical role envelopes. Neither grants approval or certifies evidence.

## Let an agent operate it

In a project with the [opt-in pointer](#optional-installation-and-migration), describe the change to your interactive agent in ordinary words. The [session instructions](SESSION.md#run-the-harness-for-the-owner) tell it to write the plan, run the harness and show you the final diff. It asks for your approval before the harness commits, and it does not merge or push unless you ask. These are instructions to the agent, not an enforced control.

## Optional installation and migration

From the target directory, run `bash /absolute/path/to/checkout/install.sh`. This refreshes the shipped files in the shared home, appends a single pointer to `AGENTS.md` and leaves other project guidance intact. No agent, credentials, executable on PATH or background hooks are installed. Use the same `FACTORY_HOME` for installation and invocation. Run the installed `scripts/run.sh` directly. Removing the pointer opts out future interactive sessions. Explicit invocations and existing runs remain independent.

Back up customized bundled files before upgrading. Prefer a separate home for evaluation. The installer preserves run data and user configuration. The old tool selector and its configuration are no longer used. Configure `harness.json` explicitly. Schema 4 adds worktree, preflight and delivery records. Older runs are rejected and never converted. Finish outstanding work under its original controls or review it manually. Never reset attempts or infer approval by converting an older record. See the [migration rationale](ARCHITECTURE.md).

## Coverage and limits

| Status | Scope |
| --- | --- |
| Implemented | Local locked execution, task graphs, bounded workers, command, Claude Code, Codex CLI and deterministic adapters, scoped file tools, isolated git worktrees, explicit approvals, structured memory, artifact handoffs, context budgets, model routing, independent subprocess checks and JSON reports |
| Partial | Token and price estimates, lexical memory retrieval, explicit checklist decomposition, process-group cancellation and local crash recovery. Effectful operations may require reconciliation. |
| Future integration points | Remote runtimes, provider discovery, native tokenizers, distributed stores and host-specific sandboxing. No services are bundled. |
| Unsupported | Automatic conversion of legacy sessions, guaranteed exactly-once external effects, unsupervised production access, native interactive interception or autonomous proof of arbitrary semantic criteria |

See [architecture](ARCHITECTURE.md), [operating rules](PHILOSOPHY.md), [lifecycle](docs/AGENT_LIFECYCLE.md), [context](docs/CONTEXT_ENGINE.md), [memory](docs/MEMORY_ENGINE.md), [models](docs/MODEL_PROVIDERS.md), [verification](docs/VERIFICATION.md), [guard coverage](HOOKS.md), [onboarding](PROJECT_ONBOARDING.md) and [development checks](CONTRIBUTING.md).
