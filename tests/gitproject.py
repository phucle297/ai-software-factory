"""Shared fixture: a committed git project driven through the real CLI by a scripted worker."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
ENTRY = ROOT / "scripts/run.sh"
# Replays replies[task][attempt - 1] in order and saves every request it receives.
WORKER = """import json,pathlib,sys
folder = pathlib.Path(sys.argv[1])
request = json.load(sys.stdin)
script = json.loads((folder / 'script.json').read_text())
log = folder / f"{request['task_id']}-{request['attempt']}.jsonl"
with log.open('a') as f: f.write(json.dumps(request) + chr(10))
step = len(log.read_text().splitlines()) - 1
replies = script.get(request['task_id'], [])
replies = replies[min(request['attempt'], len(replies)) - 1] if replies else []
done = {'status': 'ok', 'summary': 'done', 'output': {}}
print(json.dumps(replies[step] if step < len(replies) else done))
"""


def tool(name, /, **args):
    return {"status": "tool", "summary": name, "output": {"name": name, "args": args}}


def python(program):
    return [sys.executable, "-I", "-c", program]


def gate(program, covers, name="unit"):
    return {"name": name, "argv": python(program), "covers": [covers]}


class GitProject(unittest.TestCase):
    timeout = 60  # Seconds for one CLI call.

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.base = Path(folder.name).resolve()
        self.project = self.base / "project"
        self.home = self.base / "home"
        self.log = self.base / "log"
        for path in (self.project, self.home, self.log, self.base / "user"):
            path.mkdir()
        self.env = dict(os.environ, FACTORY_HOME=str(self.home), HOME=str(self.base / "user"))
        for key in [k for k in self.env if k.startswith("GIT_") or k == "XDG_CONFIG_HOME"]:
            del self.env[key]
        (self.home / "harness.json").write_text(json.dumps({
            "runtimes": {"worker": {"argv": [sys.executable, "-I", "-c", WORKER, str(self.log)]}},
            "models": [{"id": "one", "provider": "offline", "context_window": 65536,
                        "features": ["structured", "tools"]}]}))
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Dev")
        self.git("config", "user.email", "dev@example.invalid")

    def git(self, *args, cwd=None, code=0):
        result = subprocess.run(["git", *args], cwd=cwd or self.project, env=self.env,
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, code, result.stderr)
        return result.stdout.strip()

    def commit(self, **files):
        for name, content in files.items():
            path = self.project / name.replace("__", "/").replace("_py", ".py").replace("_json", ".json")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "base")
        return self.git("rev-parse", "HEAD")

    def plan(self, *tasks, replies=None, **extra):
        path = self.base / "plan.json"
        path.write_text(json.dumps({"goal": "Fix it", "tasks": list(tasks), **extra}))
        (self.log / "script.json").write_text(json.dumps(replies or {}))
        return path

    def cli(self, *args, code=0):
        result = subprocess.run([ENTRY, *map(str, args)], cwd=self.project, env=self.env,
                                capture_output=True, text=True, timeout=self.timeout)
        self.stderr = result.stderr
        self.assertEqual(result.returncode, code, result.stderr + result.stdout)
        return json.loads(result.stdout) if result.stdout else None

    @property
    def run_folder(self):
        run, = (self.home / "runs").iterdir()
        return run

    def state(self):
        return json.loads((self.run_folder / "state.json").read_text())

    def save(self, state):
        (self.run_folder / "state.json").write_text(json.dumps(state))

    def tree(self):
        return Path(self.state()["worktree"]["path"])

    def requests(self, task, attempt=1):
        return [json.loads(line) for line in (self.log / f"{task}-{attempt}.jsonl").read_text().splitlines()]

    def events(self, kind):
        lines = (self.run_folder / "events.jsonl").read_text().splitlines()
        return [e for e in map(json.loads, lines) if e["kind"] == kind]

    def approve(self, report, code=0):
        pending, = report["pending"]
        return self.cli("--resume", self.run_folder, "--approve", pending["approval_id"], code=code)
