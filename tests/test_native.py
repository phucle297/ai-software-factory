"""Claude Code and Codex adapters, run against stub executables. No live CLI is contacted."""
import json
import signal
import subprocess
import sys
import time

from adapters.native import ClaudeRuntime, CodexRuntime
from tests.gitproject import ENTRY, GitProject, gate

# Performs the scripted shell-free actions for each call and records how it was started.
STUB = f"""#!{sys.executable}
import json, os, pathlib, subprocess, sys, time
folder = pathlib.Path(__file__).resolve().parent
calls = folder / 'calls.jsonl'
number = len(calls.read_text().splitlines()) if calls.exists() else 0
with calls.open('a') as log:
    log.write(json.dumps(dict(argv=sys.argv[1:], env=dict(os.environ), cwd=os.getcwd(),
                              prompt=sys.stdin.read(), start=time.time())) + chr(10))
script = json.loads((folder / 'actions.json').read_text())
exec(script[min(number, len(script) - 1)])
with (folder / 'ends').open('a') as log: log.write(str(time.time()) + chr(10))
"""
CLAUDE = """
print(json.dumps(dict(type='result', subtype='success', is_error=False, result='Edited the file',
    session_id='s', total_cost_usd=0.25, usage=dict(input_tokens=10, cache_creation_input_tokens=5,
    cache_read_input_tokens=100, output_tokens=7))))
"""
CODEX = """
for event in (dict(type='thread.started', thread_id='t'), dict(type='turn.started'),
              dict(type='error', message='reconnecting'),
              dict(type='item.completed', item=dict(id='1', type='agent_message', text='Working')),
              dict(type='item.completed', item=dict(id='2', type='agent_message', text='Edited the file')),
              dict(type='turn.completed', usage=dict(input_tokens=115, cached_input_tokens=100, output_tokens=7))):
    print(json.dumps(event))
"""
EDIT = "pathlib.Path('app.py').write_text('value = 2\\n')\n"
CHECK = "print('need two');assert open('app.py').read() == 'value = 2\\n'"


class NativeProject(GitProject):
    kind, reply = "claude", CLAUDE

    def setUp(self):
        super().setUp()
        self.commit(app_py="value = 1\n", tests__check_py="original\n", keep_py="keep\n")
        self.head = self.git("rev-parse", "HEAD")
        self.bin = self.base / "bin"
        self.bin.mkdir()
        self.cli_path = self.bin / self.kind
        self.cli_path.write_text(STUB)
        self.cli_path.chmod(0o755)
        self.env.update(ANTHROPIC_API_KEY="claude-key-sentinel", CODEX_API_KEY="codex-key-sentinel",
                        UNRELATED_TOKEN="unrelated-sentinel", UNRELATED="plain")
        self.configure()
        self.task = self.make("work")

    def configure(self, **options):
        path = self.home / "harness.json"
        config = json.loads(path.read_text())
        config["runtimes"] = {"agent": {"type": self.kind, "executable": str(self.cli_path), **options}}
        path.write_text(json.dumps(config))

    def make(self, key, **options):
        return {"id": key, "objective": key, "paths": ["app.py", "tests"], "protected_paths": ["tests"],
                "gates": [gate(CHECK, key)], "max_attempts": 2, **options}

    def script(self, *actions):
        (self.bin / "actions.json").write_text(json.dumps([a + self.reply for a in actions]))

    def calls(self):
        return [json.loads(line) for line in (self.bin / "calls.jsonl").read_text().splitlines()]


