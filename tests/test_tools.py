"""Repository tools keep the scope, link and secret rules of read and write."""
import json
import os
import time
from unittest.mock import patch

from harness.ports import ApprovalRequired, ToolError
from harness.security import Tools
from harness.verification import Verifier
from harness.workspace import Git
from scripts.factory import definitions
from tests.gitproject import GitProject, gate, tool


class BrokerTests(GitProject):
    def setUp(self):
        super().setUp()
        (self.project / ".gitignore").write_text("ignored/\n")
        self.commit(src__app_py="def one():\n    return 1\n\ndef two():\n    return 2\n", other_py="one\n")
        (self.project / "src/new.txt").write_text("one more\n")
        (self.project / "ignored").mkdir()
        (self.project / "ignored/one.txt").write_text("one\n")
        self.outside = self.base / "outside"
        self.outside.mkdir()
        (self.outside / "one.txt").write_text("one outside\n")
        (self.project / "src/link").symlink_to(self.outside)
        (self.project / "src/file-link").symlink_to(self.outside / "one.txt")
        os.link(self.outside / "one.txt", self.project / "src/hard")
        (self.project / "src/.env").write_text("one\n")
        self.role = {"tools": ["read", "write", "edit", "list", "grep", "check"]}
        self.task = {**self.role, "paths": ["src"]}
        self.tools = Tools(self.project, isolated=lambda _: False, git=Git(self.project))

    def call(self, name, tools=None, /, **args):
        return (tools or self.tools).execute(self.task, self.role, {"name": name, "args": args})

    def backends(self):
        return ("git", self.tools), ("walk", Tools(self.project))

    def test_list_is_scoped_bounded_and_respects_gitignore(self):
        for name, tools in self.backends():
            with self.subTest(name):
                listed = self.call("list", tools)
                self.assertEqual(listed, {"files": ["src/app.py", "src/new.txt"], "truncated": False})
                self.assertEqual(self.call("list", tools, path="src/app.py")["files"], ["src/app.py"])
                page = self.call("list", tools, limit=1)
                self.assertEqual(page, {"files": ["src/app.py"], "truncated": True})
                self.assertEqual(self.call("list", tools, limit=1, offset=1)["files"], ["src/new.txt"])
                self.assertEqual(self.call("list", tools, path="src/link")["files"], [])
                for path in ("other.py", "src/../other.py", "/etc", "src/.git", ""):
                    with self.assertRaises(ValueError):
                        self.call("list", tools, path=path)
        self.task["paths"] = ["."]
        self.assertEqual(self.call("list")["files"], [".gitignore", "other.py", "src/app.py", "src/new.txt"])
        for i in range(1500):
            (self.project / f"src/f{i:04}").touch()
        self.assertEqual(len(self.call("list")["files"]), 1000)

    def test_grep_returns_locations_within_scope(self):
        for name, tools in self.backends():
            with self.subTest(name):
                found = self.call("grep", tools, pattern="^def (one|two)|one more")
                self.assertEqual([(m["path"], m["line"]) for m in found["matches"]],
                                 [("src/app.py", 1), ("src/app.py", 4), ("src/new.txt", 1)])
                self.assertEqual(found["matches"][0]["text"], "def one():")
                self.assertEqual(self.call("grep", tools, pattern="one()", literal=True)["matches"][0]["line"], 1)
                limited = self.call("grep", tools, pattern="return", limit=1)
                self.assertEqual((len(limited["matches"]), limited["truncated"]), (1, True))
        with self.assertRaisesRegex(ToolError, "invalid pattern"):
            self.call("grep", pattern="(")
        for args in ({"pattern": ""}, {"pattern": "x", "limit": 0}, {"pattern": "x" * 2000}, {}):
            with self.assertRaises(ToolError):
                self.call("grep", **args)
        with self.assertRaises(ValueError):
            self.call("grep", pattern="x", path="other.py")

    def test_grep_stops_slow_patterns_and_omits_files_with_secrets(self):
        (self.project / "src/slow").write_text("a" * 40 + "!\n")
        start = time.monotonic()
        with patch("harness.security.GREP_SECONDS", 1), self.assertRaisesRegex(ToolError, "timed out"):
            self.call("grep", pattern="^(a+)+$")
        self.assertLess(time.monotonic() - start, 5)
        (self.project / "src/slow").unlink()
        (self.project / "src/creds").write_text("needle\nghp_" + "a1" * 15 + "\n")
        found = self.call("grep", pattern="needle")
        self.assertEqual((found["matches"], found["skipped"]), ([], 1))
        self.assertNotIn("ghp_", json.dumps(self.call("grep", pattern=".")))

    def test_edit_replaces_one_exact_match(self):
        target = self.project / "src/app.py"
        target.chmod(0o755)
        self.assertEqual(self.call("edit", path="src/app.py", old="return 1", new="return 10")["replaced"], 1)
        self.assertIn("return 10\n", target.read_text())
        self.assertEqual(target.stat().st_mode & 0o777, 0o755)
        before = target.read_bytes()
        for old, message in (("missing", "not found"), ("def ", "2 matches|not unique"), ("", "invalid")):
            with self.subTest(old), self.assertRaisesRegex(ToolError, message):
                self.call("edit", path="src/app.py", old=old, new="x")
        (self.project / "src/aaa").write_text("aaa")
        with self.assertRaisesRegex(ToolError, "not unique"):  # Overlapping matches are ambiguous.
            self.call("edit", path="src/aaa", old="aa", new="b")
        crlf = self.project / "src/crlf"
        crlf.write_bytes(b"one\r\ntwo\r\n")
        self.call("edit", path="src/crlf", old="two", new="three")
        self.assertEqual(crlf.read_bytes(), b"one\r\nthree\r\n")
        for path in ("src/file-link", "src/link/one.txt", "src/hard", "other.py", "src/.env"):
            with self.subTest(path), self.assertRaises(ValueError):
                self.call("edit", path=path, old="one", new="x")
        self.task["protected_paths"] = ["src/App.py"]
        with self.assertRaisesRegex(ValueError, "protected"):
            self.call("edit", path="src/app.py", old="return 2", new="x")
        self.assertEqual(target.read_bytes(), before)
        self.assertEqual((self.outside / "one.txt").read_text(), "one outside\n")
        self.task["protected_paths"] = []
        with self.assertRaises(ApprovalRequired):
            self.call("edit", Tools(self.project), path="src/app.py", old="return 2", new="x")

    def test_check_runs_only_named_gates_of_the_task(self):
        verifier = Verifier(self.project)
        tools = Tools(self.project, check=verifier.check)
        self.task.update(acceptance=["ok"], gates=[gate(
            "print('AKIA' + 'ABCDEFGHIJKLMNOP');print('why');raise SystemExit(4)", "ok")])
        result = self.call("check", tools, name="unit")
        self.assertEqual((result["status"], result["exit_code"], result["final"]), ("failed", 4, False))
        self.assertIn("why", result["stdout_tail"])
        self.assertNotIn("AKIA", json.dumps(result))
        with self.assertRaisesRegex(ToolError, "unit"):
            self.call("check", tools, name="other")
        for args in ({}, {"name": "unit", "argv": ["id"]}, {"name": ["id"]}):
            with self.assertRaises(ToolError):
                self.call("check", tools, **args)

    def test_read_only_roles_cannot_change_files(self):
        roles = {role["id"]: set(role["tools"]) for role in definitions()}
        self.assertEqual(roles["swe"], {"read", "write", "edit", "list", "grep", "check"})
        for name, granted in roles.items():
            if name != "swe":
                self.assertFalse(granted & {"write", "edit"}, name)
                self.assertTrue({"read", "list", "grep"} <= granted)

    def test_extensions_cannot_replace_builtin_tools(self):
        for name in self.role["tools"]:
            with self.assertRaises(ValueError):
                Tools(self.project, extensions={name: print})


