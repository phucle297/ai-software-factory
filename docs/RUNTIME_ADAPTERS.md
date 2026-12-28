# Runtime adapters

The engine selects an execution backend for each invocation through [Runtime](../harness/ports.py). Runtime objects expose a `features` collection, `health() -> bool` and `invoke(request, *, timeout, cancel, emit) -> dict`. The adapter owns transport, process cleanup, cancellation and response parsing. The harness owns retries, tool decisions and task state.

## Run an offline exchange

From the checkout, run `scripts/run.sh --demo`. It uses the [example worker](../examples/worker.py), an actual subprocess that requests a file write and returns a result on the next invocation. A separate command checks the file. This exercises process execution without connecting to an inference service.

For your own executable, add an entry under `runtimes` in `harness.json` and configure a compatible [model](MODEL_PROVIDERS.md). For example, a configured command that supports all four features can use this entry.

```json
{
  "worker": {
    "argv": ["/opt/workers/bin/agent", "--stdio"],
    "features": ["structured", "tools", "streaming", "sessions"]
  }
}
```

Replace the path and flags with those of a trusted implementation. Use absolute file arguments because the current directory changes. Omit `features` for the default `structured` and `tools`. Each flag advertises support. An enabled feature does not require use on every turn. The engine checks both model and runtime features when routing. Command health checks whether the executable is available through an absolute path or the system command search path. Remote provider availability requires a separate probe.

## Command protocol

Each invocation creates a new process and writes a single UTF-8 JSON object with a trailing newline to its standard input. The abbreviated request below shows the outer fields.

```json
{
  "task_id": "greet",
  "agent_id": "worker-1",
  "attempt": 1,
  "model": {"id": "offline", "provider": "example", "context_window": 16384},
  "context": {"sections": {"task": {"objective": "Write a greeting"}, "tools": ["write"], "tool_outputs": []}}
}
```

The actual [context](CONTEXT_ENGINE.md) includes instructions, retrieved information, resource estimates and any previous tool result selected for the turn. When both runtime and model support sessions, a continuing agent on the same backend and model may receive an optional `session` string. Treat it as an opaque handle of at most 1024 characters. Keep credentials and conversation bodies out of it. New processes do not share a working directory.

Write one object per line to standard output. With streaming enabled, emit zero or more flushed events followed by exactly one final response. Reserve standard error for diagnostics. The harness discards that stream and records event sizes in the trace.

```jsonl
{"event":"chunk","text":"Preparing a greeting"}
{"status":"tool","summary":"Create the greeting","output":{"name":"write","args":{"path":"greeting.txt","content":"Hello!\n"}}}
```

After the broker executes an allowed tool, the harness invokes the runtime again with a new request. See the [tool reference](../SECURITY.md#file-tools) for every tool, its arguments and its error results. If compaction leaves only an excerpt of a large read, request a smaller page from the file.

```json
{"status":"tool","summary":"Read the next section","output":{"name":"read","args":{"path":"src/file.txt","offset":1000,"limit":500}}}
```

The zero-based offset and positive limit count Unicode code points. The broker returns `{"content":"..."}`. Advance the offset by the number of characters received. A short or empty page signals the end. Each call reads the current file, so changes between calls can shift the offsets.

A final response can include measured usage.

```json
{"status":"ok","summary":"Created greeting.txt","output":{"files":["greeting.txt"]},"usage":{"input_tokens":312,"output_tokens":27,"cost":0.001,"estimated":false}}
```

Every response requires a nonempty summary and an output object. Only `usage` and `session` are optional top-level response fields. Report nonnegative integer token counts and a finite nonnegative cost when available. Omit unknown measurements. The harness estimates missing token counts.

| Status | Harness behavior |
| --- | --- |
| `ok` | Record the result and run independent [verification](VERIFICATION.md). |
| `retry` | Record the failure and apply the task retry budget. |
| `blocked` | Pause for information. An answer cannot approve a tool call. |
| `checkpoint` | Build a validated transfer. Output may contain `completed` and `issues` lists and a `next_action` string. |
| `tool` | Require the tools feature and an exact `name` and `args` pair. See [permissions](../SECURITY.md). |
| `delegate` | Propose `output.tasks` entries with `id`, `objective` and optional `requires`. The engine requires preauthorized objectives with trusted gates. |

## Limits and extensions

The bundled command transport limits requests to 8 MiB and combined output to 4 MiB per invocation. It polls for cancellation, checks deadlines and ends the process group on exit. It raises `ValueError` on timeout, cancellation, oversized output, malformed protocol or nonzero exit. Use a timeout in seconds greater than zero and at most 86400. The operating system can delay process creation or termination. See [security limitations](../SECURITY.md) before connecting a new worker.

The CLI also recognizes `{"type":"fake"}`. In Python, `FakeRuntime(responses=[...])` consumes a queue of responses and then returns deterministic simulation results. It supports simulated sessions and streaming, records requests for tests and has a mutable `healthy` flag. It performs no inference.

For another transport, implement the runtime port and register an instance in the runtime map passed to the engine. Choose explicit capabilities, enforce time and output limits, strip provider-specific fields and normalize failures without including private data. Custom transports must cooperate with cancellation. The CLI currently constructs only the two bundled adapters. There is no bundled remote client or live provider test.
