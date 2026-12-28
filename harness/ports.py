"""Structural interfaces at the orchestration boundary. Values crossing it are JSON."""
from collections.abc import Callable, Collection
from pathlib import Path
from threading import Event
from typing import ContextManager, Protocol


class ApprovalRequired(Exception):
    """The broker declined a call before side effects pending operator consent."""


class ToolError(ValueError):
    """A call the worker can correct. It had no effect, so it does not cost an attempt."""


class Runtime(Protocol):
    features: Collection[str]

    def health(self) -> bool: ...
    def invoke(self, request: dict, *, timeout: float, cancel: Event,
               emit: Callable[[dict], None]) -> dict: ...


class Router(Protocol):
    def route(self, task: dict, runtimes: dict[str, Runtime], input_tokens: int) -> tuple[str, dict]: ...
    def usage(self, model: dict, reported: dict, input_tokens: int, output: str) -> dict: ...


class Storage(Protocol):
    def locked(self, project: str, home: Path) -> ContextManager[None]: ...
    def save(self, state: dict) -> None: ...
    def load(self) -> dict: ...
    def event(self, kind: str, **fields) -> None: ...


class ContextStrategy(Protocol):
    def minimum(self, sections: dict) -> int: ...
    def build(self, model: dict, sections: dict) -> dict: ...
    def estimate(self, value) -> int: ...


class MemoryBackend(Protocol):
    def retrieve(self, *, project: str, role: str, task: str, query: str, limit: int = 8) -> list[dict]: ...
    def capture(self, *, scope: str, entity: str, content: str, source: str, **optional) -> str: ...


class ArtifactRegistry(Protocol):
    def make(self, kind: str, project: str, task: str, author: str,
             content: dict, **optional) -> dict: ...
    def validate(self, artifact: dict) -> None: ...


class ToolProvider(Protocol):
    def execute(self, task: dict, role: dict, call: dict, *, approved: bool = False): ...


class ApprovalPolicy(Protocol):
    def __call__(self, task: dict, role: dict, call: dict) -> str | None: ...


class Verification(Protocol):
    def verify(self, task: dict, *, cancel: Event | None = None) -> dict: ...
    def current(self, evidence: dict) -> bool: ...
    def preflight(self, tasks: list[dict], *, cancel: Event | None = None) -> str | None: ...


class Scheduler(Protocol):
    def __call__(self, ready: list[dict], workers: int) -> list[dict]: ...


class ContextCapacity(ValueError):
    """No otherwise eligible model has enough context capacity."""
