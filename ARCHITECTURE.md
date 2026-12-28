# Architecture and migration

The previous distribution placed the task loop, command launch, retries, event parsing, guard evidence and final report inside its only available backend. The catalog advertised additional backends without implementations. Native event callbacks could enforce some operations during an interactive session, while the scripted coordinator had no independent model registry, context measurements, task graph or memory store.

The migration extracts reusable safeguards first, replaces the backend and its protocol, then reconnects the shell wrappers at a single composition point. The installer still handles shared distribution files and an idempotent project pointer. No provider installation, SDK or event framework is required.

## Execution boundaries

```text
operator -> scripts/factory.py -> Engine + graph + Lifecycle
                                  |       |             |
                            Models     Context      Artifacts
                                  |       |             |
                         runtime port  Memory       Store + trace
                                  |
                          structured response
                                  |
                     Engine -> Tools or Verifier
```

[The composition root](scripts/factory.py) loads the trusted configuration, instantiates ports and locks a project and run. [Engine](harness/engine.py) depends on [structural protocols](harness/ports.py) and domain code. A runtime receives a bounded JSON request and returns data. Only the coordinator may mutate the ledger. It evaluates proposed actions, builds the next context and invokes independent checks. Gate commands come from the trusted plan.

| Responsibility | Default implementation | Extension point |
| --- | --- | --- |
| Plan and schedule | [Graph](harness/graph.py), checklist intake, opt-in disjoint work | Inject a scheduler and create trusted task specifications |
| Identity and continuity | [Lifecycle](harness/lifecycle.py), stable task, temporary worker, optional session | Roles passed to the engine, separate runtime session handles |
| Model and runtime | [Models](harness/models.py), [command](adapters/command.py), [native CLI](adapters/native.py) and [fake](adapters/fake.py) runtimes | Inject a router or model health probe and a map of runtime instances |
| Context and knowledge | [Context](harness/context.py), [SQLite memory](harness/memory.py) | Inject context and memory strategies |
| Persistence | [Atomic JSON state and JSONL trace](harness/storage.py), [versioned artifacts](harness/artifacts.py) | Replace storage and artifact registry behind their contracts |
| Isolation and delivery | [Git worktree](harness/workspace.py), final diff and commit | Omit the workspace to run in place |
| Permissions and acceptance | [Tool broker](harness/security.py), [local verification](harness/verification.py) | Replace providers, approval policy or verifier in trusted code |

A custom composition root can use these ports directly. Configuration is deliberately limited to supported built-ins. Project input cannot load arbitrary Python modules as plugins.

## Sources of truth

Run state schema 3 contains the original goal, resolved project, worktree and final diff records, graph, agents, attempt counters, approvals, dead letters and artifacts. Trace events aid diagnosis. The JSON snapshot governs recovery. Project files and the SQLite memory store have independent lifetimes. They do not participate in one distributed transaction. A crash can leave a completed file operation with a pending ledger entry. Inspect it before continuing.

Artifacts use schema 1 with a unique ID, kind, project, task, author, timestamp, status, content and optional provenance. References must belong to the run. Task specifications and acceptance criteria carry explicit lists. Architecture decisions, research findings, implementation plans, code changes, review findings and the final report carry summaries. Tool results retain the result separately from the prompt. Test evidence comes from the verifier. Checkpoint and handoff contracts preserve the objective, completed and remaining work, decisions, constraints, issues, artifact references and next action.

A completion claim and an evidence record have different authority. A worker can suggest a result. A trusted check can establish only the assertions it actually tests. Approval IDs bind one request within a run. The local account and storage are trusted, so protect them from untrusted workers.

## Migration constraints

Older role envelopes remain inspectable through the standalone validator. The earlier runner's session history, backend flags, native callbacks, model defaults and tool menu have no direct equivalents. Importing an old success or authorization into the new ledger would misrepresent its scope. Preserve historical runs and user-maintained configuration separately. Installation never deletes those files or silently resumes them. The checkout's shared documents and role files are distribution sources. They are installed outside enabled projects.

Single-host POSIX locks coordinate cooperating CLI processes using the same home. A remote worker implementation needs its own health, cancellation, identity, isolation and billing semantics. Distributed leases, tamper-resistant audit storage, hosted inference and automatic remote side-effect reconciliation remain outside the included implementations.
