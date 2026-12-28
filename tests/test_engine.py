import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Event
import unittest

from adapters.fake import FakeRuntime
from harness.artifacts import Artifacts
from harness.context import Context
from harness.engine import Engine, new_state
from harness.graph import schedule
from harness.memory import Memory
from harness.models import Models
from harness.security import Tools
from harness.storage import Store
from harness.verification import Verifier


def gate(objective):
    return {"name": "unit", "argv": [sys.executable, "-I", "-c", "assert 2 + 2 == 4"],
            "covers": [objective]}


def task(key="a", **options):
    return {"id": key, "objective": key, "gates": [gate(key)], **options}


def reply(status, summary="work", **output):
    return dict(status=status, summary=summary, output=output)


class EngineTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.project = self.home / "project"
        self.project.mkdir()
        self.store = Store(self.home / "run")
        self.memory = Memory(self.home / "memory.db")
        self.model = {"id": "local", "provider": "test", "context_window": 16384,
                      "features": ["sessions", "tools"], "input_price": 1, "output_price": 1}
        self.roles = [{"id": "worker", "capabilities": ["implement"], "tools": ["read", "write"],
                       "instructions": "implement"},
                      {"id": "analyst", "capabilities": ["research"], "instructions": "research",
                       "tools": []}]

    def state(self, *plans):
        return new_state("run", self.project, "goal", list(plans))

    def engine(self, runtime, **kwargs):
        return Engine(self.store, {"runtime": runtime}, Models([self.model]), Context(), self.memory,
                      Artifacts(), Tools(self.project), Verifier(self.project), self.roles,
                      backoff=0, **kwargs)

    def events(self, kind):
        events = (self.store.run / "events.jsonl").read_text().splitlines()
        return [e for e in map(json.loads, events) if e["kind"] == kind]

    def test_plan_validation_before_side_effects(self):
        for plans in ([task(), task()], [task(risk="High")], [task(approved=True)],
                      [task(output_tokens="1024")], [task(features="tools")], [task(quality=11)],
                      [task(max_attempts=6)], [task(attempts=1)], [task(timeout=0)],
                      [task(parent="other")], [task(parent="b"), task("b", parent="a")],
                      [task(depends=["a"])], [task(gates=[gate("b")])], [task(resources=["../a"])],
                      [task(gates=[gate("a"), gate("a")])], [task(max_cost=float("nan"))]):
            with self.subTest(plans=plans), self.assertRaises(ValueError):
                self.state(*plans)

    def test_priority_serial_default_fanin_and_capabilities(self):
        state = self.state(task("join", depends=["a", "b"]), task(),
                           task("b", priority=5, requires=["research"], result_kind="research_finding"))
        runtime = FakeRuntime()
        result = self.engine(runtime, workers=3).run(state)
        self.assertEqual(result["status"], "SUCCEEDED")
        self.assertEqual([e["tasks"] for e in self.events("batch")], [["b"], ["a"], ["join"]])
        contexts = [r["context"]["sections"] for r in runtime.requests]
        self.assertEqual(contexts[0]["role"], "research")
        self.assertEqual(contexts[1]["artifacts"], [])
        self.assertEqual([a["kind"] for a in contexts[2]["artifacts"]], ["code_change", "research_finding"])
        self.assertTrue(all(a["status"] == "RETIRED" for a in state["agents"].values()))
        self.assertEqual(len(self.events("usage")), 3)
        self.assertTrue(result["report"]["estimated"])
        self.assertEqual(self.store.load(), result)

    def test_actual_concurrency_and_resource_conflict(self):
        barrier = Barrier(2)

        class Overlap(FakeRuntime):
            def invoke(self, request, **kwargs):
                if request["task_id"] in ("a", "b"):
                    barrier.wait(timeout=5)
                return super().invoke(request, **kwargs)

        state = self.state(task(parallel=True, resources=["src"]), task("c", parallel=True,
                           resources=["src/file"]), task("b", parallel=True, resources=["tests"]))
        self.assertEqual(self.engine(Overlap(), workers=3).run(state)["status"], "SUCCEEDED")
        self.assertEqual([e["tasks"] for e in self.events("batch")], [["a", "b"], ["c"]])
        conflict = [task(parallel=True, resources=["x"], paths=["shared"]),
                    task("b", parallel=True, resources=["y"], paths=["shared/file"])]
        self.assertEqual(len(schedule(list(self.state(*conflict)["tasks"].values()), 2)), 1)
        with self.assertRaises(ValueError):
            self.engine(FakeRuntime(), workers=2, scheduler=lambda ready, _: ready).run(self.state(*conflict))

    def test_delegation_trusted_criteria_only(self):
        request = reply("delegate", tasks=[{"id": "child", "objective": "investigate", "requires": ["research"]}])
        runtime = FakeRuntime([request])
        state = self.state(task(delegation_gates=[gate("investigate")], paths=["x"], tools=["read"]))
        result = self.engine(runtime).run(state)
        self.assertEqual(result["status"], "SUCCEEDED")
        self.assertEqual([r["task_id"] for r in runtime.requests], ["a", "child", "a"])
        self.assertEqual(runtime.requests[-1]["session"], "fake-" + runtime.requests[0]["agent_id"])
        child = result["tasks"]["child"]
        self.assertEqual((child["parent"], child["tools"], child["paths"]), ("a", [], []))
        request["output"]["tasks"][0]["gates"] = [gate("investigate")]
        state = self.state(task(delegation_gates=[gate("investigate")], max_attempts=1))
        self.assertEqual(self.engine(FakeRuntime([request])).run(state)["status"], "FAILED")
        self.assertNotIn("child", state["tasks"])

    def test_interrupted_handoff_validation_and_reconstruction(self):
        runtime = FakeRuntime([reply("checkpoint", completed=["design"], issues=["open question"])])
        state = self.state(task(constraints=["read only"], decisions=["use queue"]))
        store = self.store

        class PowerLoss(Exception):
            pass

        class Interrupt(Store):
            def save(self, snapshot):
                super().save(snapshot)
                if any(a["status"] == "SUSPENDED" for a in snapshot["agents"].values()):
                    raise PowerLoss()

        self.store = Interrupt(store.run)
        with self.assertRaises(PowerLoss):
            self.engine(runtime).run(state)
        self.store = store
        saved = store.load()
        self.assertEqual(saved["artifacts"][-1]["kind"], "handoff")
        self.assertEqual(next(iter(saved["agents"].values()))["status"], "SUSPENDED")
        saved["artifacts"][-1]["content"]["issues"] = []
        with self.assertRaises(ValueError):
            self.engine(runtime).run(saved)
        self.assertEqual(len(runtime.requests), 1)
        result = self.engine(runtime).run(store.load())
        self.assertEqual(result["status"], "SUCCEEDED")
        self.assertEqual(result["tasks"]["a"]["attempts"], 1)
        first, second = runtime.requests
        self.assertNotEqual(first["agent_id"], second["agent_id"])
        self.assertNotIn("session", second)
        transfer = second["context"]["sections"]["artifacts"][0]["content"]
        self.assertEqual(transfer["decisions"], ["use queue"])
        self.assertIn("design", transfer["completed"])
        self.assertIn("open question", transfer["issues"])
        self.assertEqual(len(self.events("succession")), 1)

    def test_crash_consumes_attempt_and_predecessor_is_replaced(self):
        class Lost(FakeRuntime):
            def invoke(self, request, **kwargs):
                raise SystemExit()

        with self.assertRaises(SystemExit):
            self.engine(Lost()).run(self.state(task(max_attempts=2)))
        crashed = self.store.load()
        self.assertEqual(crashed["tasks"]["a"]["status"], "RUNNING")
        reservation = crashed["tasks"]["a"]["reservation"]
        runtime = FakeRuntime([reply("retry", "broken strategy")])
        result = self.engine(runtime).run(crashed)
        self.assertEqual(result["status"], "FAILED")
        self.assertEqual(result["dead_letters"][0]["attempts"], 2)
        interrupted = self.events("usage")[0]
        self.assertTrue(interrupted["estimated"] and interrupted["interrupted"])
        self.assertEqual(interrupted["cost"], reservation["cost"])
        self.assertGreaterEqual(result["report"]["cost"], interrupted["cost"])
        self.assertNotIn("reservation", result["tasks"]["a"])
        self.assertEqual(runtime.requests[0]["attempt"], 2)
        self.engine(runtime).run(self.store.load())
        self.assertEqual(len(runtime.requests), 1)

    def test_unavailable_provider_and_step_limits(self):
        down = self.engine(FakeRuntime(healthy=False)).run(self.state(task()))
        self.assertEqual(down["status"], "FAILED")
        self.assertEqual(len(down["agents"]), 5)
        self.assertEqual(len(self.events("retry")), 4)
        runtime = FakeRuntime([reply("checkpoint")] * 20)
        result = self.engine(runtime).run(self.state(task(max_steps=3, max_attempts=2)))
        self.assertEqual(result["status"], "FAILED")
        self.assertEqual([r["attempt"] for r in runtime.requests], [1, 1, 1, 2, 2, 2])

    def test_scoped_answer_and_unverified_recheck(self):
        runtime = FakeRuntime([reply("blocked", "Which style?")])
        first = self.engine(runtime).run(self.state(task(), task("b", depends=["a"])))
        self.assertEqual(first["status"], "BLOCKED")
        second = self.engine(runtime).run(self.store.load(), answer="concise")
        self.assertEqual(second["status"], "SUCCEEDED")
        self.assertEqual(runtime.requests[1]["context"]["sections"]["task"]["answer"], "concise")
        self.assertNotIn("answer", runtime.requests[2]["context"]["sections"]["task"])
        self.assertEqual(second["tasks"]["a"]["attempts"], 1)
        runtime = FakeRuntime()
        self.assertEqual(self.engine(runtime).run(self.state(task(gates=[])))["status"], "BLOCKED")
        self.assertEqual(self.engine(runtime).run(self.store.load(), answer="yes")["status"], "BLOCKED")
        self.assertEqual(len(runtime.requests), 1)

    def test_approval_mutation_and_interrupted_operation_do_not_replay(self):
        target = self.project / "x"
        target.write_text("original")
        runtime = FakeRuntime([reply("tool", name="write", args={"path": "x", "content": "ok"})])
        state = self.state(task(tools=["write"], paths=["x"]))
        self.engine(runtime).run(state)
        pending = state["tasks"]["a"]["approval"]
        approval = pending["id"]
        pending["call"]["args"]["content"] = "substitution"
        with self.assertRaises(ValueError):
            self.engine(runtime).run(state, approve=approval)

        class Lost(Tools):
            def execute(self, *args, **kwargs):
                super().execute(*args, **kwargs)
                raise SystemExit()

        engine = self.engine(runtime)
        engine.tools = Lost(self.project)
        with self.assertRaises(SystemExit):
            engine.run(self.store.load(), approve=approval)
        self.assertEqual(target.read_text(), "ok")
        target.write_text("changed externally")
        result = self.engine(runtime).run(self.store.load())
        self.assertEqual(result["status"], "BLOCKED")
        with self.assertRaises(ValueError):
            self.engine(runtime).run(self.store.load(), approve=approval)
        self.assertEqual(self.engine(runtime).run(self.store.load(), answer="checked")["status"], "SUCCEEDED")
        self.assertEqual(target.read_text(), "changed externally")
        self.assertEqual(len(runtime.requests), 2)

    def test_stale_gate_rechecked_without_replaying_worker(self):
        runtime = FakeRuntime([reply("ok"), reply("blocked")])
        state = self.state(task(), task("b", depends=["a"]))
        self.assertEqual(self.engine(runtime).run(state)["status"], "BLOCKED")
        (self.project / "new").touch()
        result = self.engine(runtime).run(self.store.load(), answer="continue")
        self.assertEqual(result["status"], "SUCCEEDED")
        self.assertEqual([e["task_id"] for e in self.events("verification")], ["a", "a", "b"])
        self.assertEqual([r["task_id"] for r in runtime.requests], ["a", "b", "b"])

    def test_blocked_task_does_not_stop_independent_tasks(self):
        runtime = FakeRuntime([reply("blocked")])
        result = self.engine(runtime).run(self.state(task(), task("b"), task("c", depends=["a"])))
        self.assertEqual(result["status"], "BLOCKED")
        self.assertEqual({k: t["status"] for k, t in result["tasks"].items()},
                         {"a": "BLOCKED", "b": "SUCCEEDED", "c": "PENDING"})

    def failing(self, program, **options):
        return task(gates=[{"name": "unit", "argv": [sys.executable, "-I", "-c", program],
                            "covers": ["a"]}], **options)

    def test_retry_receives_latest_failure_as_untrusted_data(self):
        program = "import os;print('assert 1 == 2');open('mark','w');raise SystemExit(7)"
        runtime = FakeRuntime()
        self.engine(runtime).run(self.state(self.failing(program, max_attempts=2)))
        first, second = [r["context"]["sections"] for r in runtime.requests]
        self.assertNotIn("failure", first)
        failure = second["failure"]
        self.assertIs(failure["untrusted"], True)
        self.assertEqual(failure["checks"][0]["exit_code"], 7)
        self.assertIn("assert 1 == 2", failure["checks"][0]["stdout_tail"])
        self.assertNotIn("stdout_tail", json.dumps(second["artifacts"]))

    def test_new_attempt_does_not_inherit_the_last_tool_result(self):
        (self.project / "x").write_text("text")
        runtime = FakeRuntime([reply("tool", name="read", args={"path": "x"}), reply("ok")])
        plan = self.failing("raise SystemExit(1)", max_attempts=2, tools=["read"], paths=["x"])
        self.engine(runtime).run(self.state(plan))
        outputs = [len(r["context"]["sections"]["tool_outputs"]) for r in runtime.requests]
        self.assertEqual(outputs, [0, 1, 0])

    def test_large_failure_fits_the_context_budget(self):
        program = "import sys;print('q' * 9000 + 'LAST');sys.stderr.write('e' * 9000);sys.exit(1)"
        self.model["context_window"] = 4000
        runtime = FakeRuntime()
        result = self.engine(runtime).run(self.state(self.failing(program, max_attempts=2)))
        self.assertEqual(result["status"], "FAILED")
        self.assertEqual(len(runtime.requests), 2)
        context = runtime.requests[1]["context"]
        self.assertLessEqual(context["input_tokens"], context["input_budget"])
        self.assertTrue(context["sections"]["failure"]["checks"][0]["stdout_tail"].endswith("LAST\n"))

    def test_large_tools_many_events_compaction_and_checkpoint(self):
        class Streaming(FakeRuntime):
            def invoke(self, request, **kwargs):
                for _ in range(500):
                    kwargs["emit"]({"text": "chunk"})
                return super().invoke(request, **kwargs)

        (self.project / "large").write_text("z" * 100000)
        runtime = Streaming([reply("tool", name="read", args={"path": "large"}) for _ in range(3)]
                            + [reply("checkpoint", "switch")])
        state = self.state(task(tools=["read"], paths=["large"]))
        result = self.engine(runtime).run(state)
        self.assertEqual(result["status"], "SUCCEEDED")
        self.assertGreaterEqual(len(self.events("stream")), 2500)
        self.assertEqual(sum(e["compacted"] for e in self.events("context")), 4)
        latest = runtime.requests[-1]["context"]["sections"]["tool_outputs"][-1]
        self.assertTrue(latest["truncated"])
        full = next(a for a in result["artifacts"] if a["id"] == latest["id"])
        self.assertEqual(len(full["content"]["result"]["content"]), 100000)

    def test_bounded_usage_and_small_context(self):
        runtime = FakeRuntime([dict(reply("tool", name="write", args={"path": "x", "content": "ok"}),
                                    usage={"input_tokens": 100, "output_tokens": 1, "cost": 1})])
        state = self.state(task(tools=["write"], paths=["x"], budget=.1))
        result = self.engine(runtime).run(state)
        self.assertEqual(result["status"], "BLOCKED")
        self.assertEqual(result["report"]["cost"], 1)
        self.assertFalse((self.project / "x").exists())
        self.model["context_window"] = 250
        runtime = FakeRuntime()
        state = self.engine(runtime).run(self.state(task()))
        self.assertEqual(state["status"], "BLOCKED")
        self.assertFalse(runtime.requests)

    def test_atomic_save_lock_and_cancellation(self):
        state = self.state(task())
        self.store.save(state)
        with self.assertRaises(TypeError):
            self.store.save(dict(state, invalid=object()))
        self.assertEqual(self.store.load(), state)
        with self.store.locked(self.project, self.home):
            with self.assertRaises(ValueError), Store(self.store.run).locked(self.project, self.home):
                self.fail("duplicate lock")
        cancel = Event()
        cancel.set()
        runtime = FakeRuntime()
        self.assertEqual(self.engine(runtime).run(state, cancel=cancel)["status"], "CANCELLED")
        self.assertFalse(runtime.requests)
        self.assertEqual(self.engine(runtime).run(self.store.load())["status"], "SUCCEEDED")

    def test_admission_limits_always_allow_serial_progress(self):
        for limits in ({"parallel_tokens": 512}, {"parallel_cost": .00001}):
            with self.subTest(limits=limits):
                runtime = FakeRuntime()
                state = self.state(task(parallel=True, resources=["a"]),
                                   task("b", parallel=True, resources=["b"]))
                result = self.engine(runtime, workers=2, **limits).run(state)
                self.assertEqual(result["status"], "SUCCEEDED")
                self.assertEqual([e["tasks"] for e in self.events("batch")[-2:]], [["a"], ["b"]])
                self.assertEqual([r["attempt"] for r in runtime.requests], [1, 1])

    def test_repeated_transfers_keep_unresolved_items(self):
        runtime = FakeRuntime([reply("checkpoint", completed=["setup"], issues=["missing example"]),
                               reply("checkpoint", completed=["design"])])
        state = self.engine(runtime).run(self.state(task()))
        self.assertEqual(state["status"], "SUCCEEDED")
        progress = runtime.requests[-1]["context"]["sections"]["artifacts"][0]["content"]
        self.assertIn("missing example", progress["issues"])
        self.assertTrue({"setup", "design"}.issubset(progress["completed"]))

    def test_negative_review_overrules_success_and_retires_waiting_parent(self):
        runtime = FakeRuntime([reply("delegate", tasks=[{"id": "child", "objective": "inspect",
                                                         "requires": ["review"]}]),
                               reply("ok", verdict="fail")])
        self.roles[1]["capabilities"] = ["review"]
        state = self.state(task(delegation_gates=[gate("inspect")], max_attempts=1))
        result = self.engine(runtime).run(state)
        self.assertEqual(result["status"], "FAILED")
        self.assertEqual(result["tasks"]["a"]["status"], "BLOCKED")
        self.assertIn("Negative review", result["tasks"]["child"]["reason"])
        self.assertTrue(all(a["status"] == "RETIRED" for a in result["agents"].values()))

    def test_scoped_response_when_multiple_workers_block(self):
        runtime = FakeRuntime([reply("blocked"), reply("blocked")])
        state = self.state(task(parallel=True, resources=["x"]), task("b", parallel=True, resources=["y"]))
        self.assertEqual(self.engine(runtime, workers=2).run(state)["status"], "BLOCKED")
        with self.assertRaises(ValueError):
            self.engine(runtime).run(self.store.load(), answer="ambiguous")
        remaining = self.engine(runtime).run(self.store.load(), answer="for b", task_id="b")
        self.assertEqual(remaining["tasks"]["b"]["answer"], "for b")
        self.assertNotIn("answer", remaining["tasks"]["a"])
        result = self.engine(runtime).run(self.store.load(), answer="for a")
        self.assertEqual(result["status"], "SUCCEEDED")

    def test_prepare_and_intervention_context_thresholds(self):
        runtime = FakeRuntime()
        state = self.engine(runtime).run(self.state(task()))
        self.assertEqual(state["status"], "SUCCEEDED")
        estimate = runtime.requests[0]["context"]["input_tokens"]
        self.model["context_window"] = 1024 + int(estimate / (.80 * .90))
        state = self.engine(FakeRuntime()).run(self.state(task()))
        self.assertEqual(state["status"], "SUCCEEDED")
        self.assertTrue(any(a["kind"] == "checkpoint" for a in state["artifacts"]))
        self.model["context_window"] = 1024 + int(estimate / (.90 * .90))
        runtime = FakeRuntime()
        engine = self.engine(runtime)
        engine.router = Models([self.model, dict(self.model, id="larger", input_price=2, context_window=16384)])
        state = engine.run(self.state(task()))
        self.assertEqual(state["status"], "SUCCEEDED")
        self.assertEqual(runtime.requests[0]["model"]["id"], "larger")
        self.assertTrue(self.events("rerouted"))
