# Context budgeting and compaction

`harness.context.Context` builds one request from the task contract, scoped
memory, relevant artifacts and current observations. Its inputs remain intact
when it compacts a request. The engine and durable run state manage
[agent replacement](AGENT_LIFECYCLE.md) and [recovery](RECOVERY.md).

## Budget

Configure the optional `context` object in `harness.json`. These are defaults.

```json
{
  "context": {
    "safety_margin": 0.1,
    "thresholds": [0.5, 0.65, 0.75, 0.85]
  }
}
```

The margin must be at least zero and less than one. The four pressure
fractions must be strictly increasing between zero and one. For an 8,000
token model with a 6,000 input cap, 1,024 output reservation and 10% margin,
the usable input budget is 5,400.

```text
available = min(max_input, context_window - output_tokens)
input_budget = max(0, floor(available * (1 - safety_margin)))
minimum_for_routing = ceil(required_tokens / (1 - safety_margin))
```

The output reservation defaults to 1,024. The [router](MODEL_PROVIDERS.md)
checks this separately against the model's output limit. The strategy counts
compact UTF-8 JSON bytes divided by three, rounded up. This heuristic can
underestimate actual tokens, especially for code and unusual encodings.
It measures the selected sections only. Transport wrappers and runtime-held
session history are outside that estimate. Reserve extra space or replace
`ContextStrategy` when exact tokenization or host telemetry is available.

## What survives

Supply system instructions, role instructions, the task, required project
context, decisions, selected artifacts and tool definitions. These stay
mandatory. The engine selects the task's context before calling the strategy.
Memory arrives in rank order. History and tool outputs arrive oldest first.

Entries in memory, history and tool outputs stay pinned if marked
`required: true`, tagged with a `kind` of `decision`, `architecture_decision`,
`constraint`, `unresolved_question` or `handoff`, or carrying nonempty
`decisions`, `constraints`, `unresolved_questions` or `issues` fields.
Put important state in those fields or the task contract. Free text alone
cannot reliably identify a binding decision.

A `failure` section carries the redacted gate output of the latest failed
verification. Its check names and exit codes are mandatory. Under pressure the
output tails shrink from the front, down to nothing if the budget requires it,
and the section is marked `truncated: true`.

Compaction protects the newest tool result. When a complete result is too
large for the target, the request may contain its stored artifact id, name,
`truncated: true` and up to 256 characters of JSON. Keep the full artifact in
the run. A consumer needing omitted information must obtain the relevant
data before relying on it. Without an id the whole latest result remains
mandatory. Earlier unpinned outputs drop out. Optional memory is loaded by
rank, followed by recent history, preserving chronological order in the
result. No generated narrative replaces the stored task or evidence.

## Pressure and signals

Pressure is the ratio of estimated input tokens to the safe input budget.
These are operating thresholds, with no claim of model telemetry.

| Default range | Pressure | Behavior |
| --- | --- | --- |
| below 50% | normal | Continue |
| 50% to under 65% | monitor | Report section sizes |
| 65% to under 75% | selective | Clean up older tool results and prefer ranked entries |
| 75% to under 85% | prepare | Compact optional content toward 75%, preserve mandatory input |
| 85% and above | intervene | Request a checkpoint if still at this level after compaction |

Exceeding the safe input budget after compaction, or exceeding the output
limit, returns `block`. `build` returns `action`, `initial_pressure`,
`pressure`, `initial_tokens`, `input_tokens`, `input_budget`,
`output_tokens`, `section_tokens`, `compacted`, `estimated` and the selected
`sections`. Each section's count is rounded independently, so the sum can
differ from the full JSON estimate. Callers must honor `block` and
`checkpoint` before invocation. The service itself never writes a checkpoint.
