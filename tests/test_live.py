"""Opt-in smoke tests that call a real coding agent and cost money. Skipped by default.

    AISF_LIVE_CLAUDE=claude-haiku-5-5 python3 -m unittest tests.test_live -v
    AISF_LIVE_CODEX=MODEL_ID python3 -m unittest tests.test_live -v

The value is the model id to use. The CLI must be on PATH and signed in.
"""
import json
import os
import shutil
import sys
import unittest

from adapters.native import ClaudeRuntime, CodexRuntime
from tests.gitproject import GitProject

GOAL = "total(prices) returns the sum of all prices"
OBJECTIVE = "Run the unit check to see why it fails, fix shop.py, then run the check again. " + GOAL


class LiveTests(GitProject):
    timeout = 600

    def smoke(self, kind, runtime):
        model = os.environ.get(f"AISF_LIVE_{kind.upper()}")
        if not model:
            self.skipTest(f"set AISF_LIVE_{kind.upper()} to a model id to call the real {runtime.name}")
        executable = shutil.which(kind)
        self.assertIsNotNone(executable, f"{kind} is not on PATH")
        # The fixture isolates HOME. The agent needs the real login.
        self.env.update({name: os.environ[name] for name in runtime.auth if name in os.environ})
        (self.home / "harness.json").write_text(json.dumps({
            "runtimes": {kind: {"type": kind, "executable": os.path.abspath(executable)}},
            "models": [{"id": model, "provider": kind, "runtimes": [kind], "context_window": 128000,
                        "features": ["structured", "tools"]}]}))
        base = self.commit(shop_py="def total(prices):\n    return sum(prices[1:])\n")
        program = "import shop; r = shop.total([1, 2, 3]); assert r == 6, f'total([1, 2, 3]) must be 6, got {r}'"
        task = {"id": "fix", "objective": OBJECTIVE, "acceptance": [GOAL], "paths": ["shop.py"],
                "max_attempts": 2, "timeout": self.timeout // 2,
                "gates": [{"name": "unit", "argv": [sys.executable, "-B", "-c", program], "covers": [GOAL]}]}
        blocked = self.cli("--plan", self.plan(task), code=2)
        usage = blocked["usage"]["fix"]
        cost = "not reported by the CLI" if usage["cost"] is None else f"${usage['cost']:.4f}"
        checks = [event["status"] for event in self.events("native_check")]
        print(f"\n{runtime.name} {model}: cost {cost}, {usage['input_tokens']} input and "
              f"{usage['output_tokens']} output tokens, checks {checks}", file=sys.stderr)
        self.assertIn("passed", checks, "the agent never used the check tool")
        done = self.approve(blocked)
        self.assertEqual(done["status"], "SUCCEEDED")
        self.assertEqual(self.git("diff", "--name-only", base, done["delivery"]["branch"]), "shop.py")
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_claude_code(self):
        self.smoke("claude", ClaudeRuntime)

    def test_codex(self):
        self.smoke("codex", CodexRuntime)
