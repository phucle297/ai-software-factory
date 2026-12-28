import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from adapters.fake import FakeRuntime
from harness.artifacts import Artifacts
from harness.context import Context
from harness.memory import Memory
from harness.models import Models
from harness.ports import ContextCapacity


MODEL = dict(id="balanced", provider="primary", context_window=8000,
             features=["tools", "structured"], max_input=6000, max_output=2048,
             quality=7, latency_ms=100, input_price=1, output_price=2)


class RoutingTests(unittest.TestCase):
    def test_cost_selection_and_compatibility(self):
        slow = dict(MODEL, id="slow", latency_ms=500, input_price=.5)
        premium = dict(MODEL, id="premium", input_price=2, quality=10, runtimes=["second"])
        models = Models([premium, MODEL, slow])
        machines = {"first": FakeRuntime(), "second": FakeRuntime()}

        def pick(**task):
            key, model = models.route(task, machines, 500)
            return key, model["id"]

        self.assertEqual(pick(), ("first", "slow"))
        self.assertEqual(pick(max_latency_ms=150), ("first", "balanced"))
        self.assertEqual(pick(complexity=8), ("second", "premium"))
        self.assertEqual(pick(quality=9), ("second", "premium"))
        self.assertEqual(pick(runtime="second", model="balanced"), ("second", "balanced"))
        with self.assertRaises(ValueError):
            pick(model="premium", runtime="first")
        with self.assertRaises(ValueError):
            pick(max_cost=.001)

    def test_provider_outage_and_runtime_features(self):
        def health(model):
            if model["provider"] == "primary":
                raise TimeoutError()
            return True

        machines = {"down": FakeRuntime(healthy=False), "basic": FakeRuntime(features=[]),
                    "ok": FakeRuntime()}
        backup = dict(MODEL, id="backup", provider="secondary", input_price=3)
        models = Models([MODEL, backup, dict(MODEL, id="disabled", available=False)], health=health)
        key, model = models.route({"tools": ["read"]}, machines, 400)
        self.assertEqual((key, model["id"]), ("ok", "backup"))
        with self.assertRaises(ValueError):
            models.route({"features": ["streaming"]}, machines, 400)
        with self.assertRaises(ValueError):
            models.route({"model": "balanced"}, machines, 400)

    def test_unknown_cost_or_latency_and_token_limits(self):
        models = Models([dict(MODEL, input_price=None, latency_ms=None)])
        for task, inputs in [({"max_cost": 10}, 1), ({"max_latency_ms": 1000}, 1),
                             ({"output_tokens": 2049}, 1), ({}, 6001),
                             ({"output_tokens": 2048}, 6000), ({"quality": -1}, 1)]:
            with self.subTest(task=task, inputs=inputs), self.assertRaises(ValueError):
                models.route(task, {"worker": FakeRuntime()}, inputs)

    def test_capacity_failure_requires_a_compatible_pair(self):
        models = Models([MODEL])
        with self.assertRaises(ContextCapacity):
            models.route({}, {"local": FakeRuntime()}, 6001)
        with self.assertRaises(ValueError) as unavailable:
            models.route({}, {"local": FakeRuntime(healthy=False)}, 6001)
        self.assertNotIsInstance(unavailable.exception, ContextCapacity)
        larger = dict(MODEL, id="larger", max_input=7000, input_price=2)
        chosen = Models([MODEL, larger]).route({}, {"local": FakeRuntime()}, 6001)
        self.assertEqual(chosen[1]["id"], "larger")

    def test_usage(self):
        models = Models([MODEL])
        guessed = models.usage(MODEL, {}, 200, "abc🙂")
        self.assertEqual(guessed, dict(input_tokens=200, output_tokens=3, estimated=True,
                                       cost=206 / 1_000_000, cost_estimated=True))
        self.assertIsNone(models.usage({}, None, 200, "abc")["cost"])
        actual = models.usage(MODEL, dict(input_tokens=15, output_tokens=0, cost=0), 100, "abc")
        self.assertFalse(actual["cost_estimated"])
        self.assertFalse(actual["estimated"])
        self.assertEqual(actual["cost"], 0)
        for report in (dict(cost=float("nan")), dict(input_tokens=-1), dict(output_tokens=True)):
            with self.assertRaises(ValueError):
                models.usage(MODEL, report, 1, "")

    def test_bad_registration(self):
        for registry in ([MODEL, MODEL], [dict(MODEL, quality=11)], [dict(MODEL, available=1)],
                         [dict(MODEL, input_price=-1)], [dict(MODEL, features="tools")],
                         [dict(MODEL, context_window=0)], [dict(MODEL, unknown=True)]):
            with self.assertRaises(ValueError):
                Models(registry)