class ToolRunTests(GitProject):
    def setUp(self):
        super().setUp()
        self.commit(app_py="value = 1\n", tests__check_py="original\n")

    def make(self, program, **options):
        return {"id": "work", "objective": "work", "paths": ["app.py"], "gates": [gate(program, "work")],
                "tools": ["read", "write", "edit", "list", "grep", "check"], **options}

    def test_worker_corrects_a_bad_call_and_checks_without_using_attempts(self):
        steps = [tool("list"), tool("grep", pattern="value"), tool("edit", path="app.py", old="nope", new="x"),
                 tool("check", name="unit"), tool("edit", path="app.py", old="1", new="2"),
                 tool("check", name="unit")]
        program = "print('checking');assert open('app.py').read() == 'value = 2\\n'"
        self.cli("--plan", self.plan(self.make(program), replies={"work": [steps]}), code=2)
        results = [r["context"]["sections"]["tool_outputs"][0]["content"]["result"]
                   for r in self.requests("work")[1:]]
        self.assertEqual(results[0]["files"], ["app.py"])
        self.assertIn("not found", results[2]["error"])
        self.assertEqual([results[3]["status"], results[5]["status"]], ["failed", "passed"])
        self.assertEqual(self.requests("work")[0]["context"]["sections"]["task"]["checks"], ["unit"])
        task = self.state()["tasks"]["work"]
        self.assertEqual(task["attempts"], 1)
        # A passing check is a tool result. Only the verifier wrote evidence.
        evidence = [a for a in self.state()["artifacts"] if a["kind"] == "test_evidence"]
        self.assertEqual([(a["author"], a["id"]) for a in evidence], [
            ("verifier", task["evidence"]), ("verifier", self.state()["clean"]["evidence"]["work"])])

    def test_check_side_effects_are_undone(self):
        program = "open('junk','w').close()"
        steps = [tool("check", name="unit"), {"status": "blocked", "summary": "stop", "output": {}}]
        self.cli("--plan", self.plan(self.make(program), replies={"work": [steps]}), code=2)
        self.assertFalse((self.tree() / "junk").exists())
        result = self.requests("work")[1]["context"]["sections"]["tool_outputs"][0]["content"]["result"]
        self.assertEqual(result["changed"], ["junk"])

    def test_check_that_edits_protected_files_fails_the_attempt(self):
        program = "open('tests/check.py','w').write('pass')"
        task = self.make(program, paths=["app.py", "tests"], protected_paths=["tests"], max_attempts=1)
        self.cli("--plan", self.plan(task, replies={"work": [[tool("check", name="unit")]]}), code=1)
        self.assertIn("protected", self.state()["tasks"]["work"]["reason"])
        self.assertEqual((self.tree() / "tests/check.py").read_text(), "original\n")

    def test_edits_before_a_question_survive_a_lost_worktree(self):
        steps = [tool("edit", path="app.py", old="1", new="2"),
                 {"status": "blocked", "summary": "Continue?", "output": {}}]
        program = "assert open('app.py').read() == 'value = 2\\n'"
        self.cli("--plan", self.plan(self.make(program), replies={"work": [steps]}), code=2)
        self.git("worktree", "remove", "--force", str(self.tree()))
        self.cli("--resume", self.run_folder, "--answer", "yes", code=2)
        self.assertEqual(self.state()["tasks"]["work"]["status"], "SUCCEEDED")
