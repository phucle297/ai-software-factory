#!/usr/bin/env python3
"""CLI composition root. Only this layer chooses concrete adapters."""
import argparse
from datetime import datetime, timezone
from functools import partial
import json
import os
from pathlib import Path
import re
import shlex
import signal
import sqlite3
import sys
import tempfile
import threading

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from adapters.command import CommandRuntime
from adapters.fake import FakeRuntime
from adapters.native import ClaudeRuntime, CodexRuntime
from harness.artifacts import Artifacts
from harness.context import Context
from harness.engine import Engine, new_state
from harness.memory import Memory
from harness.models import Models
from harness.security import Tools, check_secrets
from harness.storage import Store
from harness.verification import Verifier
from harness.process import command
from harness.workspace import Workspace, base_commit, plan_worktree, repository


CAPABILITIES = {
    "pm": ["plan"], "researcher": ["research"], "architect": ["design"],
    "swe": ["implement"], "qa": ["test"], "reviewer": ["review"],
    "devops": ["operations"], "orchestrator": ["coordinate"],
}
NATIVE = {"claude": ClaudeRuntime, "codex": CodexRuntime}
# Only the implementer can change files. A check runs the task's own gates.
EXTRA_TOOLS = {"swe": ["write", "edit", "check"], "qa": ["check"]}


def definitions():
    for name, capabilities in CAPABILITIES.items():
        yield {"id": name, "capabilities": capabilities,
               "instructions": (ROOT / "agents" / f"{name}.md").read_text(),
               "tools": ["read", "list", "grep", *EXTRA_TOOLS.get(name, [])]}


def _unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate JSON key")
    return fields


def read_object(path):
    data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique_fields)
    if not isinstance(data, dict):
        raise ValueError(f"{path} must contain an object")
    return data


def settings(home, demo):
    if demo:
        return {
            "runtimes": {"local": {"argv": [sys.executable, "-I", str(ROOT / "examples/worker.py")]}},
            "models": [{"id": "offline", "provider": "example", "context_window": 16384,
                        "features": ["structured", "tools"], "input_price": 0, "output_price": 0}],
        }
    path = home / "harness.json"
    if not path.is_file():
        raise ValueError(f"configure {path} first or use --demo for an isolated local run")
    config = read_object(path)
    check_secrets(config)
    if config.keys() - {"runtimes", "models", "context", "parallel_tokens", "parallel_cost",
                      "gate_prefix", "gate_env"}:
        raise ValueError("unknown configuration fields")
    if not config.get("models") or not isinstance(config.get("runtimes"), dict) or not config["runtimes"]:
        raise ValueError("configure a nonempty model list and runtime map")
    if "gate_prefix" in config:
        command(config["gate_prefix"])
    gate_environment(config)
    return config


def gate_environment(config):
    """Resolve gate_env against this process. Set values win over inherited ones."""
    spec = config.get("gate_env", {})
    if not isinstance(spec, dict) or spec.keys() - {"pass", "set"}:
        raise ValueError("gate_env accepts only pass and set")
    inherit, fixed = spec.get("pass", []), spec.get("set", {})
    if (not isinstance(inherit, list) or not isinstance(fixed, dict)
            or not all(isinstance(name, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name)
                       for name in [*inherit, *fixed])
            or not all(isinstance(value, str) and "\0" not in value for value in fixed.values())):
        raise ValueError("gate_env needs a list of variable names in pass and text values in set")
    return {**{name: os.environ[name] for name in inherit if name in os.environ}, **fixed}


def compose(store, home, state, config, workspace=None, cancel=None):
    runtimes, skipped = {}, set()
    for name, spec in config["runtimes"].items():
        if not name.strip() or not isinstance(spec, dict):
            raise ValueError("expected named runtime definitions")
        if spec == {"type": "fake"}:
            runtimes[name] = FakeRuntime()
        elif spec.get("type") in NATIVE:
            if workspace is None:
                skipped.add(name)
                continue
            options = {key: value for key, value in spec.items() if key != "type"}
            runtimes[name] = NATIVE[spec["type"]](cwd=workspace.root, **options)
        else:
            runtimes[name] = CommandRuntime(**spec)
    if skipped and (not runtimes or any(t.get("runtime") in skipped for t in state["tasks"].values())):
        raise ValueError(f"runtimes {sorted(skipped)} edit files directly and need a git project")
    project = workspace.root if workspace else Path(state["project"])
    git = workspace.git if workspace else None
    verifier = Verifier(project, git=git, prefix=config.get("gate_prefix", ()),
                        env=gate_environment(config), isolated=workspace is not None)
    tools = Tools(project, isolated=workspace.ignores if workspace else None, git=git,
                  check=partial(verifier.check, cancel=cancel))
    policy = (ROOT / "PHILOSOPHY.md").read_text()
    return Engine(store, runtimes, Models(config["models"]), Context(**config.get("context", {})),
                  Memory(home / "memory.sqlite3"), Artifacts(), tools, verifier,
                  list(definitions()), workers=state["workers"], system=policy,
                  parallel_tokens=config.get("parallel_tokens"), parallel_cost=config.get("parallel_cost"),
                  workspace=workspace)


