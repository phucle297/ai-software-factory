# Orchestration

The CLI accepts a goal, a file with optional unchecked Markdown items, or a trusted JSON plan. A single goal becomes one task. Checklist items form a dependency chain. Use a plan for fan-out, fan-in, distinct acceptance checks and explicit access. Keep gate commands under operator control. A gate can execute arbitrary code in the project.

## Plan

Each plan contains a `goal` and a nonempty `tasks` array. Git projects also accept `setup`, a list of argument arrays run once in the [worktree](../README.md#git-projects). This example checks two independent files and joins their results. Run it with `--plan plan.json --workers 2` in a project containing the named files and a configured runtime.

```json
{
  "goal": "Check project documentation",
  "tasks": [
    {
      "id": "intro", "objective": "README exists", "requires": ["review"],
      "parallel": true, "resources": ["README.md"], "result_kind": "review_finding",
      "gates": [{"name":"unit","argv":["test","-s","README.md"],"covers":["README exists"]}]
    },
    {
      "id": "guide", "objective": "Guide exists", "requires": ["review"],
      "parallel": true, "resources": ["CONTRIBUTING.md"], "result_kind": "review_finding",
      "gates": [{"name":"unit","argv":["test","-s","CONTRIBUTING.md"],"covers":["Guide exists"]}]
    },
    {
      "id": "join", "objective": "README links to guide", "depends": ["intro", "guide"],
      "gates": [{"name":"integration","argv":["grep","-q","CONTRIBUTING.md","README.md"],
                 "covers":["README links to guide"]}]
    }
  ]
}
```

Each task requires a unique `id` and an `objective`. IDs use 1 to 128 ASCII letters, digits, underscores, dots and hyphens, starting with a letter or digit. The engine validates references, cycles, risk and gate coverage declarations before execution. The CLI requires explicit gates. See [verification](VERIFICATION.md) for the evidence rules.

| Field | Meaning and default |
| --- | --- |
| `requires`, `tools`, `paths` | Required capabilities default to `["implement"]`. Tools and project-relative file scopes default to empty. Use `"."` in `paths` to grant the whole project. A trusted role must support all requested capabilities and tools. |
| `protected_paths` | Project-relative files or directories this task must not change, even inside `paths`. A change fails the attempt. Comparison ignores case. |
| `parent`, `depends`, `priority` | Optional ownership link, list of successful prerequisites and integer priority. Parentage alone creates no execution order. Higher priority runs first, then plan order. |
| `acceptance`, `risk`, `gates` | Criteria default to the objective. Risk is `low`, `normal` (default) or `high`. A high-risk task runs exclusively. |
| `parallel`, `resources` | Operator opt-in for work worth overlapping. Give every participating task explicit, disjoint project-relative resources. |
| `constraints`, `decisions`, `issues`, `project_context` | Lists of required strings supplied to each invocation. |
| `result_kind` | One of `code_change` (default, except reviews default to `review_finding`), `implementation_plan`, `review_finding`, `architecture_decision`, `research_finding`. |
| `timeout`, `max_attempts`, `max_steps` | Seconds per invocation and separately per gate suite, up to 86400 (default 600). One to five attempts (default five). One to 256 invocations per attempt (default 24). |
| `budget`, `max_cost` | Optional nonnegative task total and per-invocation cost ceilings. Other routing fields are in [model providers](MODEL_PROVIDERS.md). |

A worker assigned `review` or producing a `review_finding` can report a negative verdict in `output.verdict` (`fail`, `failed` or `reject`) or set `output.critical` to true. Either triggers a failed attempt. A favorable review still requires passing independent gates.

## Scheduling

The default is one worker. A ready task can share a batch only when every participant opts in, declares resources and passes isolation checks. Ancestor and descendant conflicts in the union of `resources` and `paths` serialize work. An empty resource list is exclusive. Declare every shared resource. Lexical conflict checks cannot detect filesystem aliases, undeclared accesses or effects of trusted subprocesses.

Optional top-level configuration limits `parallel_tokens` (positive integer) and `parallel_cost` (positive number) apply to the aggregate projected input plus reserved output of concurrent calls. Unknown costs serialize work when a cost limit is configured. A Claude Code or Codex task never shares a batch. Deferred tasks remain ready. A single invocation can run alone above a parallel limit. Its own task limits still apply. These estimates guide scheduling and cannot cap an external bill. Prices and reported usage must be trusted. Runtime errors and process crashes can leave actual charges unknown.

A custom scheduler receives ready task objects and a worker count, and returns a nonempty subset of the same objects. The engine rechecks membership, count and resource conflicts. Only runtime calls run in worker threads. The coordinator consumes results in batch order and serializes broker actions, checks and state changes. Independent work may finish after another branch fails. A blocked task holds its dependents and tasks whose `paths` or `resources` overlap its own. Other ready tasks continue, and the run reports the block when nothing else can proceed. A terminal dependency failure blocks downstream tasks and retires their workers.

## Delegation

Trusted callers can add tasks with `harness.graph.delegate(state, parent, tasks)` before running an unfinished graph under its lock. A parent waits for the new tasks. A runtime may request more work only when the operator supplied `delegation_gates` on that parent. For example the gate `{"name":"unit","argv":["test","-s","README.md"],"covers":["README exists"]}` allows this response.

```json
{"status":"delegate","summary":"Check the introduction",
 "output":{"tasks":[{"id":"inspect","objective":"README exists","requires":["review"]}]}}
```

The engine matches each objective exactly against the trusted gate coverage. It rejects runtime-supplied gate commands, permissions and other extra child fields. Children have no tools, no nested delegation and independent task budgets. They inherit runtime and model pins, risk, timeout, attempt, step, output and per-call cost limits. The parent may delegate up to eight children total and receives their result artifacts after verification. Enable delegation only if separate work and its potential additional cost are authorized.
