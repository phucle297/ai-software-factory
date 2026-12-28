"""Trusted gate environment, preflight and launch failures."""
import json
import sys

from harness.verification import Verifier
from tests.gitproject import GitProject, gate, python, tool

FIX = tool("write", path="app.py", content="value = 2\n")
PASSES = "assert open('app.py').read() == 'value = 2\\n'"


class GateEnvironmentTests(GitProject):
    def setUp(self):
        super().setUp()
        self.commit(app_py="value = 1\n")

    def configure(self, **options):
        path = self.home / "harness.json"
        path.write_text(json.dumps(dict(json.loads(path.read_text()), **options)))

    def make(self, *gates, **options):
        return {"id": "work", "objective": "work", "tools": ["write", "check"], "paths": ["app.py"],
                "gates": list(gates) or [gate(PASSES, "work")], **options}

    def executable(self, name, body, folder="bin"):
        path = self.base / folder / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(f"#!/bin/sh\n{body}\n")
        path.chmod(0o755)
        return path

    def test_configured_names_reach_gates_checks_and_setup_only(self):
        log = self.base / "seen"
        self.executable("probe", f'echo "$1 ${{WANTED-none}} ${{MODE-none}} ${{OTHER-none}} ${{HOME-none}}" >> "{log}"')
        self.env.update(WANTED="inherited", OTHER="hidden")
        self.configure(gate_env={"pass": ["WANTED", "NOT_SET"],
                                 "set": {"PATH": f"{self.base}/bin:/usr/bin:/bin", "MODE": "test"}})
        probe = {"name": "probe", "argv": ["probe", "gate"], "covers": []}
        check = {"status": "tool", "summary": "check", "output": {"name": "check", "args": {"name": "probe"}}}
        self.cli("--plan", self.plan(self.make(probe, gate(PASSES, "work")), setup=[["probe", "setup"]],
                                     replies={"work": [[FIX, check]]}), code=2)
        lines = log.read_text().splitlines()
        self.assertEqual(lines[0], "setup inherited test none none")
        # Setup, preflight, check and verification, then setup and gates in the clean checkout.
        self.assertEqual([line.split()[0] for line in lines], ["setup", "gate", "gate", "gate", "setup", "gate"])
        self.assertEqual({line.split(" ", 1)[1] for line in lines}, {"inherited test none none"})
        self.assertNotIn("WANTED", json.dumps(self.requests("work")))

    def test_default_environment_stays_minimal(self):
        self.env["WANTED"] = "inherited"
        program = "import os;assert not os.environ.keys() & {'WANTED','HOME'}, sorted(os.environ);" + PASSES
        self.cli("--plan", self.plan(self.make(gate(program, "work")), replies={"work": [[FIX]]}), code=2)
        self.assertEqual(self.state()["tasks"]["work"]["status"], "SUCCEEDED")

    def test_invalid_environment_is_refused_before_a_run_exists(self):
        for bad in ([], {"other": []}, {"pass": "HOME"}, {"pass": ["A=b"]}, {"pass": [1]}, {"set": []},
                    {"set": {"A": 1}}, {"set": {"A-B": "x"}}, {"set": {"A": "x\0"}},
                    {"set": {"KEY": "ghp_" + "a1" * 18}}):
            with self.subTest(bad):
                self.configure(gate_env=bad)
                self.cli("--plan", self.plan(self.make()), code=1)
                self.assertFalse((self.home / "runs").exists())

    def test_unusable_gate_blocks_before_any_model_call_and_resumes(self):
        for body, expected in ((None, "could not start"), ("echo tool-missing >&2; exit 127", "tool-missing"),
                               ("exit 126", "126")):
            with self.subTest(expected):
                self.setUp()
                self.configure(gate_env={"set": {"PATH": f"{self.base}/bin:/usr/bin:/bin"}})
                if body:
                    self.executable("runner", body)
                runner = {"name": "runner", "argv": ["runner"], "covers": ["work"]}
                result = self.cli("--plan", self.plan(self.make(runner), replies={"work": [[FIX]]}), code=2)
                self.assertIn("runner", result["blocked"])
                self.assertIn(expected, result["blocked"])
                self.assertIn("gate_env", result["blocked"])
                self.assertFalse((self.log / "work-1.jsonl").exists())
                self.assertEqual(self.state()["tasks"]["work"]["attempts"], 0)
                self.executable("runner", "exit 0")
                self.cli("--resume", self.run_folder, code=2)
                self.assertEqual(self.state()["tasks"]["work"]["status"], "SUCCEEDED")

    def test_preflight_accepts_failing_tests_runs_once_and_restores_the_tree(self):
        log = self.base / "runs"
        program = f"open({str(log)!r},'a').write('x');open('app.py','a').write('#');open('made','w');assert 0"
        ask = {"status": "blocked", "summary": "Which?", "output": {}}
        self.cli("--plan", self.plan(self.make(gate(program, "work")), replies={"work": [[ask]]}), code=2)
        self.assertEqual(log.read_text(), "x")
        self.assertEqual((self.tree() / "app.py").read_text(), "value = 1\n")
        self.assertFalse((self.tree() / "made").exists())
        self.assertEqual(self.git("status", "--porcelain", cwd=self.tree()), "")
        self.cli("--resume", self.run_folder, code=2)
        self.assertEqual(log.read_text(), "x")

    def test_launch_failure_in_verification_blocks_without_another_attempt(self):
        # The command works in the preflight and breaks later, for example during a tool upgrade.
        fixed = self.base / "fixed"
        runner = self.executable("runner", f'grep -q 2 app.py && [ ! -e "{fixed}" ] && exit 127; exit 0')
        task = self.make(gate(PASSES, "work"), {"name": "runner", "argv": [str(runner)], "covers": []})
        result = self.cli("--plan", self.plan(task, replies={"work": [[FIX]]}), code=2)
        self.assertIn("127", result["pending"][0]["reason"])
        state = self.state()["tasks"]["work"]
        self.assertEqual((state["status"], state["attempts"]), ("BLOCKED", 1))
        self.assertFalse(self.events("retry"))
        fixed.touch()
        self.cli("--resume", self.run_folder, "--answer", "fixed", code=2)
        state = self.state()["tasks"]["work"]
        self.assertEqual((state["status"], state["attempts"]), ("SUCCEEDED", 1))
        self.assertEqual(len(self.requests("work")), 2)

    def test_launch_failures_are_classified_without_git_too(self):
        plain = self.base / "plain"
        plain.mkdir()
        for argv in (["/nonexistent/tool"], ["/bin/sh", "-c", "exit 127"], [str(plain)]):
            with self.subTest(argv):
                evidence = Verifier(plain).verify({"acceptance": ["a"], "gates": [
                    {"name": "unit", "argv": argv, "covers": ["a"]}]})
                self.assertEqual(evidence["status"], "UNVERIFIED")
                self.assertIn("unit", evidence["reason"])
        failed = Verifier(plain).verify({"acceptance": ["a"], "gates": [
            {"name": "unit", "argv": [sys.executable, "-c", "raise SystemExit(125)"], "covers": ["a"]}]})
        self.assertEqual(failed["status"], "FAILED")
