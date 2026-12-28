"""Record independent gate executions against a stable project snapshot."""

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import stat
import time

from .ports import ToolError
from .process import LaunchError, command, duration, run
from .security import is_protected, printable, redact, tail
from .workspace import UNTRACKED, Git, summarize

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


# Files, bytes and seconds per scan. Git scans skip ignored files, so they can be larger.
PLAIN_LIMITS = (25_000, 256 << 20, 10)
GIT_LIMITS = (200_000, 2 << 30, 60)


def _raise(error):
    raise error


class _Scan:
    """Map each path to a digest of its mode and content without following links."""

    def __init__(self, limits):
        self.files, self.bytes, self.seconds = limits
        self.deadline = time.monotonic() + self.seconds
        self.size, self.entries = 0, {}

    def _check(self):
        for exceeded, limit in ((len(self.entries) > self.files, f"{self.files} files"),
                                (self.size > self.bytes, f"{self.bytes} bytes"),
                                (time.monotonic() > self.deadline, f"{self.seconds} seconds")):
            if exceeded:
                raise ValueError(f"snapshot limit exceeded: more than {limit}")

    def put(self, path, value):
        self.entries[path] = value
        self._check()

    def add(self, path, name, fd=None):
        info = os.stat(name, dir_fd=fd, follow_symlinks=False)
        contents = hashlib.sha256()
        if stat.S_ISLNK(info.st_mode):
            contents.update(os.fsencode(os.readlink(name, dir_fd=fd)))
        elif stat.S_ISREG(info.st_mode):
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            with os.fdopen(os.open(name, flags, dir_fd=fd), "rb") as f:
                while block := f.read(65536):
                    self.size += len(block)
                    self._check()
                    contents.update(block)
        elif not stat.S_ISDIR(info.st_mode):
            raise ValueError(f"cannot snapshot special file {printable(path)}")
        self.put(path, f"{info.st_mode:o} {contents.hexdigest()}")


def _walk(project):
    scan = _Scan(PLAIN_LIMITS)
    for root, dirs, files, fd in os.fwalk(project, onerror=_raise):
        dirs[:] = sorted(d for d in dirs if d not in (".git", "__pycache__"))
        for name in dirs + sorted(files):
            scan.add(os.path.relpath(os.path.join(root, name), project), name, fd)
    return scan.entries


def _tracked(project, git, nested=False):
    """Tracked files plus untracked files that git does not ignore. nested tolerates new repositories."""
    scan = _Scan(GIT_LIMITS)
    folders = {"": True}

    def real(folder):
        # A path below a link belongs to another tree. Git treats the tracked file as deleted.
        if folder not in folders:
            full = project / folder
            folders[folder] = (real(os.path.dirname(folder)) and full.is_dir() and not full.is_symlink())
        return folders[folder]

    modules = {}
    listed = git.names("ls-files", "-z", *UNTRACKED)
    for entry in git.names("ls-files", "-z", "--stage"):
        meta, path = entry.split("\t", 1)
        listed.append(path)
        if meta.startswith("160000 "):
            modules[path] = meta.split()[1]
    for path in listed:
        full = project / path
        if path.endswith("/"):
            if nested:
                scan.put(path, "nested repository")
                continue
            raise ValueError(f"nested git repositories are not supported: {printable(path)}")
        if not real(os.path.dirname(path)) or not os.path.lexists(full) or (
                path not in modules and full.is_dir() and not full.is_symlink()):
            scan.put(path, "deleted")
        elif path in modules:
            scan.put(path, _submodule(full, path, modules[path]))
        else:
            scan.add(path, full)
    return scan.entries


def _submodule(full, path, commit):
    if full.is_symlink() or not full.is_dir() or not any(full.iterdir()):
        return "unpopulated"
    git = Git(full)
    if (not os.path.lexists(full / ".git") or git.text("rev-parse", "HEAD") != commit
            or git.names("status", "--porcelain", "-z")):
        raise ValueError(f"changes in submodule {printable(path)} are not supported")
    return commit


def _snapshot(project, git=None, nested=False):
    try:
        return _tracked(project, git, nested) if git else _walk(project)
    except (OSError, RecursionError) as error:
        raise ValueError(f"cannot snapshot project: {error.strerror if isinstance(error, OSError) else error}") from None


def _digest(entries):
    digest = hashlib.sha256()
    for path in sorted(entries):
        digest.update(os.fsencode(path) + b"\0" + entries[path].encode() + b"\0")
    return digest.hexdigest()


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


def _changed(before, after):
    return sorted(path for path in before.keys() | after.keys() if before.get(path) != after.get(path))