def decompose(goal, check):
    """Only explicit checklist boundaries create multiple tasks."""
    item = re.compile(r"^[ \t]*[-*] \[ \] +(.+)$", re.MULTILINE)
    items = item.findall(goal)
    shared = item.sub("", goal).strip()
    tasks = []
    for i, objective in enumerate(items or [goal], 1):
        task = {"id": f"step-{i}", "objective": objective,
                "depends": [f"step-{i-1}"] if i > 1 else []}
        if items and shared:
            task["project_context"] = [shared]
        if check:
            task["gates"] = [{"name": "acceptance", "argv": check, "covers": [objective]}]
        tasks.append(task)
    return tasks


def demo_plan():
    criterion = "greeting.txt contains the requested greeting"
    check = "from pathlib import Path; assert Path('greeting.txt').read_text() == 'Hello, harness!\\n'"
    return "Write a greeting", [
        {"id": "greet", "objective": "Create greeting.txt", "acceptance": [criterion],
         "paths": ["greeting.txt"], "tools": ["write"],
         "gates": [{"name": "unit", "argv": [sys.executable, "-I", "-c", check],
                    "covers": [criterion]}]}]


def intake(args, home):
    setup = []
    if args.demo:
        goal, tasks = demo_plan()
    elif args.plan:
        plan = read_object(args.plan)
        if set(plan) - {"setup"} != {"goal", "tasks"}:
            raise ValueError("plan requires goal and tasks, with optional setup")
        goal, tasks, setup = plan["goal"], plan["tasks"], plan.get("setup", [])
        if not isinstance(setup, list):
            raise ValueError("setup must be a list of argument arrays")
        setup = [command(argv) for argv in setup]
    else:
        goal = args.file.read_text(encoding="utf-8") if args.file else args.goal
        tasks = decompose(goal, args.check)
    if not isinstance(goal, str) or not goal.strip() or not isinstance(tasks, list) or not tasks:
        raise ValueError("a goal and nonempty task list are required")
    check_secrets([goal, tasks, setup])
    for task in tasks:
        if not isinstance(task, dict):
            raise ValueError("expected task objects")
        for key in ("model", "runtime", "timeout"):
            if getattr(args, key) is not None:
                task[key] = getattr(args, key)
        if not task.get("gates"):
            raise ValueError("provide --check JSON_ARGV or specify gates for each task in --plan")
    config = settings(home, args.demo)
    project = (args.project or Path.cwd()).resolve()
    base = None
    if not args.demo:
        if not project.is_dir():
            raise ValueError("project must be an existing directory")
        if project.is_relative_to(home) or home.is_relative_to(project):
            raise ValueError("keep the project and harness home in separate directories")
        if repository(project):
            base = base_commit(project)
        elif setup:
            raise ValueError("setup needs a git project")
    runs = home / "runs"
    runs.mkdir(parents=True, exist_ok=True)
    prefix = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ-")
    run = Path(tempfile.mkdtemp(prefix=prefix, dir=runs))
    if args.demo:
        project = run / "work"
        project.mkdir()
    state = new_state(run.name, str(project), goal, tasks)
    state.update(workers=args.workers or 1, demo=args.demo, setup=setup)
    if base:
        state["worktree"] = plan_worktree(home, run.name, base)
    return run, state, config


def describe(state):
    pending = []
    usage = {}
    for task in state["tasks"].values():
        usage[task["id"]] = dict(input_tokens=task["input_tokens"], output_tokens=task["output_count"],
                                 cost=task["cost"], estimated=task.get("estimated", False),
                                 cost_estimated=task.get("cost_estimated", False))
        if task["status"] == "BLOCKED":
            approval = task.get("approval")
            pending.append({"task": task["id"], "reason": task.get("reason"),
                            "approval_id": approval["id"] if approval else None,
                            "tool": approval["call"]["name"] if approval else None})
    final, delivery = state.get("final"), None
    if final and not final["approved"]:
        pending.append(dict({key: final[key] for key in ("tree", "diff", "diff_sha256", "files",
                                                          "dependency_changes", "deletions",
                                                          "possible_credentials")},
                            task=None, reason="approve the final diff", approval_id=final["id"], tool=None))
    elif final and final.get("commit"):
        branch = state["worktree"]["branch"]
        delivery = {"branch": branch, "commit": final["commit"], "worktree": state["worktree"]["path"],
                    "merge_command": shlex.join(["git", "-C", state["project"], "merge", branch])}
    return {"id": state["id"], "status": state["status"], "report": state.get("report"),
            "blocked": state.get("blocked"), "delivery": delivery,
            "pending": pending, "usage": usage, "dead_letters": state.get("dead_letters", [])}


