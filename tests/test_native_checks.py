"""Gate feedback for native agents. A stub CLI acts as the MCP client."""
import json
import os
import socket
import subprocess
import sys
import threading
import time
import unittest

from tests.gitproject import gate, python
from tests.test_native import CHECK, CODEX, EDIT, NativeProject

# Reads the server definition from the real command line, then speaks newline-delimited JSON-RPC.
CLIENT = """
import re
args = sys.argv[1:]
def server():
    if '--mcp-config' in args:
        entry = json.loads(args[args.index('--mcp-config') + 1])['mcpServers']['checks']
        return [entry['command'], *entry['args']]
    pairs = dict(a.split('=', 1) for a in args if a.startswith('mcp_servers.checks.'))
    return [json.loads(pairs['mcp_servers.checks.command']), *json.loads(pairs['mcp_servers.checks.args'])]
class Client:
    def __init__(self):
        self.p = subprocess.Popen(server(), stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.id = 0
        self.call('initialize', protocolVersion='2025-06-18', capabilities={}, clientInfo=dict(name='s', version='1'))
        self.p.stdin.write('{"jsonrpc":"2.0","method":"notifications/initialized"}\\n')
    def send(self, method, **params):
        self.id += 1
        self.p.stdin.write(json.dumps(dict(jsonrpc='2.0', id=self.id, method=method, params=params)) + '\\n')
        self.p.stdin.flush()
    def receive(self):
        reply = json.loads(self.p.stdout.readline())
        assert reply['id'] == self.id
        return reply
    def call(self, method, **params):
        self.send(method, **params)
        return self.receive()
    def check(self, **arguments):
        return self.call('tools/call', name='check', arguments=arguments)
def note(value):
    with (folder / 'notes').open('a') as log: log.write(json.dumps(value) + chr(10))
"""


