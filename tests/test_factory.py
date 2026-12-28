"""Integration tests cross real process, project, lock and restart boundaries."""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest


ROOT = Path(__file__).resolve().parents[1]
WORKER = ROOT / "examples/worker.py"
CHECK = [sys.executable, "-I", "-c", "from pathlib import Path; assert Path('proof').read_text() == 'ok'"]


class FactoryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name)
        self.project = self.base / "project with spaces"
        self.project.mkdir()
        self.home = self.base / "harness's home"
        self.home.mkdir()
        self.env = dict(os.environ, FACTORY_HOME=str(self.home), HOME=str(self.base / "user"))
        self.entry = ROOT / "scripts/run.sh"
        self.config = {
            "runtimes": {"worker": {"argv": [sys.executable, "-I", str(WORKER)]}},
            "models": [{"id": "one", "provider": "offline", "context_window": 32768,
                        "features": ["structured", "tools"]}],
        }
        self.goal = "Check proof"
        self.plan = self.base / "trusted.json"
        self.task = {"id": "work", "objective": self.goal,
                     "gates": [{"name": "unit", "argv": CHECK, "covers": [self.goal]}]}

    def configure(self, program=None):
        if program:
            self.config["runtimes"]["worker"]["argv"] = [sys.executable, "-I", "-c", program]
        (self.home / "harness.json").write_text(json.dumps(self.config))
        self.plan.write_text(json.dumps({"goal": self.goal, "tasks": [self.task]}))

    def invoke(self, *args, code=0, entry=None):
        result = subprocess.run([entry or self.entry, *args], cwd=self.project,
                                capture_output=True, text=True, timeout=20, env=self.env)
        self.assertEqual(result.returncode, code, result.stderr + result.stdout)
        return result.stdout

    def run_folder(self):
        run, = [p for p in (self.home / "runs").iterdir() if p.is_dir()]
        return run

    def state(self):
        return json.loads((self.run_folder() / "state.json").read_text())

    def test_demo_uses_real_worker_and_gate_and_replays_saved_report(self):
        first = self.invoke("--demo")
        run = self.run_folder()
        self.assertEqual((run / "work/greeting.txt").read_text(), "Hello, harness!\n")
        self.assertEqual(list(self.project.iterdir()), [])
        self.assertEqual(json.loads(first)["status"], "SUCCEEDED")
        self.assertIn("VERIFIED", first)
        self.assertTrue(any(a["kind"] == "test_evidence" for a in self.state()["artifacts"]))
        trace = (run / "events.jsonl").read_text()
        self.assertTrue(all("timestamp" in json.loads(line) for line in trace.splitlines()))
        self.assertEqual(first, self.invoke("--report", run))
        self.assertEqual(first, self.invoke("--resume", run))
        self.assertEqual(trace, (run / "events.jsonl").read_text())

    def test_goal_checklist_and_capability_selection(self):
        (self.project / "proof").write_text("ok")
        goal = self.base / "goal.txt"
        goal.write_text("Inspect café\n- [ ] first\n- [ ] second\n")
        self.config["runtimes"] = {"offline": {"type": "fake"}}
        self.configure()
        self.invoke("--file", goal, "--check", json.dumps(CHECK), "--runtime", "offline", "--model", "one")
        state = self.state()
        self.assertEqual(state["goal"], goal.read_text())
        self.assertEqual(state["tasks"]["step-1"]["project_context"], ["Inspect café"])
        self.assertEqual(state["tasks"]["step-2"]["depends"], ["step-1"])
        self.assertEqual(state["tasks"]["step-1"]["attempts"], 1)

    def test_overwrite_waits_for_exact_human_approval(self):
        target = self.project / "greeting.txt"
        target.write_text("Keep this until approved")
        self.task.update(paths=["greeting.txt"], tools=["write"])
        self.task["gates"][0]["argv"] = [*CHECK[:-1], CHECK[-1].replace("proof", "greeting.txt")
                                        .replace("'ok'", "'Hello, harness!\\n'")]
        self.configure()
        blocked = json.loads(self.invoke("--plan", self.plan, code=2))
        approval = blocked["pending"][0]["approval_id"]
        self.assertTrue(approval)
        for flag, answer in [("--answer", "yes"), ("--approve", "unrelated")]:
            result = subprocess.run([self.entry, "--resume", self.run_folder(), flag, answer],
                                    cwd=self.project, capture_output=True, timeout=10, env=self.env)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(target.read_text(), "Keep this until approved")
        self.invoke("--resume", self.run_folder(), "--approve", approval)
        self.assertEqual(target.read_text(), "Hello, harness!\n")
        self.assertTrue(self.state()["approvals"])

    def test_failed_real_check_outweighs_worker_claim_and_cap_survives_resume(self):
        self.task["max_attempts"] = 2
        self.configure("""import json
print(json.dumps({"status":"ok","summary":"All tests passed","output":{"verdict":"pass"}}))""")
        self.invoke("--plan", self.plan, code=1)
        before = self.state()
        self.assertEqual(before["tasks"]["work"]["attempts"], 2)
        self.assertTrue(before["dead_letters"])
        self.invoke("--resume", self.run_folder(), code=1)
        self.assertEqual(before, self.state())

    def test_missing_configuration_and_legacy_state_fail_closed(self):
        self.invoke(self.goal, "--check", json.dumps(CHECK), code=1)
        self.assertFalse((self.home / "runs").exists())
        run = self.home / "runs/previous"
        run.mkdir(parents=True)
        path = run / "state.json"
        path.write_text('{"attempts":4}')
        self.invoke("--resume", run, code=1)
        self.assertEqual(path.read_text(), '{"attempts":4}')

    def test_project_lock_prevents_overlapping_writes(self):
        self.configure()
        directory = self.home / "locks"
        directory.mkdir()
        with (directory / hashlib.sha256(os.fsencode(self.project)).hexdigest()).open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.invoke("--plan", self.plan, code=1)
        self.assertEqual(list(self.project.iterdir()), [])

    def test_real_interruption_and_restart(self):
        marker = self.base / "started"
        (self.project / "proof").write_text("ok")
        self.configure(f"""import json,sys,time,pathlib
request=json.load(sys.stdin)
if request['attempt']==1:
    pathlib.Path({str(marker)!r}).touch()
    time.sleep(10)
print(json.dumps({{"status":"ok","summary":"Ready","output":{{}}}}))""")
        with subprocess.Popen([self.entry, "--plan", self.plan], env=self.env, cwd=self.project,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE) as process:
            try:
                deadline = time.monotonic() + 5
                while not marker.exists() and process.poll() is None and time.monotonic() < deadline:
                    time.sleep(.02)
                self.assertTrue(marker.exists())
                process.send_signal(signal.SIGINT)
                stdout, stderr = process.communicate(timeout=4)
                self.assertEqual(process.returncode, 130, (stdout, stderr))
            finally:
                if process.poll() is None:
                    process.kill()
        self.assertEqual(self.state()["tasks"]["work"]["attempts"], 1)
        self.invoke("--resume", self.run_folder())
        self.assertEqual(self.state()["tasks"]["work"]["attempts"], 2)

    def test_handoff_validator_requires_evidence(self):
        path = self.base / "response.json"
        path.write_text(json.dumps({"status": "ok", "summary": "Passed", "output": {"verdict": "pass"}}))
        self.invoke("qa", path, code=1, entry=ROOT / "scripts/handoff.sh")
        path.write_text(json.dumps({"status": "ok", "summary": "Planned",
                                    "output": {"acceptance_criteria": ["Check proof"]}}))
        self.invoke("pm", path, entry=ROOT / "scripts/handoff.sh")

    def test_installer_is_idempotent_and_preserves_config_and_runs(self):
        guidance = self.project / "AGENTS.md"
        original = "# Existing conventions\n\nKeep café spelling."
        guidance.write_text(original)
        self.configure()
        marker = self.home / "runs/keep.txt"
        marker.parent.mkdir()
        marker.write_text("saved state")
        for _ in range(2):
            self.invoke(ROOT / "install.sh", entry="bash")
        installed = guidance.read_text()
        self.assertTrue(installed.startswith(original + "\n\n"))
        self.assertIn(f"\x60{self.home}/SESSION.md\x60", installed)
        self.assertEqual(installed.count("<!-- AISF -->"), 1)
        self.assertEqual(list(self.project.iterdir()), [guidance])
        self.assertEqual(marker.read_text(), "saved state")
        self.assertEqual(json.loads((self.home / "harness.json").read_text()), self.config)
        for name in ("SESSION.md", "PROJECT_ONBOARDING.md", "HOOKS.md", "docs/RECOVERY.md"):
            self.assertEqual((self.home / name).read_text(), (ROOT / name).read_text())
        self.invoke("--demo", entry=self.home / "scripts/run.sh")

    def test_piped_installer_only_fetches_distribution(self):
        archive = self.base / "source.tar.gz"
        with tarfile.open(archive, "w:gz") as bundle:
            for path in [*ROOT.glob("*.md"), *(ROOT / name for name in
                         ("agents", "scripts", "adapters", "harness", "docs", "examples"))]:
                bundle.add(path, arcname="harness-main/" + path.name)
        shims = self.base / "shims"
        shims.mkdir()
        shutil.copyfile(ROOT / "tests/fake_curl.py", shims / "curl")
        (shims / "curl").chmod(0o755)
        env = dict(self.env, PATH=str(shims) + os.pathsep + os.environ["PATH"], FAKE_ARCHIVE=str(archive))
        result = subprocess.run(["bash", "-s"], input=(ROOT / "install.sh").read_text(),
                                cwd=self.project, env=env, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        guidance = self.project / "AGENTS.md"
        self.assertIn(f"\x60{self.home}/SESSION.md\x60", guidance.read_text())
        guidance.unlink()
        self.invoke("--demo", entry=self.home / "scripts/run.sh")
        self.assertEqual(list(self.project.iterdir()), [])

    def test_concurrency_obeys_cost_and_token_limits(self):
        (self.project / "proof").write_text("ok")
        self.config["runtimes"] = {"local": {"type": "fake"}}
        self.config["models"][0].update(input_price=1, output_price=1)
        tasks = [dict(self.task, id=k, parallel=True, resources=[k]) for k in ("a", "b")]
        for limits, expected in (({}, [["a", "b"]]), ({"parallel_tokens": 1400}, [["a"], ["b"]]),
                                 ({"parallel_cost": .0012}, [["a"], ["b"]])):
            with self.subTest(limits=limits):
                settings = dict(self.config, **limits)
                (self.home / "harness.json").write_text(json.dumps(settings))
                self.plan.write_text(json.dumps({"goal": self.goal, "tasks": tasks}))
                result = json.loads(self.invoke("--plan", self.plan, "--workers", "2"))
                self.assertGreater(result["usage"]["a"]["input_tokens"], 0)
                self.assertTrue(result["usage"]["b"]["cost_estimated"])
                run = self.home / "runs" / result["id"]
                trace = map(json.loads, (run / "events.jsonl").read_text().splitlines())
                self.assertEqual([e["tasks"] for e in trace if e["kind"] == "batch"], expected)
                state = json.loads((run / "state.json").read_text())
                self.assertTrue(all(t["attempts"] == 1 for t in state["tasks"].values()))

    def test_hard_stop_recovers_consumed_attempt(self):
        (self.project / "proof").write_text("ok")
        marker = self.base / "worker.txt"
        self.configure(f"""import json,sys,time,pathlib
request=json.load(sys.stdin)
marker=pathlib.Path({str(marker)!r})
if request['attempt']==1:
    marker.write_text('started')
    time.sleep(0.6)
    marker.write_text('finished')
else:
    assert request['attempt']==2
    assert any(a['kind']=='handoff' for a in request['context']['sections']['artifacts'])
print(json.dumps({{"status":"ok","summary":"Ready","output":{{}}}}))""")
        with subprocess.Popen([self.entry, "--plan", self.plan], env=self.env, cwd=self.project,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as process:
            deadline = time.monotonic() + 6
            while not marker.exists() and process.poll() is None and time.monotonic() < deadline:
                time.sleep(.01)
            process.kill()
            process.wait(timeout=2)
            self.assertTrue(marker.exists())
        self.assertEqual(self.state()["tasks"]["work"]["status"], "RUNNING")
        # An uncatchable stop can leave an external process alive. Reconcile first.
        deadline = time.monotonic() + 3
        while marker.read_text() != "finished" and time.monotonic() < deadline:
            time.sleep(.02)
        self.assertEqual(marker.read_text(), "finished")
        self.invoke("--resume", self.run_folder())
        self.assertEqual(self.state()["tasks"]["work"]["attempts"], 2)
        self.assertEqual(len(self.state()["agents"]), 2)

    def test_invalid_contracts_do_not_execute(self):
        self.configure()
        self.plan.write_text('{"goal": "one", "goal": "two", "tasks": []}')
        self.invoke("--plan", self.plan, code=1)
        self.invoke("--project", self.base, "--check", json.dumps(CHECK), self.goal, code=1)
        self.invoke("authorization='n0t-r3al" + "S3nsitive'", "--check", json.dumps(CHECK), code=1)
        self.assertFalse((self.home / "runs").exists())

    def test_answer_is_scoped_to_a_single_blocked_task(self):
        (self.project / "proof").write_text("ok")
        self.configure("""import json,sys
task=json.load(sys.stdin)['context']['sections']['task']
answer=task.get('answer')
if answer:
    assert answer == task['id']
print(json.dumps({'status':'ok' if answer else 'blocked', 'summary':'Need task id', 'output':{}}))""")
        tasks = [dict(self.task, id=k, parallel=True, resources=[k]) for k in ("a", "b")]
        self.plan.write_text(json.dumps({"goal": self.goal, "tasks": tasks}))
        first = json.loads(self.invoke("--plan", self.plan, "--workers", "2", code=2))
        self.assertEqual(len(first["pending"]), 2)
        run = self.run_folder()
        self.invoke("--resume", run, "--answer", "b", code=1)
        self.invoke("--resume", run, "--answer", "b", "--task", "b", code=2)
        self.assertEqual(self.state()["tasks"]["b"]["answer"], "b")
        self.assertNotIn("answer", self.state()["tasks"]["a"])
        self.invoke("--resume", run, "--answer", "a", "--task", "a")
        self.assertEqual(self.state()["status"], "SUCCEEDED")

    def test_long_chain_checks_every_step_and_retires_all_agents(self):
        (self.project / "proof").write_text("ok")
        self.config["runtimes"] = {"offline": {"type": "fake"}}
        self.configure()
        items = [f"- [ ] Inspect proof {i}" for i in range(32)]
        self.invoke("--check", json.dumps(["test", "-s", "proof"]), "Check all\n" + "\n".join(items))
        state = self.state()
        self.assertEqual(len(state["agents"]), len(items))
        self.assertTrue(all(a["status"] == "RETIRED" for a in state["agents"].values()))
        self.assertTrue(all(t["verification"] == "VERIFIED" for t in state["tasks"].values()))
        self.assertEqual(len([a for a in state["artifacts"] if a["kind"] == "test_evidence"]), len(items))
