"""Deterministic external worker for the offline command adapter example."""
import json
import sys

request = json.load(sys.stdin)
sections = request["context"]["sections"]
if sections.get("tool_outputs"):
    result = {"status": "ok", "summary": "Submitted the greeting for verification.", "output": {}}
else:
    result = {
        "status": "tool", "summary": "Create the greeting.",
        "output": {"name": "write", "args": {"path": "greeting.txt", "content": "Hello, harness!\n"}},
    }
print(json.dumps(result))
