"""Keep published examples executable and concrete adapters out of the core."""
import ast
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

from harness.graph import new_state


ROOT = Path(__file__).resolve().parents[1]


def snippets(document):
    text = (ROOT / document).read_text()
    return [json.loads(s) for s in re.findall(r"```json\n(.*?)\n```", text, re.S)]


class DistributionTests(unittest.TestCase):
    def test_core_import_boundary(self):
        for path in (ROOT / "harness").rglob("*.py"):
            tree = ast.parse(path.read_text())
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    modules = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom) and not node.level:
                    modules = [node.module]
                else:
                    continue
                for module in modules:
                    root = module.split(".")[0]
                    self.assertIn(root, sys.stdlib_module_names | {"harness"}, str(path))

    def test_documented_plans(self):
        config, greeting = snippets("README.md")
        graph, _ = snippets("docs/ORCHESTRATION.md")
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder) / "home"
            home.mkdir()
            project = Path(folder) / "project"
            project.mkdir()
            plan = Path(folder) / "plan.json"

            def execute(spec):
                (home / "harness.json").write_text(json.dumps(config))
                plan.write_text(json.dumps(spec))
                result = subprocess.run([ROOT / "scripts/run.sh", "--plan", plan, "--workers", "2"],
                                        cwd=project, env=dict(os.environ, FACTORY_HOME=str(home)),
                                        text=True, capture_output=True, timeout=15)
                self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
                self.assertEqual(json.loads(result.stdout)["status"], "SUCCEEDED")

            config["runtimes"]["local"]["argv"] = [sys.executable, "-I", str(ROOT / "examples/worker.py")]
            execute(greeting)
            self.assertEqual((project / "greeting.txt").read_text(), "Hello, harness!\n")
            config["runtimes"]["local"] = {"type": "fake"}
            for name in ("README.md", "CONTRIBUTING.md"):
                (project / name).write_text((ROOT / name).read_text())
            execute(graph)

    def test_session_plan(self):
        plan, = snippets("SESSION.md")
        self.assertEqual(plan.keys(), {"goal", "setup", "tasks"})
        state = new_state("run", str(ROOT), plan["goal"], plan["tasks"])
        for task in state["tasks"].values():
            covered = {criterion for gate in task["gates"] for criterion in gate["covers"]}
            self.assertEqual(covered, set(task["acceptance"]))