class ContextTests(unittest.TestCase):
    def test_budget_pressure_and_block(self):
        context = Context(safety_margin=.2)
        model = dict(context_window=2000, max_input=1000, max_output=200)
        for ratio, pressure, action in [(.45, "normal", "continue"), (.55, "monitor", "continue"),
                                         (.67, "selective", "continue"), (.78, "prepare", "continue"),
                                         (.90, "intervene", "checkpoint"), (1.1, "intervene", "block")]:
            sections = {"task": {"output_tokens": 100}, "system": "x" * (int(2400 * ratio) - 40)}
            result = context.build(model, sections)
            self.assertEqual(result["input_budget"], 800)
            self.assertEqual(result["pressure"], pressure)
            self.assertEqual(result["action"], action)
            self.assertEqual(result["input_tokens"], context.estimate(sections))
            self.assertEqual(context.minimum(sections) <= 1000, action != "block")
        self.assertEqual(context.build(model, {"task": {}})["action"], "block")
        self.assertEqual(context.build({"context_window": 2024}, {"task": {}})["input_budget"], 800)
        with self.assertRaises(ValueError):
            Context(thresholds=[.4, .4, .6, .9])

    def test_repeated_compaction_and_inspection(self):
        context = Context()
        history = [{"constraints": ["keep"]}, {"kind": "decision", "value": "one"},
                   {"unresolved_questions": ["why?"]}]
        sections = dict(system="rules", role="builder", task={"objective": "repair"},
                        project=["spec"], decisions=["two"], memory=["important"],
                        history=history, artifacts=["design"], tools=["read"], tool_outputs=[])
        for batch in range(3):
            history.extend(f"event {batch} {n}" for n in range(5000))
            result = context.build(MODEL, sections)
            selected = result["sections"]
            self.assertEqual(result["initial_pressure"], "intervene")
            self.assertEqual(result["action"], "continue")
            self.assertTrue(result["compacted"])
            self.assertEqual(selected["history"][:3], history[:3])
            self.assertEqual(selected["history"][-1], history[-1])
            self.assertLess(len(selected["history"]), 2000)
            self.assertEqual(result["section_tokens"]["task"], context.estimate(sections["task"]))
            for key in sections.keys() - {"history"}:
                self.assertEqual(selected[key], sections[key])
        self.assertEqual(len(history), 15003)

    def test_large_tool_output_keeps_reference_or_blocks(self):
        context = Context()
        tool = Artifacts().make("tool_result", "p", "t", "a", {"name": "read", "result": "x" * 1_000_000})
        sections = {"task": {}, "tool_outputs": [tool]}
        self.assertLess(context.minimum(sections), 1000)
        result = context.build(MODEL, sections)
        latest = result["sections"]["tool_outputs"][-1]
        self.assertTrue(latest["truncated"])
        self.assertEqual(latest["id"], tool["id"])
        self.assertLessEqual(len(latest["excerpt"]), 256)
        self.assertEqual(len(tool["content"]["result"]), 1_000_000)
        del tool["id"]
        self.assertEqual(context.build(MODEL, sections)["action"], "block")


