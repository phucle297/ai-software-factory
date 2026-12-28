# Agent lifecycle

Role definitions contain trusted instructions, capabilities and permitted tools. The CLI assembles them from the role documents and its capability map. The engine selects the first definition covering the task. Missing capabilities or tool permissions block dispatch. Each active task owns a temporary instance identified by a fresh ID. Agent IDs, stable task IDs and optional runtime session handles have different lifetimes.

| Transition | Cause |
| --- | --- |
| CREATED → READY → ACTIVE | The coordinator assigns ownership, routes the model and runtime, then persists the attempt before invocation. |
| ACTIVE → READY | A tool result is recorded or a delegation request is accepted. A parent waits for successful prerequisites. |
| ACTIVE or READY → BLOCKED → READY | A question, approval, capacity problem or incomplete verification pauses work. Resume requires a scoped response. |
| ACTIVE or READY → CHECKPOINTING → SUSPENDED | A worker asks to transfer work or context intervention requires a successor. |
| ACTIVE or READY → FAILED | A failed invocation, gate, route, interruption or limit consumes an attempt. |
| ACTIVE → SUCCEEDED → RETIRED | Independent verification succeeds. |
| SUSPENDED or FAILED → RETIRED | A replacement takes over after a durable handoff, or a terminal failure ends work. |

The registry keeps retired identities for audit. Retirement releases ownership and discards the session handle. A continuing instance may reuse a handle only when the model and runtime advertise sessions and their identities still match. A replacement starts with a reconstructed context. The engine cannot delete a remote service's retained history.

## Checkpoints and transfer

The engine records pressure and compaction before dispatch. At the prepare threshold it writes a checkpoint alongside the dispatch state. At intervention it tries one larger eligible model. If necessary, it persists a checkpoint and handoff, clears optional history and starts a fresh instance. An unsafe reconstruction blocks. An input that exceeds every eligible context window blocks before invocation. See [context](CONTEXT_ENGINE.md).

A worker can signal declining context quality through a structured response such as the following.

```json
{"status":"checkpoint","summary":"API reviewed",
 "output":{"completed":["Read contract"],"issues":["Missing fixture"],
           "next_action":"Check the integration fixtures"}}
```

The harness owns the objective, acceptance criteria, decisions, constraints, artifact IDs and attempt counter. Worker observations are advisory. Completed items and outstanding issues carry forward across transfers. The remaining list conservatively retains all unverified criteria. Handoff references must belong to the same task and project. The coordinator validates the envelope and matching checkpoint, saves the suspended or failed owner with both artifacts, and only then replaces the predecessor. A worker cannot retire itself, clear a budget, declare verification or invent an approval.

Steps remain bounded across tool calls, operator answers and checkpoint successors within an attempt. Retries start a fresh attempt under the same stable task ID. The local registry records selected model, runtime, pressure, invocation count, tokens and cost. Provider health probes, deadlines and worker responses drive replacement. The harness has no independent detector for semantic degradation, no background heartbeat and no remote worker pool.