class NativeCheckTests(NativeProject):
    def notes(self):
        return [json.loads(line) for line in (self.bin / "notes").read_text().splitlines()]

    def result(self, note):
        return json.loads(note["result"]["content"][0]["text"])

    def test_agent_repairs_its_work_from_named_gates_without_using_an_attempt(self):
        self.env["GATE_ONLY"] = "gate-only-value"
        path = self.home / "harness.json"
        path.write_text(json.dumps(dict(json.loads(path.read_text()), gate_env={"pass": ["GATE_ONLY"]})))
        program = "import os;assert os.environ['GATE_ONLY'];print('AKIA' + 'ABCDEFGHIJKLMNOP');" + CHECK
        task = self.make("work", gates=[gate(program, "work")])
        self.script(CLIENT + "c = Client()\nnote(c.call('tools/list'))\n"
                    "pathlib.Path('app.py').write_text('value = 3\\n')\nnote(c.check(name='unit'))\n"
                    + EDIT + "note(c.check(name='unit'))\nnote(sorted(os.environ))\n")
        self.cli("--plan", self.plan(task), code=2)
        listed, failed, passed, environment = self.notes()
        tool, = listed["result"]["tools"]
        self.assertEqual((tool["name"], tool["inputSchema"]["properties"]["name"]["enum"]), ("check", ["unit"]))
        failed, passed = self.result(failed), self.result(passed)
        self.assertEqual((failed["status"], passed["status"]), ("failed", "passed"))
        self.assertIn("need two", failed["stdout_tail"])
        self.assertEqual((failed["final"], passed["final"]), (False, False))
        self.assertNotIn("AKIA" + "ABCDEFGHIJKLMNOP", json.dumps(failed))
        self.assertNotIn("GATE_ONLY", environment)
        state = self.state()
        self.assertEqual(state["tasks"]["work"]["attempts"], 1)
        # A passing check is no evidence. The verifier ran in the worktree and in the clean checkout.
        evidence = [a for a in state["artifacts"] if a["kind"] == "test_evidence"]
        self.assertEqual([e["content"].get("clean", False) for e in evidence], [False, True])
        self.assertEqual([e["status"] for e in self.events("native_check")], ["failed", "passed"])
        self.assertEqual([p.name for p in (self.home / "worktrees").iterdir()], [self.run_folder.name])
        self.assertIn('"unit"', self.calls()[0]["prompt"])

    def test_only_the_tasks_own_gates_can_run(self):
        marker = self.base / "other"
        other = self.make("other", paths=["other"], depends=["work"],
                          gates=[gate(f"open({str(marker)!r},'a').write('x')", "other", name="secret")])
        self.script(CLIENT + EDIT + f"before = pathlib.Path({str(marker)!r}).read_text()\nc = Client()\n"
                    "for arguments in (dict(name='secret'), dict(name=['id']), dict(), dict(name='unit', argv=['id'])):\n"
                    "    note(c.check(**arguments))\nnote(c.call('tools/call', name='shell', arguments=dict(name='unit')))\n"
                    f"assert pathlib.Path({str(marker)!r}).read_text() == before\n", "")
        self.cli("--plan", self.plan(self.task, other), code=2)
        *bad, shell = self.notes()
        self.assertEqual([n["result"]["isError"] for n in bad], [True] * 4)
        self.assertIn("error", shell)
        self.assertEqual(self.state()["tasks"]["work"]["status"], "SUCCEEDED")

    def test_agent_edits_during_a_check_are_never_reverted(self):
        started, go = self.base / "started", self.base / "go"
        # In the check, the gate rewrites and adds files while the agent edits the same ones.
        program = ("import os,pathlib,time\nif os.getcwd().endswith('.check'):\n"
                   "  open('app.py','w').write('gate');open('made','w');os.unlink('keep.py')\n"
                   f"  pathlib.Path({str(started)!r}).touch()\n"
                   f"  while not os.path.exists({str(go)!r}): time.sleep(.01)\n  raise SystemExit\n" + CHECK)
        self.script(CLIENT + "c = Client()\npathlib.Path('app.py').write_text('first')\n"
                    "c.send('tools/call', name='check', arguments=dict(name='unit'))\n"
                    f"while not os.path.exists({str(started)!r}): time.sleep(.01)\n" + EDIT +
                    f"pathlib.Path({str(go)!r}).touch()\nnote(c.receive())\n"
                    "note([pathlib.Path('app.py').read_text(), os.path.exists('made'), os.path.exists('keep.py')])\n")
        self.cli("--plan", self.plan(self.make("work", gates=[gate(program, "work")])), code=2)
        reply, files = self.notes()
        self.assertEqual(sorted(self.result(reply)["changed"]), ["app.py", "keep.py", "made"])
        self.assertEqual(files, ["value = 2\n", False, True])
        self.assertEqual(self.state()["tasks"]["work"]["status"], "SUCCEEDED")

    def test_check_uses_setup_and_ignores_edited_dependencies(self):
        (self.project / ".gitignore").write_text("deps/\n")
        self.commit()
        program = CHECK + ";assert open('deps/lib').read() == '1', 'edited dependency'"
        setup = python("import os;os.mkdir('deps');open('deps/lib','w').write('1')")
        self.script(CLIENT + EDIT + "pathlib.Path('deps/lib').write_text('2')\nnote(Client().check(name='unit'))\n"
                    "pathlib.Path('deps/lib').write_text('1')\n")
        self.cli("--plan", self.plan(self.make("work", gates=[gate(program, "work")]), setup=[setup]), code=2)
        self.assertEqual(self.result(self.notes()[0])["status"], "passed")

    def test_unfinished_check_stops_with_the_invocation(self):
        started = self.base / "started"
        program = ("import os,pathlib,time\nif os.getcwd().endswith('.check'):\n"
                   f"  pathlib.Path({str(started)!r}).touch();time.sleep(50)\n" + CHECK)
        self.script(CLIENT + EDIT + "Client().send('tools/call', name='check', arguments=dict(name='unit'))\n"
                    f"while not os.path.exists({str(started)!r}): time.sleep(.01)\n")
        begin = time.monotonic()
        self.cli("--plan", self.plan(self.make("work", gates=[gate(program, "work")])), code=2)
        self.assertLess(time.monotonic() - begin, 25)
        self.assertFalse(self.tree().with_name(self.run_folder.name + ".check").exists())

    def test_tasks_without_the_check_permission_get_no_server(self):
        for options in ({"tools": ["write"]}, {"requires": ["review"]}):
            with self.subTest(options):
                self.setUp()
                self.script(EDIT if "tools" in options else "")
                program = "pass"
                self.cli("--plan", self.plan(self.make("work", gates=[gate(program, "work")], **options)),
                         code=2 if "tools" in options else 0)
                self.assertFalse([a for a in self.calls()[0]["argv"] if "mcp-config" in a and "strict" not in a
                                  or "mcp_servers" in a])


