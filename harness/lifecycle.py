"""Persisted role instances and structured, validated ownership transfers."""
from uuid import uuid4

from .graph import nonempty, names

TRANSITIONS = {
    "CREATED": {"READY"},
    "READY": {"ACTIVE", "BLOCKED", "FAILED", "CHECKPOINTING"},
    "ACTIVE": {"READY", "CHECKPOINTING", "SUCCEEDED", "BLOCKED", "FAILED"},
    "CHECKPOINTING": {"SUSPENDED"},
    "SUSPENDED": {"RETIRED"},
    "BLOCKED": {"READY", "FAILED"},
    "FAILED": {"RETIRED"},
    "SUCCEEDED": {"RETIRED"},
    "RETIRED": set(),
}


class Lifecycle:
    def __init__(self, state, store, artifacts):
        self.state, self.store, self.artifacts = state, store, artifacts
        self.index = {}
        for entry in state["artifacts"]:
            self._index(entry)
        for key, agent in state["agents"].items():
            if (agent["id"] != key or agent["status"] not in TRANSITIONS
                    or agent["task"] not in state["tasks"]):
                raise ValueError("invalid agent record")
            task = state["tasks"][agent["task"]]
            if agent["status"] != "RETIRED" and task["owner"] != key:
                raise ValueError("orphaned agent")
        for task in state["tasks"].values():
            results = task["results"]
            if (not names(results) or len(results) != len(set(results))
                    or any(self.index.get(k, {}).get("task") != task["id"] for k in results)):
                raise ValueError("invalid task artifact references")
            for field, kind in (("spec", "task_spec"), ("checkpoint", "checkpoint"),
                                ("handoff", "handoff"), ("evidence", "test_evidence"),
                                ("tool_result", "tool_result"), ("result", task.get("result_kind", "code_change"))):
                if field in task and (task[field] not in results or self.index[task[field]]["kind"] != kind):
                    raise ValueError(f"invalid task {field} reference")
            if task["owner"] is not None:
                agent = self.owner(task)
                if agent["task"] != task["id"] or agent["status"] == "RETIRED":
                    raise ValueError("invalid task owner")
            if "handoff" in task:
                self.check_handoff(task)

    def _index(self, entry):
        self.artifacts.validate(entry)
        task = self.state["tasks"].get(entry["task"])
        if task is None or entry["id"] in self.index or entry["project"] != self.state["project"]:
            raise ValueError("invalid artifact identity")
        if entry["kind"] in ("handoff", "checkpoint"):
            content = entry["content"]
            if (content["objective"] != task["objective"] or content["constraints"] != task["constraints"]
                    or content["decisions"] != task["decisions"] or not content["remaining"]
                    or any(self.index.get(k, {}).get("task") != task["id"] for k in content["artifacts"])):
                raise ValueError("invalid handoff contract or references")
        self.index[entry["id"]] = entry

    def record(self, task, kind, content, author="harness"):
        entry = self.artifacts.make(kind, self.state["project"], task["id"], author, content)
        self._index(entry)
        self.state["artifacts"].append(entry)
        task["results"].append(entry["id"])
        return entry["id"]

    def owner(self, task):
        return self.state["agents"][task["owner"]]

    def event(self, task, kind, **fields):
        self.store.event(kind, task_id=task["id"], agent_id=task["owner"],
                         attempt=task["attempts"], **fields)

    def transition(self, task, status):
        agent = self.owner(task)
        if status not in TRANSITIONS[agent["status"]]:
            raise ValueError(f"invalid agent transition {agent['status']} to {status}")
        agent["status"] = status
        self.event(task, "agent", status=status, role=agent["role"])
        if status == "RETIRED":
            agent.pop("session", None)
            task["owner"] = None

    def check_handoff(self, task):
        item = self.index.get(task["handoff"], {})
        if (item.get("kind") != "handoff" or item.get("task") != task["id"]
                or task["handoff"] not in task["results"]
                or self.index.get(task.get("checkpoint"), {}).get("kind") != "checkpoint"
                or self.index[task["checkpoint"]]["content"] != item["content"]
                or item["content"]["artifacts"] != task["results"][:task["results"].index(task["checkpoint"])]
                or item["content"]["acceptance"] != task["acceptance"]):
            raise ValueError("invalid successor handoff")
        for field in ("completed", "remaining", "issues"):
            if not names(item["content"][field]):
                raise ValueError("invalid successor handoff fields")
        self.artifacts.validate(item)
        return item

    def checkpoint(self, task, reason, *, failed=False, progress=None):
        """Save the entire transfer before the predecessor can be retired."""
        if task["owner"]:
            self.transition(task, "FAILED" if failed else "CHECKPOINTING")
        payload = self._progress(task, reason, progress)
        task["checkpoint"] = self.record(task, "checkpoint", payload)
        task["handoff"] = self.record(task, "handoff", payload)
        self.check_handoff(task)
        if task["owner"]:
            self.owner(task)["checkpoint"] = task["checkpoint"]
            if not failed:
                self.transition(task, "SUSPENDED")
        self.event(task, "checkpoint", handoff=task["handoff"])
        self.store.save(self.state)

    def spawn(self, task, role):
        previous = task["owner"]
        if previous:
            handoff = self.check_handoff(task)
            if handoff["content"]["predecessor"] != previous:
                raise ValueError("wrong predecessor")
            self.transition(task, "RETIRED")
        key = uuid4().hex
        task["owner"] = key
        self.state["agents"][key] = dict(id=key, task=task["id"], role=role["id"],
                                         capabilities=role["capabilities"], status="CREATED",
                                         handoff=task.get("handoff"), steps=0, cost=0,
                                         input_tokens=0, output_count=0)
        self.event(task, "agent", status="CREATED", role=role["id"])
        self.transition(task, "READY")
        if previous:
            self.event(task, "succession", predecessor=previous, handoff=task["handoff"])
        self.store.save(self.state)

    def snapshot(self, task, reason):
        payload = self._progress(task, reason, None)
        key = self.record(task, "checkpoint", payload)
        self.owner(task)["checkpoint"] = key
        self.event(task, "checkpoint", artifact=key)

    def _progress(self, task, reason, progress):
        completed = [task["summary"]] if task.get("summary") else []
        payload = dict(objective=task["objective"], acceptance=task["acceptance"],
                       completed=completed, remaining=task["acceptance"],
                       constraints=task["constraints"], decisions=task["decisions"],
                       artifacts=list(task["results"]), issues=[*task["issues"], reason],
                       next_action="Inspect prior results and resolve outstanding criteria",
                       attempt=task["attempts"], predecessor=task["owner"])
        if progress:
            # Worker observations are separate from the trusted contract.
            payload["observations"] = progress
            if names(progress.get("completed")):
                payload["completed"] += progress["completed"]
            if names(progress.get("issues")):
                payload["issues"] += progress["issues"]
            if nonempty(progress.get("next_action")):
                payload["next_action"] = progress["next_action"]
        previous = self.index[task["handoff"]]["content"] if "handoff" in task else {}
        for key in ("completed", "issues"):
            payload[key] = list(dict.fromkeys(previous.get(key, []) + payload[key]))
        for key in ("decisions", "constraints", "remaining"):
            values = (progress or {}).get(key, [])
            if names(values):
                field = "reported_" + key
                payload[field] = list(dict.fromkeys(previous.get(field, []) + values))
        return payload
