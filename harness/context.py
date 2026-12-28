"""Bound a single model input without discarding the source of truth."""

import json
from bisect import bisect_right
from copy import deepcopy
from math import ceil, floor

from .security import tail


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _size(value):
    return len(_json(value).encode())


def _pinned(entry):
    if not isinstance(entry, dict):
        return False
    return (entry.get("required") or entry.get("kind") in (
        "decision", "architecture_decision", "constraint", "unresolved_question", "handoff")
        or any(entry.get(k) for k in (
            "decisions", "constraints", "unresolved_questions", "issues")))


def _excerpt(entry):
    if not isinstance(entry, dict) or not entry.get("id"):
        return entry  # Never truncate the only copy of a result.
    content = entry.get("content", {})
    excerpt = {"id": entry["id"], "truncated": True, "name": content.get("name"),
               "excerpt": _json(content.get("result", entry))[:256]}
    return excerpt if _size(excerpt) < _size(entry) else entry


def _trimmed(failure, room=0):
    """Largest version of a failure record whose output tails fit in room bytes."""
    if not failure:
        return failure
    for limit in (8192, 4096, 2048, 1024, 512, 256, 0):
        result = dict(failure, checks=[
            {k: tail(v, limit) if k.endswith("_tail") else v for k, v in check.items()}
            for check in failure.get("checks", [])])
        if result != failure:
            result["truncated"] = True
        if _size(result) <= room:
            break
    return result


class Context:
    def __init__(self, safety_margin=0.10, thresholds=(.50, .65, .75, .85)):
        if (type(safety_margin) not in (int, float) or not 0 <= safety_margin < 1
                or not isinstance(thresholds, (list, tuple)) or len(thresholds) != 4
                or not all(type(x) in (int, float) for x in thresholds)
                or not 0 < thresholds[0] < thresholds[1] < thresholds[2] < thresholds[3] < 1):
            raise ValueError("invalid context margin or pressure thresholds")
        self.margin = safety_margin
        self.thresholds = tuple(thresholds)

    def estimate(self, value):
        return ceil(_size(value) / 3)

    def _required(self, sections):
        required = dict(sections)
        for key in ("memory", "history", "tool_outputs"):
            if key in sections:
                required[key] = [item for item in sections[key] if _pinned(item)]
        if "failure" in sections:
            required["failure"] = _trimmed(sections["failure"])
        outputs = sections.get("tool_outputs")
        if outputs and not _pinned(outputs[-1]):
            required["tool_outputs"].append(_excerpt(outputs[-1]))
        return required

    def minimum(self, sections):
        return ceil(self.estimate(self._required(sections)) / (1 - self.margin))

    def _pressure(self, ratio):
        levels = ("normal", "monitor", "selective", "prepare", "intervene")
        return levels[bisect_right(self.thresholds, ratio)]

    def _compact(self, sections, budget):
        required = self._required(sections)
        # Budget in serialized bytes, including list separators. Visit each entry once.
        room = floor(budget * self.thresholds[2]) * 3 - _size(required)
        outputs = sections.get("tool_outputs")
        if "failure" in sections:
            base = _size(required["failure"])
            share = max(0, room // 2 if outputs else room)  # Leave space for the latest tool result.
            required["failure"] = _trimmed(sections["failure"], base + share)
            room -= _size(required["failure"]) - base
        if outputs and not _pinned(outputs[-1]):
            increase = _size(outputs[-1]) - _size(required["tool_outputs"][-1])
            if increase <= room:
                required["tool_outputs"][-1] = outputs[-1]
                room -= increase
        for key in ("memory", "history"):
            if key not in sections:
                continue
            entries = sections[key]
            selected = {i for i, value in enumerate(entries) if _pinned(value)}
            # Retrieval returns memory in rank order. History is chronological.
            indices = range(len(entries)) if key == "memory" else reversed(range(len(entries)))
            for i in indices:
                if room <= 0:
                    break
                if i not in selected:
                    size = _size(entries[i]) + bool(selected)
                    if size <= room:
                        selected.add(i)
                        room -= size
            required[key] = [entries[i] for i in sorted(selected)]
        return required

    def build(self, model, sections):
        window = model["context_window"]
        output = sections["task"].get("output_tokens", 1024)
        available = min(window - output, model.get("max_input", window))
        budget = max(0, floor(available * (1 - self.margin)))
        before = self.estimate(sections)
        initial = self._pressure(before / max(budget, 1))
        selected = sections
        if initial in ("selective", "prepare", "intervene"):
            selected = self._compact(sections, budget)
        used = self.estimate(selected)
        pressure = self._pressure(used / max(budget, 1))
        if used > budget or output > model.get("max_output", window):
            action = "block"
        elif pressure == "intervene":
            action = "checkpoint"
        else:
            action = "continue"
        return {"sections": deepcopy(selected), "input_tokens": used, "estimated": True,
                "section_tokens": {key: self.estimate(value) for key, value in selected.items()},
                "input_budget": budget, "output_tokens": output,
                "initial_tokens": before, "initial_pressure": initial, "pressure": pressure,
                "action": action, "compacted": selected != sections}