class CodexCheckTests(NativeCheckTests):
    kind, reply = "codex", CODEX


class ProtocolTests(unittest.TestCase):
    def setUp(self):
        from adapters.checks import CheckServer
        self.seen = []

        def run(name, cancel):
            self.seen.append(name)
            return {"name": name, "status": "passed", "final": False}
        self.server = CheckServer(["unit", "it\u2019s"], run)
        self.server.__enter__()
        self.addCleanup(self.server.__exit__, None, None, None)

    def talk(self, *lines):
        """Everything passes through the relay process, as it does with a real CLI."""
        payload = "".join((line if isinstance(line, str) else json.dumps(line)) + "\n" for line in lines)
        result = subprocess.run(self.server.command, input=payload, capture_output=True, text=True, timeout=20)
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        return [json.loads(line) for line in result.stdout.splitlines()]

    def request(self, method, params=None, key=1):
        return {"jsonrpc": "2.0", "id": key, "method": method, "params": params or {}}

    def test_handshake_clients(self):
        for asked, answered in (("2025-06-18", "2025-06-18"), ("2025-11-25", "2025-11-25"), ("1999-01-01", "2025-11-25")):
            reply, = self.talk(self.request("initialize", {"protocolVersion": asked}))
            self.assertEqual(reply["result"]["protocolVersion"], answered)
            self.assertEqual(reply["result"]["capabilities"], {"tools": {}})
        replies = self.talk({"jsonrpc": "2.0", "method": "notifications/initialized"}, self.request("ping", key="p"),
                            self.request("resources/list", key=3))
        self.assertEqual(replies[0], {"jsonrpc": "2.0", "id": "p", "result": {}})
        self.assertEqual(replies[1]["error"]["code"], -32601)

    def test_stateless_clients(self):
        def meta(version):
            return {"_meta": {"io.modelcontextprotocol/protocolVersion": version}}
        found, tools, refused = self.talk(self.request("server/discover", meta("2026-07-28")),
                                          self.request("tools/list", meta("2026-07-28")),
                                          self.request("tools/list", meta("2030-01-01")))
        self.assertIn("2026-07-28", found["result"]["supportedVersions"])
        for reply in (found, tools):
            self.assertEqual(reply["result"]["resultType"], "complete")
            self.assertLessEqual({"ttlMs", "cacheScope"}, reply["result"].keys())
        self.assertEqual(refused["error"]["code"], -32022)
        self.assertEqual(refused["error"]["data"]["requested"], "2030-01-01")

    def test_malformed_input_never_runs_a_gate(self):
        replies = self.talk("not json", "[]", '"text"', '{"id": 1}', {"id": 2, "method": "tools/call", "params": []},
                            {"id": 3, "method": "tools/call", "params": {"name": "check", "arguments": "unit"}},
                            {"method": "tools/call", "params": {"name": "check", "arguments": {"name": "unit"}}})
        self.assertEqual(self.seen, [])
        self.assertTrue(all("error" in r or r["result"].get("isError") for r in replies))
        call = self.request("tools/call", {"name": "check", "arguments": {"name": "it\u2019s"}})
        self.assertFalse(self.talk(call)[0]["result"]["isError"])
        self.assertEqual(self.seen, ["it\u2019s"])

    def test_socket_is_private_and_removed(self):
        path = self.server.command[-1]
        self.assertEqual(os.stat(os.path.dirname(path)).st_mode & 0o777, 0o700)
        idle = socket.socket(socket.AF_UNIX)
        self.addCleanup(idle.close)
        idle.connect(path)
        begin = time.monotonic()
        self.server.__exit__(None, None, None)
        self.assertLess(time.monotonic() - begin, 5)  # A connected client cannot hold the run open.
        self.assertFalse(os.path.exists(os.path.dirname(path)))
        self.assertNotIn("check-server", [t.name for t in threading.enumerate()])
        self.assertNotEqual(subprocess.run([*self.server.command], input=b"", capture_output=True).returncode, 0)
