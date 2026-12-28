"""Provider metadata, runtime negotiation and per-invocation accounting."""

import math
from copy import deepcopy

from .ports import ContextCapacity


_FIELDS = {
    "id", "provider", "context_window", "max_input", "max_output", "features",
    "runtimes", "input_price", "output_price", "latency_ms", "quality",
    "available", "healthy", "limitations",
}


def _number(value, key, *, integer=False, low=0, high=math.inf):
    if (type(value) not in ((int,) if integer else (float, int))
            or not low <= value <= high or value >= math.inf):
        raise ValueError(f"invalid {key}")
    return value


def _names(values, key):
    if not isinstance(values, list) or not all(isinstance(v, str) and v.strip() for v in values):
        raise ValueError(f"invalid {key}")
    return set(values)


def _cost(model, inputs, outputs):
    if model.get("input_price") is None or model.get("output_price") is None:
        return None
    return (inputs * model["input_price"] + outputs * model["output_price"]) / 1_000_000


class Models:
    """One registry entry per model id. A health probe can track provider outages."""

    def __init__(self, models, *, health=None):
        self.health = health
        self.models = {}
        if not isinstance(models, list) or not models:
            raise ValueError("expected a nonempty model list")
        for model in models:
            if not isinstance(model, dict) or model.keys() - _FIELDS:
                raise ValueError("invalid model object or unknown fields")
            _names([model.get("id"), model.get("provider")], "model id or provider")
            if model["id"] in self.models:
                raise ValueError("duplicate model id")
            _number(model.get("context_window"), "context_window", integer=True, low=1)
            for key in ("max_input", "max_output"):
                if key in model:
                    _number(model[key], key, integer=True, low=1)
            for key in ("input_price", "output_price", "latency_ms"):
                if model.get(key) is not None:
                    _number(model[key], key)
            for key in ("features", "runtimes", "limitations"):
                _names(model.get(key, []), key)
            for key in ("available", "healthy"):
                if type(model.get(key, True)) is not bool:
                    raise ValueError(f"invalid {key}")
            _number(model.get("quality", 0), "quality", integer=True, high=10)
            self.models[model["id"]] = deepcopy(model)

    def route(self, task, runtimes, input_tokens):
        inputs = _number(input_tokens, "input_tokens", integer=True)
        outputs = _number(task.get("output_tokens", 1024), "output_tokens", integer=True, low=1)
        quality = max(_number(task.get(key, 0), key, integer=True, high=10)
                      for key in ("complexity", "quality"))
        for key in ("max_latency_ms", "max_cost"):
            if task.get(key) is not None:
                _number(task[key], key)
        needed = _names(task.get("features", []), "features")
        if task.get("tools"):
            needed.add("tools")
        candidates = []
        for name, model in self.models.items():
            if (task.get("model") not in (None, name)
                    or not model.get("available", True) or not model.get("healthy", True)
                    or model.get("quality", 0) < quality
                    or not needed.issubset(model.get("features", []))):
                continue
            price, delay = _cost(model, inputs, outputs), model.get("latency_ms")
            if any(task.get(key) is not None and (value is None or value > task[key])
                   for key, value in (("max_cost", price), ("max_latency_ms", delay))):
                continue
            try:
                if self.health and not self.health(deepcopy(model)):
                    continue
            except Exception:
                continue  # Probe failures make this model unavailable.
            candidates.append((price if price is not None else math.inf,
                               delay if delay is not None else math.inf, name))
        health = {}
        insufficient = False
        for _, _, name in sorted(candidates):
            model = self.models[name]
            for key, runtime in runtimes.items():
                if (task.get("runtime") not in (None, key)
                        or key not in model.get("runtimes", runtimes)
                        or not needed.issubset(runtime.features)):
                    continue
                if key not in health:
                    try:
                        health[key] = runtime.health()
                    except Exception:
                        health[key] = False
                if not health[key]:
                    continue
                window = model["context_window"]
                if (inputs + outputs > window or inputs > model.get("max_input", window)
                        or outputs > model.get("max_output", window)):
                    insufficient = True
                    break  # Changing runtimes cannot increase this model's capacity.
                return key, deepcopy(model)
        if insufficient:
            raise ContextCapacity("no compatible model has sufficient input and output capacity")
        raise ValueError("no available model and runtime fit the task constraints")

    def usage(self, model, reported, input_tokens, output):
        if reported is None:
            reported = {}
        if not isinstance(reported, dict):
            raise ValueError("invalid usage")
        counts = {}
        estimated = bool(reported.get("estimated", False))
        for key, fallback in (("input_tokens", input_tokens),
                              ("output_tokens", math.ceil(len(output.encode()) / 3))):
            value = reported.get(key)
            estimated |= value is None
            counts[key] = _number(fallback if value is None else value, key, integer=True)
        cost = reported.get("cost")
        if cost is None:
            cost = _cost(model, counts["input_tokens"], counts["output_tokens"])
        if cost is not None:
            _number(cost, "cost")
        return {**counts, "cost": cost, "estimated": estimated,
                "cost_estimated": reported.get("cost") is None or bool(reported.get("estimated"))}