class MemoryTests(unittest.TestCase):
    def setUp(self):
        storage = tempfile.TemporaryDirectory()
        self.addCleanup(storage.cleanup)
        self.path = Path(storage.name) / "memory.sqlite3"
        self.now = 100
        self.db = Memory(self.path, clock=lambda: self.now)
        self.task = dict(scope="task", entity="r/t", content="prefer blue", source="worker")
        self.query = dict(project="p", role="review", task="r/t", query="prefer")

    def test_capture_update_promotion_expiration_and_archive(self):
        identifier = self.db.capture(**self.task, related=["commit"], ttl=30)
        self.assertEqual(identifier, self.db.capture(**self.task))
        self.now += 1
        self.db.update(identifier, source="reviewer", relevance=.8)
        item = self.db.retrieve(**self.query)[0]
        self.assertEqual((item["kind"], item["related"]), ("hypothesis", ["commit"]))
        self.assertEqual(item["relevance"], .8)
        self.assertEqual(item["updated_at"], 101)
        self.assertEqual(item["created_at"], 100)
        with self.assertRaises(ValueError):
            self.db.promote(identifier, source="curator", evidence="")
        verified = self.db.promote(identifier, scope="project", entity="p",
                                   source="curator", evidence="audit 1")
        self.now += 30
        db = Memory(self.path, clock=lambda: self.now)
        results = db.retrieve(**self.query)
        self.assertEqual([r["id"] for r in results], [verified])
        self.assertEqual(results[0]["provenance"][-1]["from"], identifier)
        self.assertEqual(results[0]["kind"], "fact")
        self.assertIsNone(results[0]["expires_at"])
        with self.assertRaises(ValueError):
            db.promote(identifier, source="curator", evidence="audit 2")
        self.assertEqual(db.expire(), 1)
        self.assertEqual(db.get(identifier)["status"], "expired")
        db.archive(verified)
        self.assertEqual(db.get(verified)["status"], "archived")
        self.assertFalse(db.retrieve(**self.query))

    def test_scope_filtering_and_conflicts(self):
        for scope, entity in [("project", "p"), ("role", "review"),
                              ("task", "r/t"), ("organization", "*")]:
            self.db.capture(scope=scope, entity=entity, content="prefer blue", source="one")
        self.db.capture(scope="project", entity="p", content="prefer green", source="two")
        self.db.capture(scope="project", entity="p", content="other concern", source="three")
        results = self.db.retrieve(**self.query)
        self.assertEqual(len(results), 5)
        self.assertEqual({r["source"] for r in results}, {"one", "two"})
        other = self.db.retrieve(project="q", role="new", task="another/t", query="prefer")
        self.assertEqual([r["scope"] for r in other], ["organization"])
        for patch in [dict(scope="invalid"), dict(source=" "), dict(confidence=2), dict(ttl=-1)]:
            with self.assertRaises(ValueError):
                self.db.capture(**{**self.task, **patch})

    def test_simultaneous_capture_is_idempotent(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            identifiers = list(pool.map(lambda _: self.db.capture(**self.task), range(20)))
        self.assertEqual(len(set(identifiers)), 1)

    def test_large_store_ranked_retrieval(self):
        for number in range(2000):
            self.db.capture(scope="project", entity="p", content=f"prefer blue {number}", source="one")
        expected = self.db.capture(scope="project", entity="p", content="prefer dark blue", source="two")
        results = self.db.retrieve(**dict(self.query, query="prefer dark blue"))
        self.assertEqual(len(results), 8)
        self.assertEqual(results[0]["id"], expected)
        with self.assertRaises(ValueError):
            self.db.retrieve(**self.query, limit=-1)


class ArtifactTests(unittest.TestCase):
    def test_version_identity_and_json_serialization(self):
        registry = Artifacts()
        content = dict(summary="implemented", files=["a"])
        artifact = registry.make("code_change", "p", "t", "a", content, provenance={"commit": "abc"})
        self.assertEqual(artifact["schema_version"], 1)
        content["files"].append("b")
        self.assertEqual(artifact["content"]["files"], ["a"])
        restored = json.loads(json.dumps(artifact))
        registry.validate(restored)
        self.assertEqual(restored["id"], artifact["id"])
        for patch in (dict(schema_version=True), dict(schema_version=2), dict(id=""),
                      dict(kind="unknown"), dict(author=""), dict(task=""), dict(project=None),
                      dict(timestamp="bad"), dict(content={}), dict(provenance=float("nan"))):
            with self.assertRaises(ValueError):
                registry.validate({**restored, **patch})

    def test_contracts(self):
        registry = Artifacts()
        handoff = dict(objective="build", completed=[], remaining=["test"], next_action="retry",
                       decisions=[], constraints=[], artifacts=["plan"], issues=[])
        examples = dict(task_spec=dict(objective="build", acceptance=["works"]),
                        acceptance_criteria=dict(criteria=["works"]),
                        test_evidence=dict(status="UNVERIFIED", checks=[]),
                        checkpoint=handoff, handoff=handoff, tool_result=dict(name="read", result=None))
        for kind in ("architecture_decision", "research_finding", "implementation_plan",
                     "review_finding", "final_report"):
            examples[kind] = dict(summary="done")
        for kind, content in examples.items():
            registry.make(kind, "project", "task", "author", content)
            for key in content:
                missing = content.copy()
                missing.pop(key)
                with self.subTest(kind=kind, missing=key), self.assertRaises(ValueError):
                    registry.make(kind, "project", "task", "author", missing)
        with self.assertRaises(ValueError):
            registry.make("test_evidence", "p", "t", "a", dict(status="VERIFIED", checks=[]))
