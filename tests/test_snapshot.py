"""Evidence freshness on repository layouts that defeat a plain directory walk."""
import os
from pathlib import Path
from unittest.mock import patch

from harness import verification
from harness.verification import Verifier
from tests.gitproject import GitProject, gate, python, tool


class SnapshotTests(GitProject):
    def setUp(self):
        super().setUp()
        (self.project / ".gitignore").write_text("deps/\ncache/\n*.big\n")
        self.commit(app_py="value = 1\n", other_py="x\n")

    def verify(self, program="pass", **options):
        task = {"acceptance": ["ready"], "gates": [gate(program, "ready")], **options}
        return Verifier(self.project).verify(task)

    def test_large_ignored_trees_and_caches_do_not_block_verification(self):
        for folder in range(26):
            path = self.project / f"deps/{folder}"
            path.mkdir(parents=True)
            for i in range(1000):
                os.close(os.open(path / str(i), os.O_CREAT | os.O_WRONLY))
        with open(self.project / "data.big", "wb") as stream:
            stream.truncate(300 << 20)
        evidence = self.verify("import os;os.makedirs('cache');open('cache/x','w').write('x')")
        self.assertEqual(evidence["status"], "VERIFIED", evidence)
        self.assertTrue(Verifier(self.project).current(evidence))

    def test_unignored_bytecode_is_neither_a_change_nor_delivered(self):
        # python -I ignores PYTHONDONTWRITEBYTECODE, so an ordinary import writes a cache.
        program = "import sys;sys.path.insert(0,'.');import app;assert app.value == 2"
        task = {"id": "work", "objective": "work", "tools": ["write", "list"], "paths": ["."],
                "gates": [gate(program, "work")]}
        plan = self.plan(task, replies={"work": [[tool("write", path="app.py", content="value = 2\n")]]})
        blocked = self.cli("--plan", plan, code=2)
        self.assertTrue((self.tree() / "__pycache__").is_dir())
        self.assertEqual([f["path"] for f in blocked["pending"][0]["files"]], ["app.py"])
        self.assertEqual(self.approve(blocked)["status"], "SUCCEEDED")

    def test_tracked_bytecode_is_still_covered(self):
        (self.project / "__pycache__").mkdir()
        (self.project / "__pycache__/x.pyc").write_text("1")
        self.git("add", "-f", "-A")
        self.git("commit", "-qm", "cache")
        evidence = self.verify()
        (self.project / "__pycache__/x.pyc").write_text("2")
        self.assertFalse(Verifier(self.project).current(evidence))

    def test_gate_changes_are_reported_by_path(self):
        evidence = self.verify("import os;open('new file','w');os.unlink('other.py');open('app.py','a').write('#')")
        self.assertEqual(evidence["status"], "UNVERIFIED")
        self.assertEqual(evidence["changed"], ["app.py", "new file", "other.py"])
        self.assertIn("project changed while checking: app.py, new file, other.py", evidence["reason"])

    def test_plain_projects_report_changed_paths_too(self):
        plain = self.base / "plain"
        plain.mkdir()
        task = {"acceptance": ["ready"], "gates": [gate("open('made','w')", "ready")]}
        self.assertEqual(Verifier(plain).verify(task)["changed"], ["made"])

    def test_deletions_links_and_unusual_names_change_the_snapshot(self):
        raw = os.fsencode(self.project)
        names = [b"new\nline", b"caf\xc3\xa9", b" lead", b":(top)x", b"-dash", b'quo"te', b"tab\there"]
        try:
            open(raw + b"/bad\xff", "w").close()
            names.append(b"bad\xff")
        except OSError:
            pass  # Some file systems accept only valid UTF-8.
        for name in names:
            Path(os.fsdecode(raw + b"/" + name)).write_text("1")
        (self.project / "link").symlink_to("app.py")
        (self.project / "dangling").symlink_to("/nonexistent")
        (self.project / "folder").mkdir()
        (self.project / "folder/file").write_text("1")
        self.git("add", "-A")
        self.git("commit", "-qm", "names")
        verifier = Verifier(self.project)

        def stale(change):
            evidence = self.verify()
            self.assertEqual(evidence["status"], "VERIFIED", evidence)
            change()
            self.assertFalse(verifier.current(evidence))

        for name in names:
            stale(lambda: Path(os.fsdecode(raw + b"/" + name)).write_text("2"))

        def relink():
            (self.project / "link").unlink()
            (self.project / "link").symlink_to("other.py")

        def swap():
            outside = self.base / "outside"
            outside.mkdir()
            (outside / "file").write_text("1")
            (self.project / "folder/file").unlink()
            (self.project / "folder").rmdir()
            (self.project / "folder").symlink_to(outside)

        stale(relink)
        stale(swap)
        stale((self.project / "app.py").unlink)
        stale(lambda: (self.project / "other.py").chmod(0o755))
        # A tracked file stays covered after it becomes ignored.
        (self.project / ".gitignore").write_text("*\n")
        stale(lambda: (self.project / "other.py").write_text("hidden"))

    def test_limits_are_named(self):
        plain = self.base / "plain"
        plain.mkdir()
        for i in range(4):
            (plain / str(i)).write_text("x" * 10)
            (self.project / str(i)).write_text("x" * 10)
        task = {"acceptance": ["ready"], "gates": [gate("pass", "ready")]}
        for limits, message in (((3, 1000, 10), "3 files"), ((100, 20, 10), "20 bytes"), ((100, 1000, 0), "0 seconds")):
            with patch.multiple(verification, PLAIN_LIMITS=limits, GIT_LIMITS=limits):
                for project in (plain, self.project):
                    reason = Verifier(project).verify(task)["reason"]
                    self.assertRegex(reason, "snapshot limit.*" + message)

    def test_nested_repository_and_dirty_submodule_are_named(self):
        library = self.base / "library"
        library.mkdir()
        self.git("init", "-q", cwd=library)
        self.git("-c", "user.name=x", "-c", "user.email=x@example.invalid", "commit", "-qm", "1",
                 "--allow-empty", cwd=library)
        self.git("-c", "protocol.file.allow=always", "submodule", "add", "-q", str(library), "lib")
        self.git("commit", "-qm", "submodule")
        self.assertEqual(self.verify()["status"], "VERIFIED")
        (self.project / "lib/file").touch()
        self.assertRegex(self.verify()["reason"], "submodule.*lib")
        (self.project / "lib/file").unlink()
        self.git("init", "-q", "nested")
        self.assertRegex(self.verify()["reason"], "nested git repositories.*nested/")

    def test_gate_that_edits_protected_files_fails_and_is_undone(self):
        program = ("import sys;sys.path.insert(0,'.');sys.dont_write_bytecode=True;import app\n"
                   "if app.value == 2: open('tests/check.py','w').write('pass')")
        self.commit(tests__check_py="original\n")
        task = {"id": "work", "objective": "work", "tools": ["write"], "paths": ["app.py", "tests"],
                "protected_paths": ["tests"], "max_attempts": 2, "gates": [gate(program, "work")]}
        plan = self.plan(task, replies={"work": [[tool("write", path="app.py", content="value = 2\n")],
                                                 [tool("write", path="app.py", content="value = 3\n")]]})
        self.cli("--plan", plan, code=2)
        self.assertIn("tests/check.py", self.events("retry")[0]["reason"])
        self.assertEqual((self.tree() / "tests/check.py").read_text(), "original\n")

    def test_large_ignored_dependencies_from_setup(self):
        program = "import os;os.mkdir('deps')\nfor i in range(26000): open(f'deps/{i}','w').close()"
        task = {"id": "work", "objective": "work", "tools": ["write"], "paths": ["app.py"],
                "gates": [gate("assert open('app.py').read() == 'done'", "work")]}
        plan = self.plan(task, setup=[python(program)],
                         replies={"work": [[tool("write", path="app.py", content="done")]]})
        self.assertTrue(self.cli("--plan", plan, code=2)["pending"][0]["approval_id"])
