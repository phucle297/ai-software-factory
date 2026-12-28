"""Validation at the runtime boundary. A response cannot supply permissions."""

import json

from harness.security import check_secrets


def validate_features(features):
    if (not isinstance(features, (list, tuple, set, frozenset))
            or any(item not in ("structured", "streaming", "sessions", "tools")
                   for item in features)):
        raise ValueError("invalid runtime features")
    return frozenset(features)


def validate_request(request, features):
    if (not isinstance(request, dict)
            or not all(isinstance(request.get(k), str) and request[k].strip()
                       for k in ("task_id", "agent_id"))
            or type(request.get("attempt")) is not int or request["attempt"] < 1
            or not isinstance(request.get("context"), dict)
            or not isinstance(request.get("model"), dict)):
        raise ValueError("invalid runtime request")
    validate_session(request.get("session"), features)


def validate_session(session, features):
    if session is not None and ("sessions" not in features or
                                not isinstance(session, str) or
                                not 0 < len(session) <= 1024):
        raise ValueError("invalid or unsupported session")


def validate_response(reply, features):
    if (not isinstance(reply, dict) or
            reply.keys() - {"status", "summary", "output", "session", "usage"} or
            reply.get("status") not in ("ok", "retry", "blocked", "checkpoint", "tool", "delegate") or
            not isinstance(reply.get("summary"), str) or not reply["summary"].strip() or
            not isinstance(reply.get("output"), dict)):
        raise ValueError("invalid runtime response")
    validate_session(reply.get("session"), features)
    call = reply["output"]
    if reply["status"] == "tool" and (
            "tools" not in features or set(call) != {"name", "args"}
            or not isinstance(call["name"], str) or not isinstance(call["args"], dict)):
        raise ValueError("invalid or unsupported tool request")
    usage = reply.get("usage", {})
    if (not isinstance(usage, dict) or usage.keys() - {"input_tokens", "output_tokens", "cost", "estimated"}
            or any(type(usage.get(k, 0)) is not int or not 0 <= usage.get(k, 0) < 2**63
                   for k in ("input_tokens", "output_tokens"))
            or type(usage.get("estimated", False)) is not bool
            or type(usage.get("cost", 0)) not in (int, float)
            or not 0 <= usage.get("cost", 0) < float("inf")):
        raise ValueError("invalid token usage")
    # Reject unpaired surrogates, non-finite numbers and sensitive content.
    try:
        json.dumps(reply, ensure_ascii=False, allow_nan=False).encode()
    except (TypeError, ValueError, RecursionError):
        raise ValueError("invalid runtime JSON") from None
    check_secrets(reply)
    return reply
