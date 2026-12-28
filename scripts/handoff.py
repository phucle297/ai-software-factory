"""Standalone structural validation. Never used to certify an execution."""
import argparse
import json
from pathlib import Path

from harness.artifacts import Artifacts


ROLES = ("orchestrator", "pm", "architect", "swe", "qa", "researcher", "devops", "reviewer")
OPTIONAL = ("researcher", "architect", "devops", "reviewer")


def nonempty(value):
    return isinstance(value, str) and bool(value.strip())


def validate(role, result, phase="work"):
    if not isinstance(result, dict):
        raise ValueError("handoff must be a JSON object")
    if result.get("status") not in ("ok", "retry", "blocked", "awaiting_approval"):
        raise ValueError("invalid or missing handoff status")
    if not nonempty(result.get("summary")) or not isinstance(result.get("output"), dict):
        raise ValueError("handoff needs a summary string and output object")
    if result["status"] != "ok":
        return result
    output = result["output"]
    if role == "orchestrator":
        if phase == "delivery":
            if not nonempty(output.get("report")):
                raise ValueError("delivery needs output.report")
        else:
            routing = output.get("routing")
            if not isinstance(routing, dict) or any(type(routing.get(key)) is not bool for key in OPTIONAL):
                raise ValueError("routing needs boolean researcher, architect, devops, reviewer")
    if role == "pm":
        criteria = output.get("acceptance_criteria")
        if not isinstance(criteria, list) or not criteria or not all(map(nonempty, criteria)):
            raise ValueError("PM needs nonempty output.acceptance_criteria")
    if role in ("qa", "reviewer") and output.get("verdict") not in ("pass", "fail"):
        raise ValueError(f"{role} needs a pass/fail verdict")
    if role == "qa":
        checks = output.get("checks")
        if not isinstance(checks, list) or not checks:
            raise ValueError("QA needs executed checks with evidence")
        for check in checks:
            if (not isinstance(check, dict) or not nonempty(check.get("command"))
                    or check.get("outcome") not in ("pass", "fail")
                    or not nonempty(check.get("evidence"))):
                raise ValueError("each QA check needs command, outcome, and evidence")
        if not isinstance(output.get("uncovered_criteria"), list):
            raise ValueError("QA needs output.uncovered_criteria (empty if fully covered)")
        if output["verdict"] == "pass" and (
                output["uncovered_criteria"] or any(c["outcome"] != "pass" for c in checks)):
            raise ValueError("QA cannot pass with failed checks or uncovered criteria")
    return result


def validate_file(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("role", choices=(*ROLES, "artifact"))
    parser.add_argument("file", type=Path)
    parser.add_argument("--phase", choices=("work", "delivery"), default="work")
    args = parser.parse_args(argv)
    value = json.loads(args.file.read_text())
    if args.role == "artifact":
        Artifacts().validate(value)
    else:
        validate(args.role, value, args.phase)
    print(json.dumps(value, indent=2))
    return 0
