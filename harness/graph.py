"""Trusted plan normalization, task graph invariants and default scheduling."""
from copy import deepcopy
from graphlib import TopologicalSorter
from math import isfinite
from pathlib import Path, PurePosixPath
from re import fullmatch


SCHEMA = 4
DEFAULTS = {
    "requires": ["implement"], "depends": [], "priority": 0, "parent": None,
    "resources": [], "parallel": False, "max_attempts": 5, "timeout": 600,
    "risk": "normal", "tools": [], "paths": [], "protected_paths": [], "gates": [], "max_steps": 24,
    "constraints": [], "decisions": [], "issues": [], "project_context": [],
}
OPTIONAL = {"model", "runtime", "features", "complexity", "quality", "max_latency_ms",
            "max_cost", "output_tokens", "budget", "delegation_gates", "result_kind"}
RESULTS = {"architecture_decision", "research_finding", "implementation_plan",
           "code_change", "review_finding"}
STATUSES = {"PENDING", "READY", "RUNNING", "BLOCKED", "SUCCEEDED", "FAILED"}


def nonempty(value):
    return isinstance(value, str) and bool(value.strip())


def names(value):
    return isinstance(value, list) and all(map(nonempty, value))


def identifier(value):
    return nonempty(value) and fullmatch("[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", value)


def validate_task(task):
    if not identifier(task.get("id")) or not nonempty(task.get("objective")):
        raise ValueError("task requires an id and objective")
    for key in ("acceptance", "requires", "depends", "resources", "tools", "paths",
                "protected_paths", "constraints", "decisions", "issues", "project_context"):
        if not names(task.get(key)):
            raise ValueError(f"invalid task {key}")
    if not task["requires"] or not task["acceptance"]:
        raise ValueError("requires and acceptance cannot be empty")
    for key in ("resources", "paths", "protected_paths"):
        for path in map(PurePosixPath, task[key]):
            if path.is_absolute() or ".." in path.parts or "\\" in str(path):
                raise ValueError(f"{key} must be project-relative")
    if (task.get("parent") is not None and not identifier(task["parent"])
            or type(task.get("priority")) is not int or type(task.get("parallel")) is not bool
            or task.get("risk") not in ("normal", "low", "high")
            or task.get("result_kind", "code_change") not in RESULTS):
        raise ValueError("invalid task policy")
    if (type(task.get("max_attempts")) is not int or not 1 <= task["max_attempts"] <= 5
            or type(task.get("attempts")) is not int or not 0 <= task["attempts"] <= task["max_attempts"]
            or type(task.get("max_steps")) is not int or not 1 <= task["max_steps"] <= 256
            or type(task.get("steps")) is not int or not 0 <= task["steps"] <= task["max_steps"]
            or task.get("status") not in STATUSES):
        raise ValueError("invalid task attempts, steps or status")
    if not names(task.get("features", [])):
        raise ValueError("invalid task features")
    for key in ("runtime", "model"):
        if key in task and not nonempty(task[key]):
            raise ValueError(f"invalid {key}")
    for key in ("quality", "complexity"):
        if key in task and (type(task[key]) is not int or not 0 <= task[key] <= 10):
            raise ValueError(f"invalid {key}")
    if "output_tokens" in task and (type(task["output_tokens"]) is not int or task["output_tokens"] < 1):
        raise ValueError("invalid output_tokens")
    for key in ("budget", "timeout", "max_cost", "max_latency_ms"):
        if key in task:
            value = task[key]
            if (type(value) not in (int, float) or not isfinite(value)
                    or value < 0 or (key == "timeout" and not 0 < value <= 86400)):
                raise ValueError(f"invalid {key}")
    for key in ("gates", "delegation_gates"):
        gates = task.get(key, [])
        if not isinstance(gates, list):
            raise ValueError(f"invalid {key}")
        used = set()
        for gate in gates:
            if (not isinstance(gate, dict) or not nonempty(gate.get("name"))
                    or not isinstance(gate.get("argv"), list) or not gate["argv"]
                    or not nonempty(gate["argv"][0])
                    or any(not isinstance(arg, str) or "\0" in arg for arg in gate["argv"])
                    or set(gate) - {"name", "argv", "covers", "critical"}
                    or gate["name"] in used or not names(gate.get("covers", []))
                    or key == "gates" and set(gate.get("covers", [])) - set(task["acceptance"])
                    or type(gate.get("critical", True)) is not bool):
                raise ValueError(f"invalid {key} entry")
            used.add(gate["name"])


