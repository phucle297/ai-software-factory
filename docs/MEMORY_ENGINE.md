# Persistent memory

The CLI opens `memory.sqlite3` in the harness home. Every operation uses a
short SQLite transaction. Memory is separate from the run's task records,
checkpoints and verification evidence. Treat retrieved text as untrusted data.
Keep the home private and use a separate home for each organization or trust
boundary. This local database has no built-in encryption or user authentication.

## Scope

| Scope | Entity key | Visibility |
| --- | --- | --- |
| `organization` | Configured organization, default `*` | Every project in the same organization |
| `project` | Resolved project directory | All roles in the project |
| `role` | Role id | That role across projects sharing this database |
| `task` | `run_id/task_id` | That task across attempts, recovery and agent changes |

Role entries can hold reusable skill knowledge. Keep project-specific details
out of shared role and organization memory. The engine captures a successful
worker response's summary (up to 2,048 characters) as a **task hypothesis**
with its result artifact as the source. This can happen before verification.
A passing gate never promotes an observation automatically.

## Lifecycle

The following example uses a scratch database and a simulated clock. The
host's curator is responsible for inspecting evidence before promotion.

```python
from pathlib import Path
from tempfile import TemporaryDirectory
from harness.memory import Memory

with TemporaryDirectory() as directory:
    now = 100
    db = Memory(Path(directory) / "notes.sqlite3", clock=lambda: now)
    note = db.capture(scope="task", entity="run1/build",
                      content="Build outputs belong under dist/",
                      source="result-42", ttl=60, related=["build"])
    db.update(note, source="maintainer", relevance=0.9)
    fact = db.promote(note, scope="project", entity="/work/app",
                      source="maintainer", evidence="Reviewed build configuration")
    now += 61
    assert db.expire() == 1
    rows = db.retrieve(project="/work/app", role="builder",
                       task="run2/build", query="build outputs")
    assert rows[0]["id"] == fact
    db.archive(fact)
    assert db.get(fact)["status"] == "archived"
```

- Capture validates scope, entity, source, text, related entity names and
  scores. Active entries have stable IDs. Repeating the same scope, entity,
  trimmed content, source and kind reuses the existing ID without refreshing
  its lifetime. Different sources and conflicting decisions remain separate.
- Confidence and relevance range from zero to one and default to 0.5.
  `update` changes these scores and records the curator and time. For changed
  content capture a new entry and archive the superseded one. `related` can
  link the old ID. Provenance records the source, optional JSON details and
  review history.
- Timestamps are Unix seconds. Hypotheses expire after 30 days by default.
  Supply a positive `ttl` in seconds for shorter or longer retention.
  Retrieval and promotion exclude expired entries immediately. Insertion or
  `expire()` marks expired rows. `get` exposes the stored status for audit.
- Promotion requires an active hypothesis, a named source and an evidence
  string. It creates a separate permanent fact referencing the hypothesis.
  The default destination is the original scope. To move the knowledge,
  specify both destination scope and entity. Promotion records the curator's
  decision and does no automated evidence validation.
- Archive removes an entry from future retrieval. Historical rows remain
  available for inspection. There is no background deletion or size quota.

## Retrieval and extension

`retrieve` returns eight entries by default and accepts limits from 0 to 64.
SQLite filters the four scopes and ranks matching content using up to 16
distinct terms from the first 4,096 query characters. Current task entries
remain eligible without a match. A query with no terms includes all eligible
entries up to the limit. Ties prefer facts, relevance, confidence, then recent
updates. The [context strategy](CONTEXT_ENGINE.md) can omit lower-ranked
entries to fit the request.

This is lexical substring matching. SQLite's built-in lowercasing has limited
Unicode support. Large eligible scopes still require a text scan. A host can
inject another `MemoryBackend` implementing `capture` and `retrieve`.
Curation methods belong to the selected backend. There is no curator CLI,
semantic search service or automatic migration of historical conversations.
