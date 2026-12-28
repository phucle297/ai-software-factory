"""Record independent gate executions against a stable project snapshot."""

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import stat
import time

from .process import command, duration, run
from .security import redact, tail

TAIL = 8 << 10
_RAW = 64 << 10


class _Stream:
    """Digest everything, keep only enough of the end to redact a readable tail."""

    def __init__(self):
        self.digest, self.raw, self.cut = hashlib.sha256(), b"", False

    def update(self, data):
        self.digest.update(data)
        self.raw += data
        if len(self.raw) > _RAW:
            self.raw, self.cut = self.raw[-_RAW:], True

    def text(self):
        raw = self.raw
        if self.cut:
            # The cut can fall inside a secret that no longer matches. Drop that fragment.
            line = raw.find(b"\n") + 1
            raw = raw[line if 0 < line <= _RAW // 2 else _RAW // 2:]
        return tail(redact(raw.decode("utf-8", "replace")), TAIL)


def _raise(error):
    raise error


def _snapshot(project):
    digest = hashlib.sha256()
    remaining = 256 << 20
    entries = 0
    deadline = time.monotonic() + 10
    try:
        for root, dirs, files, fd in os.fwalk(project, onerror=_raise):
            dirs[:] = sorted(d for d in dirs if d not in (".git", "__pycache__"))
            for name in dirs + sorted(files):
                entries += 1
                if entries > 25000 or time.monotonic() > deadline:
                    return None
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                path = os.path.relpath(os.path.join(root, name), project)
                digest.update(os.fsencode(path) + b"\0" + str(info.st_mode).encode() + b"\0")
                if stat.S_ISLNK(info.st_mode):
                    digest.update(os.fsencode(os.readlink(name, dir_fd=fd)) + b"\0")
                elif stat.S_ISREG(info.st_mode):
                    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                    with os.fdopen(os.open(name, flags, dir_fd=fd), "rb") as f:
                        contents = hashlib.sha256()
                        while block := f.read(65536):
                            remaining -= len(block)
                            if remaining < 0 or time.monotonic() > deadline:
                                return None
                            contents.update(block)
                        digest.update(contents.digest())
                elif not stat.S_ISDIR(info.st_mode):
                    return None
        return digest.hexdigest()
    except (OSError, RecursionError):
        return None


def _gates(task):
    criteria = task.get("acceptance")
    gates = task.get("gates", [])
    if (not isinstance(criteria, list) or not criteria or
            not all(isinstance(c, str) and c.strip() for c in criteria)
            or not isinstance(gates, list)):
        raise ValueError("invalid verification contract")
    names = set()
    for gate in gates:
        if (not isinstance(gate, dict) or gate.keys() - {"name", "argv", "covers", "critical"}
                or not isinstance(gate.get("name"), str) or not gate["name"].strip()
                or gate["name"] in names or type(gate.get("critical", True)) is not bool
                or not isinstance(gate.get("covers", []), list)
                or any(c not in criteria for c in gate.get("covers", []))):
            raise ValueError("invalid verification gate")
        names.add(gate["name"])
        command(gate.get("argv"))
    return gates


class Verifier:
    def __init__(self, project: Path, *, required=None):
        self.project = project.resolve(strict=True)
        self.required = ({"high": {"security", "review"}} if required is None else required)

    def current(self, evidence):
        return (evidence.get("status") == "VERIFIED" and bool(evidence.get("checks"))
                and bool(evidence.get("snapshot")) and evidence["snapshot"] == _snapshot(self.project))

    def _execute(self, gate, timeout, cancel):
        streams = {key: _Stream() for key in ("stdout", "stderr")}
        check = {
            "name": gate["name"], "covers": gate.get("covers", []),
            "critical": gate.get("critical", True),
            "argv_sha256": hashlib.sha256(json.dumps(gate["argv"]).encode()).hexdigest(),
            "started": datetime.now(timezone.utc).isoformat(),
            "exit_code": None,
        }
        start = time.monotonic()
        try:
            if timeout <= 0:
                raise ValueError("verification batch timed out")
            check["exit_code"] = run(gate["argv"], cwd=self.project, timeout=timeout,
                                     cancel=cancel, consume=lambda key, data: streams[key].update(data))
        except ValueError as exc:
            check["reason"] = str(exc)
        check["elapsed_ms"] = round((time.monotonic() - start) * 1000)
        check["status"] = "passed" if check["exit_code"] == 0 else "failed"
        for key, stream in streams.items():
            check[key + "_sha256"] = stream.digest.hexdigest()
            check[key + "_tail"] = stream.text()
        return check

    def verify(self, task, *, cancel=None):
        gates = _gates(task)
        result = {"status": "UNVERIFIED", "checks": [], "critical": False, "snapshot": None}
        if not gates:
            return dict(result, reason="no gates")
        before = _snapshot(self.project)
        if not before:
            return dict(result, reason="cannot snapshot project")
        deadline = time.monotonic() + duration(task.get("timeout", 600))
        passed, covered = set(), set()
        for gate in gates:
            if cancel is not None and cancel.is_set():
                return dict(result, reason="cancelled")
            check = self._execute(gate, deadline - time.monotonic(), cancel)
            result["checks"].append(check)
            if check["status"] == "passed":
                passed.add(check["name"])
                covered.update(check["covers"])
            elif check["critical"]:
                result["critical"] = True
        required = set(self.required.get(task.get("risk", "normal"), ()))
        result["missing_gates"] = sorted(required - passed)
        result["uncovered"] = sorted(set(task["acceptance"]) - covered)
        if cancel is not None and cancel.is_set():
            return dict(result, reason="cancelled")
        if result["critical"]:
            return dict(result, status="FAILED")
        if before != _snapshot(self.project):
            return dict(result, reason="project changed while checking")
        result["snapshot"] = before
        if result["missing_gates"] or result["uncovered"] or len(passed) != len(gates):
            return dict(result, status="PARTIALLY_VERIFIED")
        return dict(result, status="VERIFIED")
