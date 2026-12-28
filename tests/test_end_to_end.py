"""A real repository task from plan to commit, through the installed entry point."""
import json
import os
import sys

from tests.gitproject import GitProject, gate, python

FILES = 25_001
# Reads the file, guesses wrong, then derives the right edit from the failure it is shown.
WORKER = r"""import json,re,sys
request = json.load(sys.stdin)
sections = request['context']['sections']
failure, results = sections.get('failure'), sections['tool_outputs']
def tool(name, **args): return {'status': 'tool', 'summary': name, 'output': {'name': name, 'args': args}}
last = results[-1]['content'] if results else {}
if failure is None:
    if not results: reply = tool('read', path='src/prices.py')
    elif last['name'] == 'read':
        assert 'RATE = 1' in last['result']['content']
        reply = tool('edit', path='src/prices.py', old='RATE = 1', new='RATE = 2')
    else: reply = {'status': 'ok', 'summary': 'Changed the rate', 'output': {}}
else:
    assert failure['untrusted'] is True
    wanted = re.search(r'expected RATE (\d+)', failure['checks'][0]['stderr_tail']).group(1)
    if last.get('result', {}).get('replaced'):
        reply = {'status': 'ok', 'summary': 'Used the rate from the failure', 'output': {}}
    else: reply = tool('edit', path='src/prices.py', old='RATE = 2', new='RATE = ' + wanted)
print(json.dumps(reply))
"""


class EndToEndTests(GitProject):
    def contents(self):
        tracked = {name: (self.project / name).read_bytes() for name in self.git("ls-files").splitlines()}
        ignored = sorted(entry.name for entry in os.scandir(self.project / "vendor"))
        return tracked, ignored, self.git("rev-parse", "HEAD"), self.git("symbolic-ref", "HEAD"), \
            self.git("status", "--porcelain")

    def test_failed_attempt_is_repaired_approved_once_and_committed(self):
        (self.project / ".gitignore").write_text("vendor/\n")
        base = self.commit(src__prices_py="# Prices\nRATE = 1\n", tests__check_py="original\n")
        (self.project / "vendor").mkdir()
        for i in range(FILES):
            os.close(os.open(self.project / f"vendor/{i}", os.O_CREAT | os.O_WRONLY))
        before = self.contents()
        self.assertGreater(len(before[1]), 25_000)
        config = json.loads((self.home / "harness.json").read_text())
        config["runtimes"]["worker"]["argv"] = [sys.executable, "-I", "-c", WORKER]
        (self.home / "harness.json").write_text(json.dumps(config))
        program = ("import os,sys;sys.path.insert(0,'src');import prices\n"
                   f"assert len(os.listdir('vendor')) == {FILES}\n"
                   "if prices.RATE != 7: sys.exit(f'expected RATE 7, got {prices.RATE}')")
        check = gate(program, "Use the current rate")
        # Two same-size edits within a second would otherwise reuse the first attempt's bytecode.
        check["argv"].insert(1, "-B")
        task = {"id": "rate", "objective": "Use the current rate", "tools": ["read", "edit"], "paths": ["src"],
                "protected_paths": ["tests"], "gates": [check]}
        install = f"import os;os.mkdir('vendor')\nfor i in range({FILES}): open(f'vendor/{{i}}','w').close()"

        blocked = self.cli("--plan", self.plan(task, setup=[python(install)]), code=2)
        state = self.state()
        self.assertEqual(state["tasks"]["rate"]["attempts"], 2)
        evidence = [a["content"] for a in state["artifacts"] if a["kind"] == "test_evidence"]
        self.assertEqual([e["status"] for e in evidence], ["FAILED", "VERIFIED", "VERIFIED"])
        self.assertEqual([e.get("clean", False) for e in evidence], [False, False, True])
        self.assertIn("expected RATE 7, got 2", evidence[0]["checks"][0]["stderr_tail"])
        self.assertEqual(state["approvals"], [])
        branch = state["worktree"]["branch"]
        self.assertEqual(self.git("rev-parse", branch), base)

        done = self.approve(blocked)
        self.assertEqual(done["status"], "SUCCEEDED")
        self.assertEqual(len(self.state()["approvals"]), 1)
        self.assertEqual(len(self.events("delivery_approval_required")), 1)
        self.assertFalse(self.events("approval_required"))
        self.assertEqual(branch, "aisf/" + blocked["id"])
        self.assertEqual(self.git("rev-parse", branch), done["delivery"]["commit"])
        self.assertEqual(self.git("rev-parse", branch + "^"), base)
        self.assertEqual(self.git("diff", "--name-only", base, branch), "src/prices.py")
        self.assertEqual(self.git("show", branch + ":src/prices.py"), "# Prices\nRATE = 7")
        self.assertEqual(self.contents(), before)