def read_run(store):
    state = store.load()
    if type(state.get("demo")) is not bool or type(state.get("workers")) is not int:
        raise ValueError("expected a CLI run with execution settings")
    return state


def main(argv):
    if argv[:1] == ["handoff"]:
        from scripts.handoff import validate_file
        return validate_file(argv[1:])
    parser = argparse.ArgumentParser(description="Run a harness goal or inspect durable results.")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("goal", nargs="?")
    source.add_argument("--file", type=Path, help="UTF-8 goal, optionally with unchecked Markdown items")
    source.add_argument("--plan", type=Path, help="trusted JSON graph including verification commands")
    source.add_argument("--demo", action="store_true", help="offline subprocess example in a new work directory")
    source.add_argument("--resume", type=Path, metavar="RUN")
    source.add_argument("--report", type=Path, metavar="RUN", help="print saved JSON without executing work")
    parser.add_argument("--project", type=Path)
    parser.add_argument("--model")
    parser.add_argument("--runtime")
    parser.add_argument("--workers", type=int)
    parser.add_argument("--timeout", type=float)
    parser.add_argument("--check", type=json.loads, help="trusted JSON argument array for a goal's acceptance check")
    parser.add_argument("--task", dest="task_id", metavar="ID", help="select which blocked task to answer")
    response = parser.add_mutually_exclusive_group()
    response.add_argument("--answer", help="respond to a blocked worker on resume")
    response.add_argument("--approve", metavar="ID", help="approve exactly one pending tool request on resume")
    args = parser.parse_args(argv)
    if (args.approve is not None or args.answer is not None) and not args.resume:
        parser.error("responses require --resume")
    if args.task_id is not None and not args.answer:
        parser.error("--task requires --answer")
    if args.answer:
        check_secrets(args.answer)
    if args.workers is not None and not 1 <= args.workers <= 64:
        parser.error("--workers must be between 1 and 64")
    if args.check is not None and (args.goal is None and not args.file):
        parser.error("--check is for a goal or --file")
    if (args.resume or args.report or args.demo) and any(
            v is not None for v in (args.workers, args.model, args.runtime, args.project, args.timeout)):
        parser.error("run overrides are for new goals or plans")
    home = Path(os.environ.get("FACTORY_HOME", Path.home() / ".config/aisf")).resolve()
    if args.resume or args.report:
        run = (args.resume or args.report).resolve()
        if run.parent != (home / "runs").resolve() or not run.is_dir():
            parser.error("select a run directory from this harness home")
        store = Store(run)
        state = read_run(store)
        if args.report:
            print(json.dumps(describe(state), indent=2))
            return 0
    else:
        run, state, config = intake(args, home)
        store = Store(run)
    print(f"Run artifacts: {run}", file=sys.stderr)
    cancel = threading.Event()
    for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(signum, lambda *_: cancel.set())
    project = state["project"]
    with store.locked(project, home):
        if args.resume:
            state = read_run(store)
            if state["project"] != project:
                raise ValueError("run project changed while acquiring lock")
        if state["status"] in ("SUCCEEDED", "FAILED") and (args.approve or args.answer):
            raise ValueError("cannot respond to a terminal run")
        if state["status"] not in ("SUCCEEDED", "FAILED"):
            if args.resume:
                config = settings(home, state["demo"])
            if not args.resume:
                store.save(state)
            workspace = None
            if state["worktree"]:
                workspace = Workspace(state, run, gate_environment(config))
                try:
                    workspace.prepare(lambda: store.save(state), cancel)
                except ValueError:
                    if cancel.is_set():
                        return 130
                    raise
            engine = compose(store, home, state, config, workspace, cancel)
            state = engine.run(state, answer=args.answer, approve=args.approve, cancel=cancel,
                               task_id=args.task_id)
        result = describe(state)
        print(json.dumps(result, indent=2))
        if result["delivery"]:
            print(f"Committed to {result['delivery']['branch']}. To merge it yourself, run:\n"
                  f"  {result['delivery']['merge_command']}", file=sys.stderr)
        return {"SUCCEEDED": 0, "BLOCKED": 2, "CANCELLED": 130}.get(state["status"], 1)


if __name__ == "__main__":
    os.umask(0o077)
    try:
        sys.exit(main(sys.argv[1:]))
    except KeyboardInterrupt:
        sys.exit(130)
    except (OSError, ValueError, TypeError, KeyError, RuntimeError, sqlite3.Error) as error:
        print(f"harness: {error}", file=sys.stderr)
        sys.exit(1)
