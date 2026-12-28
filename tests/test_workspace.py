"""Runs on git projects happen in a private worktree and end in one approval."""
import json
import shutil
import signal
import subprocess
import time

from tests.gitproject import ENTRY, GitProject, gate, python, tool


def fix(name="app.py", content="value = 2\n"):
    return tool("write", path=name, content=content)


class WorkspaceTests(GitProject):
    def setUp(self):
        super().setUp()
        self.commit(app_py="value = 1\n", tests__check_py="assert True\n", package_json="{}\n",
                    _gitignore="deps/\n")
        self.git("mv", "_gitignore", ".gitignore")
        self.git("commit", "-q", "--amend", "-m", "base")
        self.head = self.git("rev-parse", "HEAD")
        self.task = self.make("work")

    def make(self, key, program="import app; assert app.value == 2", **options):
        program = "import sys; sys.path.insert(0, '.'); sys.dont_write_bytecode = True\n" + program
        return {"id": key, "objective": key, "tools": ["read", "write"],
                "paths": ["app.py", "package.json"], "gates": [gate(program, key)], **options}

    def assert_checkout_untouched(self):
        self.assertEqual(self.git("rev-parse", "HEAD"), self.head)
        self.assertEqual(self.git("symbolic-ref", "HEAD"), "refs/heads/main")
        self.assertEqual(self.git("status", "--porcelain", "--ignored"), "")
        self.assertEqual((self.project / "app.py").read_text(), "value = 1\n")

    def test_overwrites_flow_to_one_final_approval_and_a_run_branch_commit(self):
        plan = self.plan(self.task, replies={"work": [[fix(), fix("package.json", '{"a": 1}\n')]]})
        blocked = self.cli("--plan", plan, code=2)
        self.assert_checkout_untouched()
        pending, = blocked["pending"]
        self.assertEqual(pending["dependency_changes"], ["package.json"])
        self.assertEqual(pending["deletions"], [])
        self.assertIn("+value = 2", open(pending["diff"]).read())
        branch = "aisf/" + blocked["id"]
        self.assertEqual(self.git("rev-parse", branch), self.head)
        done = self.approve(blocked)
        self.assertEqual(done["status"], "SUCCEEDED")
        self.assertEqual(len(self.state()["approvals"]), 1)
        self.assertEqual(self.git("show", f"{branch}:app.py"), "value = 2")
        self.assertEqual(self.git("rev-parse", branch + "^"), self.head)
        self.assertEqual(self.git("status", "--porcelain", cwd=self.tree()), "")
        self.assertIn("merge", self.stderr)
        self.assertIn(branch, done["delivery"]["merge_command"])
        self.assert_checkout_untouched()
        subprocess.run(done["delivery"]["merge_command"], shell=True, check=True,
                       env=self.env, capture_output=True)
        self.assertEqual((self.project / "app.py").read_text(), "value = 2\n")

    def test_dirty_or_unsupported_checkouts_are_refused_before_a_run_exists(self):
        plan = self.plan(self.task)
        (self.project / "sub").mkdir()
        self.cli("--plan", plan, "--project", self.project / "sub", code=1)
        self.assertIn("root of its git repository", self.stderr)
        for name in ("app.py", "untracked"):
            (self.project / name).write_text("mine")
            self.cli("--plan", plan, code=1)
            self.assertIn("uncommitted changes", self.stderr)
            self.assertIn(name, self.stderr)
            self.git("stash", "-u")
        self.assertFalse((self.home / "runs").exists())
        self.assertEqual(self.git("branch", "--list", "aisf/*"), "")

    def test_setup_runs_once_in_the_worktree(self):
        program = "import os;os.makedirs('deps',exist_ok=True);open('deps/count','a').write('x')"
        task = self.make("work", "import app; assert app.value == 2 and open('deps/count').read() == 'x'")
        plan = self.plan(task, setup=[python(program)], replies={"work": [[fix()]]})
        blocked = self.cli("--plan", plan, code=2)
        self.assertEqual(self.approve(blocked)["status"], "SUCCEEDED")
        self.assertEqual((self.tree() / "deps/count").read_text(), "x")
        self.assert_checkout_untouched()

    def test_failed_or_dirtying_setup_stops_before_work_and_can_be_retried(self):
        flag = self.base / "ok"
        program = f"import os,sys;open('junk','w');sys.exit('no registry' if not os.path.exists({str(flag)!r}) else 0)"
        plan = self.plan(self.task, setup=[python(program)], replies={"work": [[fix()]]})
        self.cli("--plan", plan, code=1)
        self.assertIn("no registry", self.stderr)
        flag.touch()
        self.cli("--resume", self.run_folder, code=1)
        self.assertIn("setup changed project files: junk", self.stderr)
        self.assertFalse((self.tree() / "junk").exists())
        self.assertFalse((self.log / "work-1.jsonl").exists())

    def test_protected_path_change_fails_the_attempt(self):
        task = self.make("work", paths=["app.py", "tests"], protected_paths=["tests"], max_attempts=2)
        cheat = tool("write", path="tests/new.py", content="pass\n")
        plan = self.plan(task, replies={"work": [[cheat], [fix()]]})
        blocked = self.cli("--plan", plan, code=2)
        self.assertIn("protected", self.events("retry")[0]["reason"])
        self.assertEqual(self.state()["tasks"]["work"]["attempts"], 2)
        self.assertFalse((self.tree() / "tests/new.py").exists())
        self.assertEqual([f["path"] for f in blocked["pending"][0]["files"]], ["app.py"])

    def test_changed_diff_invalidates_the_approval(self):
        blocked = self.cli("--plan", self.plan(self.task, replies={"work": [[fix()]]}), code=2)
        (self.tree() / "app.py").write_text("value = 2  # edited later\n")
        again = self.approve(blocked, code=2)
        self.assertNotEqual(again["pending"][0]["approval_id"], blocked["pending"][0]["approval_id"])
        self.assertEqual(self.git("rev-parse", "aisf/" + blocked["id"]), self.head)
        self.assertEqual(self.approve(again)["status"], "SUCCEEDED")
        self.assertIn("edited later", self.git("show", f"aisf/{blocked['id']}:app.py"))

    def test_deletions_are_listed_and_changes_outside_every_task_block_delivery(self):
        blocked = self.cli("--plan", self.plan(self.task, replies={"work": [[fix()]]}), code=2)
        (self.tree() / "package.json").unlink()
        listed = self.cli("--resume", self.run_folder, code=2)
        self.assertEqual(listed["pending"][0]["deletions"], ["package.json"])
        (self.tree() / "tests/check.py").write_text("")
        stray = self.approve(blocked | {"pending": listed["pending"]}, code=2)
        self.assertIn("tests/check.py", stray["blocked"])
        self.assertEqual(stray["pending"], [])

    def test_gate_prefix_wraps_gates_and_checks_only(self):
        log = self.base / "wrapped"
        wrapper = self.base / "wrapper"
        wrapper.write_text(f'#!/bin/sh\nprintf "%s|%s\\n" "$1" "$PWD" >> "{log}"\nshift\nexec "$@"\n')
        wrapper.chmod(0o755)
        path = self.home / "harness.json"
        config = json.loads(path.read_text())
        self.task["tools"].append("check")
        plan = self.plan(self.task, setup=[["true"]],
                         replies={"work": [[fix(), {"status": "tool", "summary": "check", "output": {
                             "name": "check", "args": {"name": "unit"}}}]]})
        for bad in ("docker", [], [1]):
            path.write_text(json.dumps(dict(config, gate_prefix=bad)))
            self.cli("--plan", plan, code=1)
            self.assertFalse((self.home / "runs").exists())
        path.write_text(json.dumps(dict(config, gate_prefix=[str(wrapper), "isolated"])))
        self.cli("--plan", plan, code=2)
        # Preflight, check and verification, then the clean verification in its own checkout.
        self.assertEqual(log.read_text().splitlines(),
                         [f"isolated|{self.tree()}"] * 3 + [f"isolated|{self.tree()}.final"])

    def test_final_approval_warns_about_possible_credentials(self):
        blocked = self.cli("--plan", self.plan(self.task, replies={"work": [[fix()]]}), code=2)
        self.assertFalse(blocked["pending"][0]["possible_credentials"])
        (self.tree() / "app.py").write_text("value = 2\nkey = 'ghp_" + "a1" * 18 + "'\n")
        again = self.cli("--resume", self.run_folder, code=2)
        self.assertTrue(again["pending"][0]["possible_credentials"])

    def test_relative_worktree_configuration_is_overridden(self):
        self.git("config", "worktree.useRelativePaths", "true")
        blocked = self.cli("--plan", self.plan(self.task, replies={"work": [[fix()]]}), code=2)
        self.assertEqual(self.approve(blocked)["status"], "SUCCEEDED")

    def test_commit_works_without_a_git_identity(self):
        self.git("config", "--unset", "user.name")
        self.git("config", "--unset", "user.email")
        blocked = self.cli("--plan", self.plan(self.task, replies={"work": [[fix()]]}), code=2)
        done = self.approve(blocked)
        self.assertEqual(self.git("show", "-s", "--format=%ae", done["delivery"]["commit"]), "aisf@localhost")

    def test_no_changes_need_no_approval(self):
        done = self.cli("--plan", self.plan(self.make("work", "import app")))
        self.assertEqual(done["status"], "SUCCEEDED")
        self.assertIsNone(done["delivery"])

    def test_blocked_task_does_not_stop_independent_work(self):
        ask = {"status": "blocked", "summary": "Which?", "output": {}}
        tasks = [self.make("ask", paths=["app.py"]),
                 self.make("free", "import os; assert os.path.exists('free')", paths=["free"]),
                 self.make("waits", "pass", paths=["w"], depends=["ask"]),
                 self.make("overlap", "pass", paths=["app.py"])]
        plan = self.plan(*tasks, replies={"ask": [[ask, fix()]], "free": [[fix("free", "x")]]})
        self.cli("--plan", plan, code=2)
        status = {k: t["status"] for k, t in self.state()["tasks"].items()}
        self.assertEqual(status, {"ask": "BLOCKED", "free": "SUCCEEDED",
                                  "waits": "PENDING", "overlap": "PENDING"})
        blocked = self.cli("--resume", self.run_folder, "--answer", "two", code=2)
        self.assertEqual(self.approve(blocked)["status"], "SUCCEEDED")

    def test_missing_worktree_is_rebuilt_with_saved_edits(self):
        program = "import os;os.makedirs('deps',exist_ok=True)"
        plan = self.plan(self.make("work", "import app,os; assert app.value == 2 and os.path.isdir('deps')"),
                         setup=[python(program)], replies={"work": [[fix()]]})
        blocked = self.cli("--plan", plan, code=2)
        shutil.rmtree(self.tree())
        self.assertEqual(self.approve(blocked)["status"], "SUCCEEDED")
        self.assertEqual(len(self.requests("work")), 2)
        self.assertEqual(self.git("show", f"aisf/{blocked['id']}:app.py"), "value = 2")

    def test_worktree_removed_through_git_is_rebuilt(self):
        blocked = self.cli("--plan", self.plan(self.task, replies={"work": [[fix()]]}), code=2)
        self.git("worktree", "remove", "--force", str(self.tree()))
        self.assertEqual(self.approve(blocked)["status"], "SUCCEEDED")

    def test_moved_branch_or_replaced_worktree_is_refused(self):
        blocked = self.cli("--plan", self.plan(self.task, replies={"work": [[fix()]]}), code=2)
        tree = self.tree()
        self.git("-c", "user.name=x", "commit", "-qam", "outside", cwd=tree)
        self.approve(blocked, code=1)
        self.assertIn("moved", self.stderr)
        self.git("reset", "-q", "--soft", self.head, cwd=tree)
        moved = tree.with_name("elsewhere")
        tree.rename(moved)
        tree.symlink_to(moved)
        self.approve(blocked, code=1)
        self.assertIn("not the worktree", self.stderr)

    def test_interrupted_creation_starts_over(self):
        self.cli("--plan", self.plan(self.task, replies={"work": [[fix()]]}), code=2)
        state = self.state()
        fresh = json.loads(json.dumps(state))
        path = self.tree()
        # The state saved before creation, with a half-finished checkout on disk.
        fresh["worktree"].update(ready=False, gitdir=None, tree=None)
        for key in ("final",):
            fresh.pop(key, None)
        (path / "app.py").unlink()
        self.save(fresh)
        self.cli("--resume", self.run_folder, code=2)
        self.assertTrue((path / "app.py").exists())

    def test_crash_after_commit_is_adopted_without_a_second_commit(self):
        blocked = self.cli("--plan", self.plan(self.task, replies={"work": [[fix()]]}), code=2)
        self.approve(blocked)
        branch = "aisf/" + blocked["id"]
        first = self.git("rev-parse", branch)
        state = self.state()
        state["status"] = "RUNNING"
        state["final"].pop("commit")
        self.save(state)
        done = self.cli("--resume", self.run_folder)
        self.assertEqual(done["delivery"]["commit"], first)
        self.assertEqual(self.git("rev-parse", branch), first)

    def test_hard_stop_keeps_the_worktree_and_checkout_consistent(self):
        marker = self.base / "marker"
        # The marker needs the edit, so the stop hits the verification and not the preflight.
        slow = (f"import pathlib,time,app; assert app.value == 2; pathlib.Path({str(marker)!r}).touch(); "
                "time.sleep(1)")
        plan = self.plan(self.make("work", slow), replies={"work": [[fix()], []]})
        with subprocess.Popen([ENTRY, "--plan", plan], cwd=self.project, env=self.env,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as process:
            deadline = time.monotonic() + 20
            while not marker.exists() and time.monotonic() < deadline:
                time.sleep(.02)
            process.send_signal(signal.SIGKILL)
        blocked = self.cli("--resume", self.run_folder, code=2)
        self.assertEqual(self.state()["tasks"]["work"]["attempts"], 2)
        self.assert_checkout_untouched()
        self.assertEqual(self.approve(blocked)["status"], "SUCCEEDED")

    def test_older_runs_are_rejected_with_a_reason(self):
        run = self.home / "runs/old"
        run.mkdir(parents=True)
        (run / "state.json").write_text('{"schema_version": 2, "id": "old"}')
        self.cli("--resume", run, code=1)
        self.assertRegex(self.stderr, "schema 2.*start a new run")

    def test_setup_requires_a_git_project(self):
        shutil.rmtree(self.project / ".git")
        self.cli("--plan", self.plan(self.task, setup=[["true"]]), code=1)
        self.assertIn("setup needs a git project", self.stderr)
