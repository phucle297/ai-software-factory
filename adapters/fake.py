"""Deterministic in-process runtime. No inference and no implied verification."""

import copy
import threading
from collections import deque

from harness.process import duration

from .protocol import validate_features, validate_request, validate_response


class FakeRuntime:
    def __init__(self, responses=None, *, features=("structured", "tools", "streaming", "sessions"),
                 healthy=True):
        self.features = validate_features(features)
        self.healthy = healthy
        self.responses = deque(copy.deepcopy(responses or []))
        self.lock = threading.Lock()
        self.requests = []

    def health(self):
        return self.healthy

    def invoke(self, request, *, timeout, cancel, emit):
        duration(timeout)
        validate_request(request, self.features)
        if cancel.is_set():
            raise ValueError("runtime cancelled")
        if not self.health():
            raise ValueError("runtime unavailable")
        with self.lock:
            self.requests.append(copy.deepcopy(request))
            reply = (self.responses.popleft() if self.responses else
                     {"status": "ok", "summary": "Deterministic simulation", "output": {}})
        reply = validate_response(reply, self.features)
        if "streaming" in self.features:
            emit({"event": "chunk", "text": reply["summary"]})
        if "sessions" in self.features and "session" not in reply:
            reply["session"] = request.get("session") or "fake-" + request["agent_id"]
        return reply