def normalize(plan):
    if not isinstance(plan, dict):
        raise ValueError("expected a task object")
    unknown = set(plan) - DEFAULTS.keys() - OPTIONAL - {"id", "objective", "acceptance"}
    if unknown:
        raise ValueError(f"unknown task fields: {sorted(unknown)}")
    task = deepcopy({**DEFAULTS, "acceptance": [plan.get("objective")], **plan})
    task.update(attempts=0, steps=0, owner=None, status="PENDING", results=[],
                verification="UNVERIFIED", cost=0, input_tokens=0, output_count=0)
    validate_task(task)
    if "review" in task["requires"]:
        task.setdefault("result_kind", "review_finding")
    return task


def validate_graph(tasks):
    if not isinstance(tasks, dict) or not tasks:
        raise ValueError("empty or invalid graph")
    dependencies = {}
    parents = {}
    for key, task in tasks.items():
        validate_task(task)
        if task["id"] != key or set(task["depends"]) - tasks.keys():
            raise ValueError("unknown dependency or task identity mismatch")
        if task["parent"] is not None and task["parent"] not in tasks:
            raise ValueError("unknown parent")
        dependencies[key] = task["depends"]
        parents[key] = [task["parent"]] if task["parent"] else []
    # Parent is an ownership relationship. A parent can await delegated children.
    TopologicalSorter(dependencies).prepare()
    TopologicalSorter(parents).prepare()


def delegate(state, parent, tasks):
    """Atomically add trusted plan entries. The parent waits for all new children."""
    if not isinstance(tasks, list) or not tasks:
        raise ValueError("expected a nonempty task list")
    graph = state["tasks"].copy()
    if parent is not None and (parent not in graph or graph[parent]["status"] not in
                               {"PENDING", "READY", "RUNNING"}):
        raise ValueError("invalid delegation parent")
    children = []
    for spec in tasks:
        child = normalize(spec)
        key = child["id"]
        if key in graph:
            raise ValueError(f"duplicate task id {key}")
        if parent is not None:
            child["parent"] = parent
        graph[key] = child
        children.append(key)
    if parent is not None:
        graph[parent] = dict(graph[parent], depends=graph[parent]["depends"] + children)
    validate_graph(graph)
    state["tasks"].update({key: graph[key] for key in children})
    if parent is not None:
        state["tasks"][parent]["depends"] = graph[parent]["depends"]
    return children


def check_schema(state):
    """Older runs lack worktree and approval records, so they are never converted."""
    version = state.get("schema_version") if isinstance(state, dict) else None
    if version != SCHEMA:
        raise ValueError(f"this run uses schema {version}, but this version requires schema {SCHEMA}. "
                         "Finish it with the version that created it or start a new run")


def new_state(run_id, project, goal, tasks):
    if not identifier(run_id) or not nonempty(goal) or not Path(project).is_dir():
        raise ValueError("expected a run id, existing project directory and goal")
    state = {"schema_version": SCHEMA, "id": run_id, "project": str(Path(project).resolve()),
             "goal": goal, "status": "PENDING", "tasks": {}, "agents": {}, "artifacts": [],
             "dead_letters": [], "approvals": [], "report": {}, "worktree": None, "setup": []}
    delegate(state, None, tasks)
    return state


def compatible(task, chosen):
    if not chosen:
        return True
    for item in [task, *chosen]:
        if not item["parallel"] or not item["resources"] or item["risk"] not in ("normal", "low"):
            return False
    return not any(overlaps(task, item) for item in chosen)


def overlaps(task, other):
    return any(a.is_relative_to(b) or b.is_relative_to(a)
               for a in map(PurePosixPath, task["resources"] + task["paths"])
               for b in map(PurePosixPath, other["resources"] + other["paths"]))


def schedule(ready, workers):
    chosen = []
    for task in sorted(ready, key=lambda t: -t["priority"]):
        if compatible(task, chosen):
            chosen.append(task)
        if len(chosen) >= workers:
            break
    return chosen
