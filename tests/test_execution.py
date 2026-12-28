"""Offline tests with real child processes and disposable project trees."""

import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from adapters.command import CommandRuntime
from adapters.fake import FakeRuntime
from harness.ports import ApprovalRequired
from harness.security import Tools, check_secrets
from harness.verification import Verifier


REQUEST = {"task_id": "job", "agent_id": "instance", "attempt": 1, "model": {}, "context": {}}
# Generic assignments count only when a quoted literal looks like a real secret.
LITERAL = "password = 's3nt1nel" + "Zq9'"
OK = {"status": "ok", "summary": "done", "output": {}}


def worker(program, **options):
    return CommandRuntime([sys.executable, "-I", "-c", program], **options)


def reply(value):
    return "print(" + repr(json.dumps(value)) + ")"


def invoke(runtime, *, request=REQUEST, cancel=None, timeout=3, emit=lambda _: None):
    return runtime.invoke(request, timeout=timeout, cancel=cancel or threading.Event(), emit=emit)


class AdapterTests(unittest.TestCase):
    def test_streaming_session_and_usage(self):
        usage = {"input_tokens": 25, "output_tokens": 5, "cost": 0.001, "estimated": False}
        program = "\n".join([
            "import json,sys",
            "assert json.load(sys.stdin)['session'] == 'a'",
            "for i in range(2000): print(json.dumps({'event':'chunk','text':str(i)}))",
            reply(dict(OK, session="b", usage=usage))])
        chunks = []
        result = invoke(worker(program, features=["sessions", "streaming"]),
                        request=dict(REQUEST, session="a"), emit=chunks.append)
        self.assertEqual(chunks[-1], {"event": "chunk", "text": "1999"})
        self.assertEqual(len(chunks), 2000)
        self.assertEqual(result["usage"], usage)
        self.assertEqual(result["session"], "b")

    def test_private_environment_and_workdir(self):
        with patch.dict(os.environ, {"EXAMPLE_API_KEY": "sentinel-value"}):
            program = "\n".join(["import os,json,sys",
                                 "assert 'EXAMPLE_API_KEY' not in os.environ",
                                 "assert not os.listdir('.')",
                                 "assert len(json.load(sys.stdin)['context']['body']) == 200000",
                                 reply(OK)])
            self.assertEqual(invoke(worker(program),
                                    request=dict(REQUEST, context={"body": "x" * 200000})), OK)
            with self.assertRaisesRegex(ValueError, "^possible credential exposure$"):
                invoke(worker(reply(dict(OK, summary="sentinel-value"))))

    def test_reject_embedded_secrets_before_sending_or_returning(self):
        secret = LITERAL
        with self.assertRaisesRegex(ValueError, "credential"):
            invoke(worker("raise SystemExit(1)"), request=dict(REQUEST, context={"body": secret}))
        with self.assertRaisesRegex(ValueError, "credential"):
            invoke(worker(reply(dict(OK, output={"body": secret}))))

    def test_errors_and_capability_negotiation(self):
        for program in [
            "pass", "print('{}')", "print('not json')", "print('x'*(5<<20))",
            "import sys; sys.stderr.write('diagnostic-with-private-data');sys.exit(2)",
            reply(OK) + "\n" + reply(OK), reply(dict(OK, usage={"cost": -5})),
            reply(dict(OK, usage={"input_tokens": True})), reply(dict(OK, session="undeclared")),
            reply({"event": "chunk", "text": "undeclared"}) + "\n" + reply(OK),
            reply(dict(OK, status="tool", output={"name": "write", "args": {}})),
            reply(dict(OK, status="ok", approved=True)), reply(dict(OK, status="pass")),
            "print('{\"status\":\"not-ok\",\"status\":\"ok\",\"summary\":\"x\",\"output\":{}}')",
        ]:
            with self.subTest(program=program), self.assertRaises(ValueError) as error:
                invoke(worker(program, features=["structured"]))
            self.assertNotIn("diagnostic-with-private-data", str(error.exception))
        with self.assertRaisesRegex(ValueError, "session"):
            invoke(worker(reply(OK)), request=dict(REQUEST, session="unsupported"))
        missing = CommandRuntime(["/nonexistent/missing-worker"])
        self.assertFalse(missing.health())
        with self.assertRaisesRegex(ValueError, "unavailable"):
            invoke(missing)

    def test_timeout_and_cancellation_kill_descendants(self):
        with self.assertRaisesRegex(ValueError, "timed out"):
            invoke(worker("import time; time.sleep(10)"), timeout=0.05)
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / "marker"
            child = f"import time;time.sleep(.3);open({str(marker)!r}, 'w').close()"
            program = "\n".join([
                "import subprocess,sys,time",
                f"subprocess.Popen([sys.executable, '-I', '-c', {child!r}])",
                reply({"event": "chunk", "text": "started"}),
                "sys.stdout.flush();time.sleep(10)"])
            stop = threading.Event()
            with self.assertRaisesRegex(ValueError, "cancelled"):
                invoke(worker(program, features=["streaming"]), cancel=stop, emit=lambda _: stop.set())
            self.assertTrue(stop.is_set())
            time.sleep(.4)
            self.assertFalse(marker.exists())

    def test_fake_is_deterministic_and_can_go_offline(self):
        with self.assertRaisesRegex(ValueError, "runtime JSON"):
            invoke(FakeRuntime([dict(OK, output={"invalid": {1}})]))
        runtime = FakeRuntime([dict(OK, status="retry")])
        first = invoke(runtime)
        self.assertEqual(first["status"], "retry")
        second = invoke(runtime, request=dict(REQUEST, session=first["session"]))
        self.assertEqual(second["status"], "ok")
        self.assertEqual(second["session"], first["session"])
        self.assertEqual(len(runtime.requests), 2)
        runtime.healthy = False
        with self.assertRaisesRegex(ValueError, "unavailable"):
            invoke(runtime)
        stop = threading.Event()
        stop.set()
        with self.assertRaisesRegex(ValueError, "cancelled"):
            invoke(FakeRuntime(), cancel=stop)


class ProjectTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.project = self.root / "project"
        self.project.mkdir()


class ToolTests(ProjectTest):
    def setUp(self):
        super().setUp()
        self.tools = Tools(self.project)
        self.role = {"tools": ["read", "write", "deploy"]}
        self.task = {**self.role, "paths": ["src"]}
        self.src = self.project / "src"
        self.src.mkdir()

    def call(self, path, content=None, **options):
        call = {"name": "read", "args": {"path": path}}
        if content is not None:
            call["name"] = "write"
            call["args"]["content"] = content
        return self.tools.execute(self.task, self.role, call, **options)

    def test_project_reads_and_exact_permissions(self):
        self.call("src/file", "one")
        self.assertEqual(self.call("src/file"), {"content": "one"})
        with self.assertRaises(ApprovalRequired):
            self.call("src/file", "two")
        self.assertEqual(self.call("src/file")["content"], "one")
        self.call("src/file", "two", approved=True)
        self.assertEqual(self.call("src/file")["content"], "two")
        with self.assertRaises(ApprovalRequired):
            self.call("src/pyproject.toml", "new")
        self.assertFalse((self.src / "pyproject.toml").exists())
        for path in ("other", "src2/file", "src/../other", str(self.src / "file"),
                     "src/.git/config", "src/.env", "src/key.pem"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.call(path, "x", approved=True)
        for source in (self.task, self.role):
            with patch.dict(source, tools=["read"]), self.assertRaises(ValueError):
                self.call("src/file", "x", approved=True)
        for extra in ({"approved": True}, {"name": "shell"}, {"args": {"approved": True}}):
            with self.assertRaises(ValueError):
                self.tools.execute(self.task, self.role, {"name": "read", "args": {}, **extra})

    def test_read_pages_validate_before_access_and_scan_entire_file(self):
        def read(**args):
            call = {"name": "read", "args": {"path": "src/file", **args}}
            return self.tools.execute(self.task, self.role, call)

        for args in ({"limit": 0}, {"limit": -1}, {"limit": True}, {"offset": -1},
                     {"offset": False}, {"offset": 1.5}, {"limit": "3"}, {"start": 2}):
            with self.subTest(args=args), self.assertRaisesRegex(ValueError, "invalid read arguments"):
                read(**args)
        path = self.src / "file"
        path.write_text("é" * 100000 + "🌊abc")
        self.assertEqual(read(limit=2), {"content": "éé"})
        self.assertEqual(read(offset=99999, limit=3), {"content": "é🌊a"})
        self.assertEqual(read(offset=100002), {"content": "bc"})
        self.assertEqual(read(offset=100004, limit=1), {"content": ""})
        path.write_text("public text\n" + LITERAL)
        with self.assertRaisesRegex(ValueError, "credential"):
            read(limit=6)
        path.write_text("x" * ((1 << 20) + 1))
        with self.assertRaisesRegex(ValueError, "read limit exceeded"):
            read(limit=1)

    def test_no_links_pipes_or_secret_data(self):
        outside = self.root / "outside"
        outside.write_text("safe")
        (self.src / "link").symlink_to(outside)
        (self.src / "dir").symlink_to(self.root, target_is_directory=True)
        os.link(outside, self.src / "hard")
        os.mkfifo(self.src / "pipe")
        for path in ("src/link", "src/dir/outside", "src/hard", "src/pipe"):
            for content in (None, "unsafe"):
                with self.subTest(path=path), self.assertRaises(ValueError):
                    self.call(path, content, approved=True)
        self.assertEqual(outside.read_text(), "safe")
        for content in ("k" * ((1 << 20) + 1), LITERAL, "-----BEGIN PRIVATE KEY-----"):
            (self.src / "file").write_text(content)
            with self.assertRaises(ValueError):
                self.call("src/file")
            with self.assertRaises(ValueError):
                self.call("src/file", content, approved=True)

    def test_policy_and_extension_cannot_self_approve(self):
        calls = []
        self.tools = Tools(self.project, policy=lambda *_: "needs permission",
                           extensions={"deploy": calls.append})
        with self.assertRaises(ApprovalRequired):
            self.call("src/path", "data")
        self.assertFalse((self.src / "path").exists())
        call = {"name": "deploy", "args": {"target": "simulation", "approved": True}}
        tools = Tools(self.project, extensions={"deploy": calls.append})
        with self.assertRaises(ApprovalRequired):
            tools.execute(self.task, self.role, call)
        self.assertEqual(calls, [])
        tools.execute(self.task, self.role, call, approved=True)
        self.assertEqual(calls, [call["args"]])


def gate(program, *, name="unit", critical=True):
    return {"name": name, "argv": [sys.executable, "-I", "-c", program],
            "covers": ["ready"], "critical": critical}


class VerificationTests(ProjectTest):
    def setUp(self):
        super().setUp()
        self.verifier = Verifier(self.project)

    def verify(self, *gates, **options):
        task = {"acceptance": ["ready"], "gates": list(gates), **options}
        return self.verifier.verify(task)

    def test_evidence_requires_execution_and_remains_current(self):
        target = self.project / "ready"
        target.write_text("ok")
        check = gate("assert open('ready').read() == 'ok';print('tested')")
        fake = {"status": "VERIFIED", "checks": [{"passed": True}]}
        self.assertEqual(self.verify(**fake)["status"], "UNVERIFIED")
        evidence = self.verify(check)
        self.assertTrue(self.verifier.current(evidence))
        self.assertEqual(evidence["checks"][0]["stdout_sha256"],
                         hashlib.sha256(b"tested\n").hexdigest())
        # Bounded output is evidence too: a digest alone cannot explain a failure.
        self.assertEqual(evidence["checks"][0]["stdout_tail"], "tested\n")
        target.chmod(0o700)
        self.assertFalse(self.verifier.current(evidence))
        target.write_text("changed")
        failed = self.verify(check, **fake)
        self.assertEqual(failed["status"], "FAILED")
        self.assertTrue(failed["critical"])
        self.assertNotEqual(failed["checks"][0]["exit_code"], 0)
        self.assertEqual(self.verify(gate("open('marker','w').close()"))["status"], "UNVERIFIED")

    def test_failed_gate_records_redacted_bounded_output(self):
        program = ("import sys;print('x' * 200000);print('boom: expected 3 got 4');"
                   "sys.stderr.write('\\x1b[31mhint\\x1b[0m');sys.exit(3)")
        check = self.verify(gate(program))["checks"][0]
        self.assertEqual(check["exit_code"], 3)
        self.assertTrue(check["stdout_tail"].endswith("boom: expected 3 got 4\n"))
        self.assertEqual(check["stderr_tail"], "hint")
        self.assertLessEqual(len(check["stdout_tail"].encode()), 8192)
        wide = self.verify(gate("print('é🌊' * 9000);raise SystemExit(1)"))["checks"][0]
        self.assertLessEqual(len(wide["stdout_tail"].encode()), 8192)

    def test_secrets_in_gate_output_are_redacted_without_failing(self):
        body = "MIIEsecretbody" * 20
        leaks = ["AKIA" + "ABCDEFGHIJKLMNOP", "ghp_" + "a1" * 15, "sentinel-value"]
        lines = ["useful context", *leaks, "-----BEGIN PRIVATE KEY-----", body,
                 "-----END PRIVATE KEY-----", "password = 'hunter2-Zq9'", "still visible"]
        with patch.dict(os.environ, {"EXAMPLE_API_KEY": "sentinel-value"}):
            evidence = self.verify(gate(f"print({chr(10).join(lines)!r});raise SystemExit(1)"))
            text = json.dumps(evidence)
            check_secrets(evidence)
        self.assertEqual(evidence["status"], "FAILED")
        for leak in [*leaks, "MIIEsecret", "hunter2-Zq9"]:
            self.assertNotIn(leak, text)
        self.assertIn("useful context", text)
        self.assertIn("still visible", text)
        # A tail that starts inside a key must not expose the rest of its body.
        program = ("print('-----BEGIN PRIVATE KEY-----')\n"
                   "for _ in range(2000): print('QUJDsecretbody' * 5)\n"
                   "print('-----END PRIVATE KEY-----');print('after');raise SystemExit(1)")
        tail = self.verify(gate(program))["checks"][0]["stdout_tail"]
        self.assertNotIn("QUJDsecret", tail)
        self.assertIn("after", tail)

    def test_coverage_risk_and_optional_failures(self):
        check = gate("assert 1+1==2")
        self.assertEqual(self.verify(check, acceptance=["ready", "also"])["uncovered"], ["also"])
        self.assertEqual(self.verify(check, risk="high")["missing_gates"], ["review", "security"])
        checks = [check, dict(check, name="review"), dict(check, name="security")]
        self.assertEqual(self.verify(*checks, risk="high")["status"], "VERIFIED")
        failed = self.verify(check, gate("raise SystemExit(5)", name="extra", critical=False))
        self.assertEqual(failed["status"], "PARTIALLY_VERIFIED")
        self.assertFalse(failed["critical"])

    def test_timeout_cancel_and_invalid_plans(self):
        timed = self.verify(gate("import time;time.sleep(10)"), timeout=0.05)
        self.assertEqual(timed["status"], "FAILED")
        self.assertIn("timed out", timed["checks"][0]["reason"])
        cancel = threading.Event()
        cancel.set()
        task = {"acceptance": ["ready"], "gates": [gate("open('unsafe','w')")]}
        self.assertEqual(self.verifier.verify(task, cancel=cancel)["status"], "UNVERIFIED")
        for bad in [dict(gate("pass"), covers=["unknown"]), gate("pass"), {"name": "no argv"}]:
            with self.assertRaises(ValueError):
                self.verify(task["gates"][0], bad)
        self.assertFalse((self.project / "unsafe").exists())