class Verifier:
    def __init__(self, project: Path, *, required=None, git=None, prefix=(), env=None, isolated=False):
        self.project = project.resolve(strict=True)
        self.git = git or (Git(self.project) if os.path.lexists(self.project / ".git") else None)
        self.prefix = command(list(prefix)) if prefix else []  # Trusted wrapper, such as a container.
        self.isolated = isolated  # The caller restores the tree afterwards, so new files are harmless.
        self.env = dict(env or {})  # Added to the minimal default environment.
        self.required = ({"high": {"security", "review"}} if required is None else required)

    def at(self, project, git):
        """The same gates and settings in another worktree whose contents the caller controls."""
        return Verifier(project, required=self.required, git=git, prefix=self.prefix, env=self.env, isolated=True)

    def current(self, evidence):
        if evidence.get("status") != "VERIFIED" or not evidence.get("checks") or not evidence.get("snapshot"):
            return False
        try:
            return evidence["snapshot"] == _digest(_snapshot(self.project, self.git))
        except ValueError:
            return False  # The recheck reports the reason.

    def _execute(self, gate, timeout, cancel):
        argv = [*self.prefix, *gate["argv"]]
        streams = {key: _Stream() for key in ("stdout", "stderr")}
        check = {
            "name": gate["name"], "covers": gate.get("covers", []),
            "critical": gate.get("critical", True),
            "argv_sha256": hashlib.sha256(json.dumps(argv).encode()).hexdigest(),
            "started": datetime.now(timezone.utc).isoformat(),
            "exit_code": None,
        }
        start = time.monotonic()
        try:
            if timeout <= 0:
                raise ValueError("verification batch timed out")
            check["exit_code"] = run(argv, cwd=self.project, timeout=timeout,
                                     cancel=cancel, env=self.env,
                                     consume=lambda key, data: streams[key].update(data))
        except ValueError as exc:
            check["reason"] = str(exc)
            check["launch_failed"] = isinstance(exc, LaunchError)
        check["elapsed_ms"] = round((time.monotonic() - start) * 1000)
        check["status"] = "passed" if check["exit_code"] == 0 else "failed"
        for key, stream in streams.items():
            check[key + "_sha256"] = stream.digest.hexdigest()
            check[key + "_tail"] = stream.text()
        if check["exit_code"] in (126, 127):  # What a shell or wrapper reports for an unusable command.
            detail = tail(check["stderr_tail"].strip(), 300)
            check.update(launch_failed=True, reason=f"exited with status {check['exit_code']}"
                                                    + (f": {detail}" if detail else ""))
        return check

    def _effects(self, before):
        """Return (all, created) paths that differ now. Created ones are new and unknown to HEAD."""
        paths = _changed(before, _snapshot(self.project, self.git, nested=self.isolated))
        created = {path for path in paths if self.isolated and path not in before}
        if created:
            created -= set(self.git.names("ls-tree", "-r", "-z", "--name-only", "HEAD"))
        return paths, created

    @staticmethod
    def _unusable(check):
        return (f"gate {check['name']}: {check['reason']}. This is a problem with the command, not with the "
                "work. Fix the command, its file mode or gate_env in harness.json, then resume")

    def preflight(self, tasks, *, cancel=None):
        """Run each distinct command once. Return why one cannot run at all, or None. Results are ignored."""
        seen = set()
        for task in tasks:
            for gate in [*_gates(task), *task.get("delegation_gates", [])]:
                if tuple(gate["argv"]) in seen or cancel is not None and cancel.is_set():
                    continue
                seen.add(tuple(gate["argv"]))
                check = self._execute(gate, duration(task.get("timeout", 600)), cancel)
                if check.get("launch_failed"):
                    return self._unusable(check)
        return None

    def check(self, task, name, *, cancel=None):
        """Give a worker early feedback from one of its own gates. This is never evidence."""
        gates = {gate["name"]: gate for gate in _gates(task)}
        if name not in gates:
            raise ToolError(f"unknown gate, choose one of {sorted(gates)}")
        try:
            before = _snapshot(self.project, self.git)
            check = self._execute(gates[name], duration(task.get("timeout", 600)), cancel)
            changed, _ = self._effects(before)
        except ValueError as exc:
            raise ToolError(str(exc)) from None
        protected = [path for path in changed if is_protected(task, path)]
        if protected:
            raise ValueError("a gate changed protected paths: " + summarize(protected))
        kept = ("name", "status", "exit_code", "reason", "stdout_tail", "stderr_tail")
        return dict({k: check[k] for k in kept if k in check}, final=False,
                    changed=[printable(path) for path in changed[:50]])

    def verify(self, task, *, cancel=None):
        gates = _gates(task)
        result = {"status": "UNVERIFIED", "checks": [], "critical": False, "snapshot": None}
        if not gates:
            return dict(result, reason="no gates")
        try:
            before = _snapshot(self.project, self.git)
        except ValueError as exc:
            return dict(result, reason=str(exc))
        deadline = time.monotonic() + duration(task.get("timeout", 600))
        passed, covered = set(), set()
        for gate in gates:
            if cancel is not None and cancel.is_set():
                return dict(result, reason="cancelled")
            check = self._execute(gate, deadline - time.monotonic(), cancel)
            result["checks"].append(check)
            if check.get("launch_failed"):
                return dict(result, reason=self._unusable(check))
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
        try:
            paths, created = self._effects(before)
        except ValueError as exc:
            return dict(result, status="FAILED" if result["critical"] else "UNVERIFIED", reason=str(exc))
        result["created"] = [printable(path) for path in sorted(created)[:50]]
        changed = [path for path in paths if path not in created]
        if changed:
            result["changed"] = [printable(path) for path in changed[:50]]
            result["reason"] = "project changed while checking: " + summarize(changed)
        # A new file here could change how a later gate behaves, for example tests/conftest.py.
        protected = [path for path in paths if is_protected(task, path)]
        if protected:
            return dict(result, status="FAILED",
                        reason="a gate changed protected paths: " + summarize(protected))
        if result["critical"]:
            return dict(result, status="FAILED")
        if changed:
            return result
        result["snapshot"] = _digest(before)
        if result["missing_gates"] or result["uncovered"] or len(passed) != len(gates):
            return dict(result, status="PARTIALLY_VERIFIED")
        return dict(result, status="VERIFIED")
