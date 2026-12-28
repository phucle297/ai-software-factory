"""One UTF-8 JSON lines exchange per trusted executable invocation."""

import json
import os
import shutil
import tempfile

from harness.process import command, run
from harness.security import check_secrets

from .protocol import validate_features, validate_request, validate_response


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate JSON keys")
    return result


class CommandRuntime:
    def __init__(self, argv, *, features=("structured", "tools")):
        self.argv = command(argv)
        self.features = validate_features(features)
        if "/" in self.argv[0] and not os.path.isabs(self.argv[0]):
            raise ValueError("use an absolute executable path or system command")

    def health(self):
        return shutil.which(self.argv[0], path=os.defpath) is not None

    def invoke(self, request, *, timeout, cancel, emit):
        validate_request(request, self.features)
        if not self.health():
            raise ValueError("runtime unavailable")
        pending = bytearray()
        reply = None

        def line(data):
            nonlocal reply
            if reply is not None:
                raise ValueError("unexpected trailing runtime output")
            try:
                value = json.loads(data.decode("utf-8"), object_pairs_hook=_unique)
            except (ValueError, RecursionError):
                raise ValueError("invalid runtime JSON") from None
            if isinstance(value, dict) and "event" in value:
                if ("streaming" not in self.features or set(value) != {"event", "text"}
                        or value["event"] != "chunk" or not isinstance(value["text"], str)):
                    raise ValueError("invalid or unsupported stream event")
                check_secrets(value)
                value["text"].encode()
                emit(value)
            else:
                reply = validate_response(value, self.features)

        def consume(channel, data):
            if channel == "stdout":
                parts = data.split(b"\n")
                pending.extend(parts[0])
                if len(parts) > 1:
                    line(pending)
                    for record in parts[1:-1]:
                        line(record)
                    pending.clear()
                    pending.extend(parts[-1])

        try:
            payload = json.dumps(request, allow_nan=False, ensure_ascii=False).encode() + b"\n"
            if len(payload) > 8 << 20:
                raise ValueError("runtime input limit exceeded")
            check_secrets(request)
            with tempfile.TemporaryDirectory() as cwd:
                code = run(self.argv, cwd=cwd, timeout=timeout, cancel=cancel,
                           consume=consume, payload=payload)
            if code:
                raise ValueError(f"runtime exited with status {code}")
            if pending:
                line(pending)
            if reply is None:
                raise ValueError("missing runtime response")
            return reply
        except (TypeError, RecursionError, UnicodeError, OSError, OverflowError):
            raise ValueError("runtime exchange failed") from None
