"""The delivered tree must pass on its own, without anything ignored in the worktree."""
import json
import os
import signal
import subprocess
import time

from tests.gitproject import ENTRY, GitProject, gate, python, tool
from tests.test_native import CLAUDE, EDIT, STUB

FIX = tool("write", path="app.py", content="value = 2\n")
SETUP = python("import os;os.makedirs('deps',exist_ok=True);open('deps/lib','w').write('1')")
CHECK = "assert open('app.py').read() == 'value = 2\\n';"


class CleanVerificationTests(GitProject):
    def setUp(self):
        super().setUp()
        (self.project / ".gitignore").write_text("deps/\n")
        self.commit(app_py="value = 1\n")

    def make(self, program, key="work", **options):
        return {"id": key, "objective": key, "tools": ["write"], "paths": ["app.py"],
                "gates": [gate(program, key)], **options}

    def native(self, *actions):
        stub = self.base / "bin/claude"
        stub.parent.mkdir()
        stub.write_text(STUB)
        stub.chmod(0o755)
        (stub.parent / "actions.json").write_text(json.dumps([a + CLAUDE for a in actions]))
        path = self.home / "harness.json"
        path.write_text(json.dumps(dict(json.loads(path.read_text()),
                                        runtimes={"agent": {"type": "claude", "executable": str(stub)}})))

    def assert_no_leftovers(self):
        self.assertEqual([p.name for p in (self.home / "worktrees").iterdir()], [self.run_folder.name])
        self.assertEqual(self.git("worktree", "list", "--porcelain").count("worktree "), 2)
        self.assertFalse(list(self.run_folder.glob("*-index*")))

    def test_edited_dependency_fails_even_without_a_delivered_change(self):
        cheat = "pathlib.Path('deps/lib').write_text('2')\n"
        for actions in ([cheat], [EDIT + cheat]):
            with self.subTest(actions):
                self.setUp()
                self.native(*actions)
                task = self.make("assert open('deps/lib').read() == '2', 'library is old'", tools=[],
                                 max_attempts=1)
                result = self.cli("--plan", self.plan(task, setup=[SETUP]), code=1)
                self.assertEqual(result["status"], "FAILED")
                self.assertFalse(self.events("delivery_approval_required"))
                self.assertIn("clean checkout", self.state()["tasks"]["work"]["reason"])
                evidence = [a["content"] for a in self.state()["artifacts"] if a["kind"] == "test_evidence"]
                self.assertEqual([e["status"] for e in evidence], ["VERIFIED", "FAILED"])
                self.assert_no_leftovers()

    def test_clean_failure_is_fed_back_and_repaired(self):
        self.native("pathlib.Path('deps/lib').write_text('2')\n",
                    "pathlib.Path('deps/lib').write_text('1')\n" + EDIT)
        program = ("ok = open('deps/lib').read() == '2' or open('app.py').read() == 'value = 2\\n'\n"
                   "assert ok, 'needs the edit'")
        blocked = self.cli("--plan", self.plan(self.make(program, tools=[]), setup=[SETUP]), code=2)
        calls = [json.loads(line) for line in (self.base / "bin/calls.jsonl").read_text().splitlines()]
        self.assertEqual(len(calls), 2)
        self.assertIn("clean checkout", calls[1]["prompt"])
        self.assertIn("needs the edit", calls[1]["prompt"])
        self.assertEqual(self.approve(blocked)["status"], "SUCCEEDED")

    def test_every_gate_runs_after_setup_in_a_fresh_checkout_of_the_final_tree(self):
        log = self.base / "log.txt"
        program = CHECK + (f"import os;open({str(log)!r},'a').write(os.getcwd() + ' ' + open('deps/lib').read() + "
                           "' ' + str(os.path.exists('deps/made')) + chr(10));open('deps/made','w');open('r.xml','w')")
        tasks = [self.make(program, "a"), self.make(program + ";1", "b", depends=["a"])]
        blocked = self.cli("--plan", self.plan(*tasks, setup=[SETUP], replies={"a": [[FIX]]}), code=2)
        clean = [line for line in log.read_text().splitlines() if ".final " in line]
        self.assertEqual([line.split(" ", 1)[1] for line in clean], ["1 False", "1 True"])
        self.assert_no_leftovers()
        pending, = blocked["pending"]
        state = self.state()
        self.assertEqual(state["clean"]["tree"], pending["tree"])
        self.assertEqual(sorted(state["clean"]["evidence"]), ["a", "b"])
        before = log.read_text()
        done = self.approve(blocked)
        self.assertEqual(log.read_text(), before)  # The same tree needs no second run.
        self.assertEqual(self.git("rev-parse", done["delivery"]["branch"] + "^{tree}"), pending["tree"])

    def test_changed_worktree_is_verified_again(self):
        blocked = self.cli("--plan", self.plan(self.make(CHECK.replace("== ", "!= 'value = 1\\n' or ")),
                                               replies={"work": [[FIX]]}), code=2)
        first = self.state()["clean"]
        (self.tree() / "app.py").write_text("value = 3\n")
        again = self.approve(blocked, code=2)
        self.assertNotEqual(self.state()["clean"], first)
        self.assertEqual(self.state()["clean"]["tree"], again["pending"][0]["tree"])

    def test_failing_setup_blocks_without_an_attempt(self):
        flag = self.base / "offline"
        setup = python(f"import os,sys;sys.exit('no registry' if os.path.exists({str(flag)!r}) else 0)")
        # The registry disappears after the first gate that sees the edit.
        program = CHECK + f"import os;open({str(flag)!r},'w')"
        result = self.cli("--plan", self.plan(self.make(program), setup=[setup], replies={"work": [[FIX]]}), code=2)
        self.assertIn("no registry", result["blocked"])
        self.assertIn("clean checkout", result["blocked"])
        self.assertEqual(self.state()["tasks"]["work"]["attempts"], 1)
        self.assert_no_leftovers()
        flag.unlink()
        self.assertEqual(self.approve(self.cli("--resume", self.run_folder, code=2))["status"], "SUCCEEDED")

    def test_leftovers_of_a_killed_verification_are_removed(self):
        marker = self.base / "marker"
        program = (CHECK + f"import os,time\nif os.getcwd().endswith('.final') and not os.path.exists({str(marker)!r}):\n"
                   f"  os.mkdir('deps/ro');open('deps/ro/x','w');os.chmod('deps/ro',0o500)\n"
                   f"  open({str(marker)!r},'w');time.sleep(1)")
        plan = self.plan(self.make(program), setup=[SETUP], replies={"work": [[FIX]]})
        with subprocess.Popen([ENTRY, "--plan", plan], cwd=self.project, env=self.env,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as process:
            deadline = time.monotonic() + 20
            while not marker.exists() and time.monotonic() < deadline:
                time.sleep(.02)
            process.send_signal(signal.SIGKILL)
        self.assertTrue(self.tree().with_name(self.run_folder.name + ".final").exists())
        blocked = self.cli("--resume", self.run_folder, code=2)
        self.assertEqual(self.state()["tasks"]["work"]["attempts"], 1)
        self.assert_no_leftovers()
        self.assertEqual(self.approve(blocked)["status"], "SUCCEEDED")

    def test_cancelling_removes_the_checkout(self):
        marker = self.base / "marker"
        program = CHECK + (f"import os,time\nif os.getcwd().endswith('.final'): open({str(marker)!r},'w');time.sleep(20)")
        with subprocess.Popen([ENTRY, "--plan", self.plan(self.make(program), replies={"work": [[FIX]]})],
                              cwd=self.project, env=self.env, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL) as process:
            deadline = time.monotonic() + 20
            while not marker.exists() and time.monotonic() < deadline:
                time.sleep(.02)
            process.send_signal(signal.SIGTERM)
        self.assertEqual(process.returncode, 130)
        self.assertEqual(self.state()["tasks"]["work"]["status"], "SUCCEEDED")
        self.assert_no_leftovers()
