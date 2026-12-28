"""Files that gates create or change in a worktree."""
import signal
import subprocess
import time

from tests.gitproject import ENTRY, GitProject, gate, tool

FIX = tool("write", path="app.py", content="value = 2\n")
FIXED = "fixed = open('app.py').read() == 'value = 2\\n'\n"
JUNIT = "import uuid;open('junit.xml','w').write(uuid.uuid4().hex)\n"


class SideEffectTests(GitProject):
    def setUp(self):
        super().setUp()
        self.commit(app_py="value = 1\n", tests__check_py="original\n", data_json="{}\n")

    def make(self, program, **options):
        return {"id": "work", "objective": "work", "tools": ["write"], "paths": ["app.py"],
                "gates": [gate(FIXED + program + "assert fixed", "work")], **options}

    def evidence(self):
        return [a["content"] for a in self.state()["artifacts"] if a["kind"] == "test_evidence"]

    def test_report_that_differs_on_every_run_is_reported_but_never_delivered(self):
        blocked = self.cli("--plan", self.plan(self.make(JUNIT), replies={"work": [[FIX]]}), code=2)
        pending, = blocked["pending"]
        self.assertEqual([f["path"] for f in pending["files"]], ["app.py"])
        self.assertEqual(self.evidence()[-1]["status"], "VERIFIED")
        self.assertEqual(self.evidence()[-1]["created"], ["junit.xml"])
        self.assertFalse((self.tree() / "junit.xml").exists())
        done = self.approve(blocked)
        self.assertEqual(done["status"], "SUCCEEDED")
        self.assertFalse(self.events("stale_evidence"))
        self.assertEqual(self.git("diff", "--name-only", "main", done["delivery"]["branch"]), "app.py")

    def test_report_from_a_failed_attempt_does_not_reach_the_next_one(self):
        wrong = tool("write", path="app.py", content="value = 3\n")
        task = self.make("import os;stale=os.path.exists('junit.xml')\n" + JUNIT + "assert not stale\n")
        self.cli("--plan", self.plan(task, replies={"work": [[wrong], [FIX]]}), code=2)
        self.assertEqual([e["status"] for e in self.evidence() if not e.get("clean")],
                         ["FAILED", "VERIFIED"])

    def test_changed_deleted_or_recreated_tracked_files_are_not_verified(self):
        for change, path in (("open('data.json','a').write('x')\n", "data.json"),
                             ("import os;os.unlink('data.json')\n", "data.json"),
                             ("open('app.py','a').write('#')\n", "app.py")):
            with self.subTest(change):
                self.setUp()
                program = "if fixed:\n  " + change
                result = self.cli("--plan", self.plan(self.make(program), replies={"work": [[FIX]]}), code=2)
                self.assertIn(path, result["pending"][0]["reason"])
                self.assertEqual(self.evidence()[-1]["changed"], [path])
                self.assertEqual(self.evidence()[-1]["status"], "UNVERIFIED")
                self.assertEqual((self.tree() / "data.json").read_text(), "{}\n")
                self.assertEqual((self.tree() / "app.py").read_text(), "value = 2\n")

    def test_new_file_replacing_a_deleted_tracked_file_is_a_change(self):
        # The gate would pass only because it puts back what the task removed.
        program = "import os\nif not os.path.exists('data.json'): open('data.json','w').write('{}')\n"
        ask = {"status": "blocked", "summary": "Remove it", "output": {}}
        self.cli("--plan", self.plan(self.make(program, paths=["app.py", "data.json"]),
                                     replies={"work": [[FIX, ask]]}), code=2)
        (self.tree() / "data.json").unlink()
        self.cli("--resume", self.run_folder, "--answer", "removed", code=2)
        self.assertEqual(self.evidence()[-1]["changed"], ["data.json"])
        self.assertFalse((self.tree() / "data.json").exists())

    def test_new_file_in_a_protected_path_still_fails(self):
        program = "if fixed: open('tests/conftest.py','w').write('pass')\n"
        self.cli("--plan", self.plan(self.make(program, protected_paths=["tests"], max_attempts=1),
                                     replies={"work": [[FIX]]}), code=1)
        self.assertIn("tests/conftest.py", self.state()["tasks"]["work"]["reason"])
        self.assertFalse((self.tree() / "tests/conftest.py").exists())

    def test_nested_repository_left_by_a_gate_is_only_a_new_file(self):
        program = "import subprocess;subprocess.run(['git','init','-q','fixture'],check=True)\n"
        self.cli("--plan", self.plan(self.make(program), replies={"work": [[FIX]]}), code=2)
        self.assertEqual(self.evidence()[-1]["status"], "VERIFIED")
        self.assertEqual(self.evidence()[-1]["created"], ["fixture/"])
        self.assertFalse((self.tree() / "fixture").exists())

    def test_debris_from_a_killed_gate_is_removed_on_resume(self):
        marker = self.base / "marker"
        program = f"if fixed and not __import__('os').path.exists({str(marker)!r}):\n" \
                  "  open('debris','w');open('data.json','w')\n" \
                  f"  open({str(marker)!r},'w');import time;time.sleep(1)\n"
        plan = self.plan(self.make(program), replies={"work": [[FIX], []]})
        with subprocess.Popen([ENTRY, "--plan", plan], cwd=self.project, env=self.env,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as process:
            deadline = time.monotonic() + 20
            while not marker.exists() and time.monotonic() < deadline:
                time.sleep(.02)
            process.send_signal(signal.SIGKILL)
        self.assertTrue((self.tree() / "debris").exists())
        blocked = self.cli("--resume", self.run_folder, code=2)
        self.assertEqual([f["path"] for f in blocked["pending"][0]["files"]], ["app.py"])
        self.assertEqual((self.tree() / "data.json").read_text(), "{}\n")