class NativeTests(NativeProject):
    def test_edits_worktree_with_safe_flags_and_minimal_environment(self):
        self.script(EDIT)
        blocked = self.cli("--plan", self.plan(self.task), code=2)
        call, = self.calls()
        self.assertEqual(call["cwd"], str(self.tree()))
        self.assertFalse([arg for arg in call["argv"] if "dangerous" in arg or "bypass" in arg])
        key = {"claude": "ANTHROPIC_API_KEY", "codex": "CODEX_API_KEY"}[self.kind]
        self.assertIn(key, call["env"])
        extra = {"HOME", "USER", "PATH", "LANG", "PYTHONDONTWRITEBYTECODE", "LC_CTYPE", key,
                 "__CF_USER_TEXT_ENCODING"}  # macOS adds this one to every process.
        self.assertLessEqual(call["env"].keys(), extra)
        for text in ('"protected_paths"', "Do not commit", "work"):
            self.assertIn(text, call["prompt"])
        saved = "".join(p.read_text() for p in self.run_folder.iterdir() if p.suffix in (".json", ".jsonl"))
        for secret in ("claude-key-sentinel", "codex-key-sentinel"):
            self.assertNotIn(secret, saved + self.stderr)
        usage = blocked["usage"]["work"]
        self.assertEqual((usage["input_tokens"], usage["output_tokens"]), (115, 7))
        self.assertEqual(self.state()["tasks"]["work"]["summary"], "Edited the file")
        self.assertEqual(self.approve(blocked)["status"], "SUCCEEDED")
        self.assertEqual((self.project / "app.py").read_text(), "value = 1\n")

    def test_gate_failure_reaches_the_next_invocation(self):
        self.script("pathlib.Path('app.py').write_text('value = 3\\n')\n", EDIT)
        self.cli("--plan", self.plan(self.task), code=2)
        first, second = self.calls()
        self.assertNotIn("need two", first["prompt"])
        self.assertIn("need two", second["prompt"])

    def test_violations_restore_the_state_before_the_invocation(self):
        cheats = ["pathlib.Path('tests/check.py').write_text('pass')\n",
                  "pathlib.Path('stray').write_text('x'); pathlib.Path('keep.py').unlink()\n",
                  "pathlib.Path('.env').write_text('x')\n",
                  "pathlib.Path('app.py').unlink(); os.mkdir('app.py'); pathlib.Path('app.py/x\\ny').touch();"
                  "os.symlink('/etc', 'tests/link')\n",
                  "subprocess.run(['git', 'init', '-q', 'nested'], check=True)\n",
                  "subprocess.run(['git', '-c', 'user.name=a', '-c', 'user.email=a@example.invalid', "
                  "'commit', '-qam', 'mine'], check=True)\n",
                  "subprocess.run(['git', 'checkout', '-q', '--detach'], check=True)\n",
                  "os.unlink('.git')\n"]
        for cheat in cheats:
            with self.subTest(cheat):
                self.setUp()
                self.script(EDIT.replace("2", "3"), EDIT + cheat, EDIT)
                blocked = self.cli("--plan", self.plan(dict(self.task, max_attempts=3)), code=2)
                reasons = [e["reason"] for e in self.events("retry")]
                self.assertEqual(len(self.calls()), 3)
                self.assertIn("were undone", reasons[1])
                self.assertIn("were undone", self.calls()[2]["prompt"])
                self.assertEqual([f["path"] for f in blocked["pending"][0]["files"]], ["app.py"])
                self.assertEqual((self.tree() / "keep.py").read_text(), "keep\n")
                self.assertFalse((self.tree() / "nested").exists())
                self.assertEqual(self.approve(blocked)["status"], "SUCCEEDED")
                self.assertEqual(self.git("status", "--porcelain", cwd=self.tree()), "")

    def test_restored_state_keeps_earlier_valid_edits(self):
        self.script("pathlib.Path('app.py').write_text('value = 3\\n')\n", "os.unlink('app.py');os.unlink('keep.py')\n")
        self.cli("--plan", self.plan(self.task), code=1)
        self.assertEqual((self.tree() / "app.py").read_text(), "value = 3\n")
        self.assertEqual((self.tree() / "keep.py").read_text(), "keep\n")

    def test_read_only_roles_and_grants_cannot_change_files(self):
        for options in ({"requires": ["review"]}, {"tools": ["read"]}):
            with self.subTest(options):
                self.setUp()
                self.script(EDIT)
                self.cli("--plan", self.plan(self.make("work", max_attempts=1, **options)), code=1)
                self.assertIn("read-only", self.state()["tasks"]["work"]["reason"])
                self.assertEqual((self.tree() / "app.py").read_text(), "value = 1\n")

    def test_failures_are_reported_without_credentials(self):
        key = {"claude": "ANTHROPIC_API_KEY", "codex": "CODEX_API_KEY"}[self.kind]
        self.script(f"sys.stderr.write('login expired ' + os.environ['{key}']);sys.exit(3)\n")
        self.cli("--plan", self.plan(dict(self.task, max_attempts=1)), code=1)
        reason = self.state()["tasks"]["work"]["reason"]
        self.assertIn("status 3", reason)
        self.assertIn("login expired", reason)
        self.assertNotIn("sentinel", reason)

    def test_unsafe_mode_needs_operator_configuration(self):
        self.configure(bypass_permissions=True)
        self.script(EDIT)
        self.cli("--plan", self.plan(self.task), code=2)
        self.assertTrue([arg for arg in self.calls()[0]["argv"] if arg.startswith("--dangerously")])

    def test_never_runs_beside_another_task(self):
        write = "import time\n" + EDIT + "time.sleep(.3)\n"
        tasks = [self.make(k, parallel=True, resources=[k], paths=["app.py"] if k == "a" else [k],
                           gates=[gate("pass", k)]) for k in "abc"]
        self.script(write, "", "")
        self.cli("--plan", self.plan(*tasks), "--workers", 3, code=2)
        self.assertEqual([len(e["tasks"]) for e in self.events("batch")], [1, 1, 1])

    def test_interrupted_invocation_is_inspected_on_resume(self):
        marker = self.base / "marker"
        self.script(f"os.unlink('keep.py');pathlib.Path({str(marker)!r}).touch();time.sleep(1.5)\n", EDIT)
        with subprocess.Popen([ENTRY, "--plan", self.plan(self.task)], cwd=self.project, env=self.env,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as process:
            deadline = time.monotonic() + 20
            while not marker.exists() and time.monotonic() < deadline:
                time.sleep(.02)
            process.send_signal(signal.SIGKILL)
        while not (self.bin / "ends").exists() and time.monotonic() < deadline:
            time.sleep(.05)  # The orphaned child finishes on its own.
        self.cli("--resume", self.run_folder, code=2)
        self.assertEqual((self.tree() / "keep.py").read_text(), "keep\n")
        self.assertEqual(self.state()["tasks"]["work"]["attempts"], 2)

    def test_requires_a_git_project(self):
        self.script(EDIT)
        plain = self.base / "plain"
        plain.mkdir()
        self.cli("--plan", self.plan(self.task), "--project", plain, code=1)
        self.assertIn("git project", self.stderr)


class CodexTests(NativeTests):
    kind, reply = "codex", CODEX

    def test_command_line(self):
        runtime = CodexRuntime(executable=str(self.cli_path), cwd=self.project)
        self.assertEqual(runtime.command("gpt"), [
            str(self.cli_path), "exec", "--json", "--ephemeral", "--color", "never", "--cd", str(self.project),
            "--sandbox", "workspace-write", "--model", "gpt", "-"])

    def test_failed_turn_fails_the_attempt(self):
        self.reply = "\nprint(json.dumps(dict(type='turn.failed', error=dict(message='usage limit'))))"
        self.script("")
        self.cli("--plan", self.plan(dict(self.task, max_attempts=1)), code=1)
        self.assertIn("usage limit", self.state()["tasks"]["work"]["reason"])


class ClaudeTests(GitProject):
    def test_command_line_and_validation(self):
        runtime = ClaudeRuntime(executable=sys.executable, cwd=self.project)
        self.assertEqual(runtime.command("opus"), [
            sys.executable, "-p", "--output-format", "json", "--no-session-persistence", "--strict-mcp-config",
            "--restricted", "--permission-mode", "acceptEdits", "--permission-prompts", "none",
            "--model", "opus"])
        for options in ({"executable": "claude"}, {"executable": sys.executable, "env": ["A=b"]},
                        {"executable": sys.executable, "env": "HOME"},
                        {"executable": sys.executable, "bypass_permissions": "yes"}):
            with self.subTest(options), self.assertRaises(ValueError):
                ClaudeRuntime(cwd=self.project, **options)
        self.assertFalse(ClaudeRuntime(executable="/nonexistent/claude", cwd=self.project).health())

    def test_error_result_is_not_an_answer(self):
        stub = self.base / "claude"
        stub.write_text(f"#!{sys.executable}\nprint('" + json.dumps(
            {"type": "result", "subtype": "success", "is_error": True, "result": "Please run /login"}) + "')")
        stub.chmod(0o755)
        runtime = ClaudeRuntime(executable=str(stub), cwd=self.project)
        request = {"task_id": "t", "agent_id": "a", "attempt": 1, "model": {"id": "m"},
                   "context": {"sections": {}}}
        with self.assertRaisesRegex(ValueError, "run /login"):
            runtime.invoke(request, timeout=10, cancel=None, emit=None)
