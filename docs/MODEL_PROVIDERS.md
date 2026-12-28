# Model registry and routing

The composition layer passes the `models` array from `harness.json` to
`harness.models.Models`. Each entry describes reasoning capacity. The
[runtime](RUNTIME_ADAPTERS.md) implements the transport and receives the
selected entry on each request. Keep credentials out of the registry.

```json
{
  "models": [
    {
      "id": "general",
      "provider": "internal",
      "context_window": 32768,
      "max_input": 28672,
      "max_output": 4096,
      "features": ["structured", "tools"],
      "runtimes": ["local"],
      "quality": 7,
      "latency_ms": 450,
      "input_price": 1.5,
      "output_price": 4,
      "available": true,
      "healthy": true,
      "limitations": ["Text only"]
    }
  ]
}
```

This fragment requires a separately configured `local` runtime. Every model
needs a unique `id`, a nonempty `provider` and a positive integer
`context_window`. Unknown fields are rejected. Optional token caps default to
the window, features to an empty list, quality to zero and health and
availability to true. Omit `runtimes` only if all configured runtimes support
this model. An empty list makes it unreachable. `limitations` contains
descriptive strings. Express enforceable restrictions via the caps, features
and runtime list.

## Selection

1. The engine supplies the task and [minimum input estimate](CONTEXT_ENGINE.md).
   The router respects optional task pins `model` and `runtime`. It requires a
   quality score at least as large as both `complexity` and `quality`. All
   three ratings are integers from 0 to 10 assigned by the operator.
2. Reserve `output_tokens` (default 1,024) and check both token caps and the
   combined window. Apply optional `max_latency_ms` and per-call `max_cost`.
   Missing prices or latency disqualify candidates under the respective cap.
3. Both model and runtime must expose every requested feature. A nonempty
   task tool list also requires `tools`. The built-in adapters recognize
   `structured`, `streaming`, `sessions` and `tools`.
4. Rank eligible models by estimated cost, then latency, then id. Unknown
   values sort last. Within a model choose the first compatible healthy runtime
   in configuration order. Failed health probes exclude that candidate. No
   compatible pair raises `ValueError`. If an otherwise compatible pair
   lacks sufficient input or output capacity, the router raises the more
   specific `ContextCapacity` to distinguish a size limit from an outage.

An embedded host can supply `Models(entries, health=probe)`. The synchronous
probe receives a model dictionary and returns a boolean. Implement its
timeout in the probe. The CLI uses declared model health and runtime checks.
The registry makes no remote provider calls. For a different catalog or
selection policy implement `Router.route` and `Router.usage` in
[harness/ports.py](../harness/ports.py) and inject the router into the engine.

## Accounting

Specify both prices in the same currency per million tokens across the
registry. An explicit zero is valid. For a 500-token input and a 1,024-token
reservation the example costs approximately 0.004846. Selection uses minimum
input. The actual request can include optional data, so this figure is a
planning estimate. Token limits, prices and latency are declarations.
Provider-side limits and billing remain external.

`usage` accepts partial runtime reports. Missing input counts use the context
estimate. Missing output counts use the UTF-8 byte length divided by three,
rounded up. `estimated` marks inferred counts or a report marked estimated.
An explicit reported cost takes precedence over calculated cost.
`cost_estimated` flags missing or inferred cost or a report marked estimated.
If neither reported cost nor complete pricing exists, cost is null. Exact
tokenization, billing reconciliation, currency conversion and automatic
discovery of provider limits are unsupported.
