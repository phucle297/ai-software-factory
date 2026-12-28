"""Versioned JSON envelopes. The run store owns persistence and cross-references."""

import json
from copy import deepcopy
from datetime import datetime, timezone
from uuid import uuid4


_HANDOFF = dict(objective=str, completed=list, remaining=list, decisions=list,
                constraints=list, artifacts=list, issues=list, next_action=str)
_SCHEMAS = {
    "task_spec": dict(objective=str, acceptance=list),
    "acceptance_criteria": dict(criteria=list),
    "test_evidence": dict(status=str, checks=list),
    "checkpoint": _HANDOFF,
    "handoff": _HANDOFF,
    "tool_result": dict(name=str, result=object),
    **{k: dict(summary=str) for k in (
        "architecture_decision", "research_finding", "implementation_plan",
        "code_change", "review_finding", "final_report")},
}


def _text(value):
    return isinstance(value, str) and bool(value.strip())


class Artifacts:
    def make(self, kind, project, task, author, content, *, status="recorded", provenance=None):
        artifact = dict(schema_version=1, id=uuid4().hex, kind=kind,
                        project=project, task=task, author=author, status=status,
                        timestamp=datetime.now(timezone.utc).isoformat(), content=content)
        if provenance is not None:
            artifact["provenance"] = provenance
        self.validate(artifact)
        return deepcopy(artifact)

    def validate(self, artifact):
        if (not isinstance(artifact, dict) or type(artifact.get("schema_version")) is not int
                or artifact["schema_version"] != 1):
            raise ValueError("unsupported artifact schema version")
        for key in ("id", "kind", "project", "task", "author", "status", "timestamp"):
            if not _text(artifact.get(key)):
                raise ValueError(f"missing artifact {key}")
        if datetime.fromisoformat(artifact["timestamp"]).tzinfo is None:
            raise ValueError("artifact timestamp requires a timezone")
        kind, content = artifact["kind"], artifact.get("content")
        if kind not in _SCHEMAS or not isinstance(content, dict):
            raise ValueError("unknown artifact kind or invalid content")
        for key, expected in _SCHEMAS[kind].items():
            if (key not in content or not isinstance(content[key], expected)
                    or (expected is str and not _text(content[key]))):
                raise ValueError(f"invalid {kind} field {key}")
        if kind in ("task_spec", "acceptance_criteria"):
            criteria = content["acceptance" if kind == "task_spec" else "criteria"]
            if not criteria or not all(map(_text, criteria)):
                raise ValueError("invalid acceptance criteria")
        if kind in ("handoff", "checkpoint") and not all(map(_text, content["artifacts"])):
            raise ValueError("invalid handoff artifact references")
        if kind == "test_evidence":
            if (content["status"] not in ("UNVERIFIED", "VERIFIED", "PARTIALLY_VERIFIED", "FAILED")
                    or not all(isinstance(c, dict) for c in content["checks"])
                    or (content["status"] == "VERIFIED" and not content["checks"])):
                raise ValueError("invalid test evidence")
        try:
            if json.loads(json.dumps(artifact, allow_nan=False)) != artifact:
                raise ValueError("artifact must round trip as JSON")
        except (TypeError, RecursionError) as error:
            raise ValueError("artifact must contain JSON values") from error
