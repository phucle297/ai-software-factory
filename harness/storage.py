"""Local POSIX durability. Only the coordinator writes state."""
import fcntl
import hashlib
import json
import os
import tempfile
from contextlib import contextmanager, ExitStack
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock


class Store:
    def __init__(self, run: Path):
        self.run = run
        self.run.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._trace_lock = Lock()

    @contextmanager
    def locked(self, project: str, home: Path):
        directory = home / "locks"
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        key = hashlib.sha256(os.fsencode(Path(project).resolve())).hexdigest()
        with ExitStack() as stack:
            for path in (self.run / ".lock", directory / key):
                stream = stack.enter_context(path.open("a"))
                try:
                    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError as exc:
                    raise ValueError("run or project is already locked") from exc
            yield

    def save(self, state: dict):
        if state["id"] != self.run.name:
            raise ValueError("run identity mismatch")
        with tempfile.NamedTemporaryFile(mode="w", dir=self.run, delete=False,
                                         encoding="utf-8") as stream:
            path = Path(stream.name)
            try:
                json.dump(state, stream, allow_nan=False)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
                path.replace(self.run / "state.json")
            finally:
                path.unlink(missing_ok=True)
        directory = os.open(self.run, os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)

    def load(self) -> dict:
        state = json.loads((self.run / "state.json").read_text(encoding="utf-8"))
        if not isinstance(state, dict) or state.get("schema_version") != 2:
            raise ValueError("unsupported run schema, expected schema_version 2")
        if state.get("id") != self.run.name:
            raise ValueError("run identity mismatch")
        return state

    def event(self, kind: str, **fields):
        record = dict(fields, kind=kind, timestamp=datetime.now(timezone.utc).isoformat())
        line = json.dumps(record, allow_nan=False) + "\n"
        with self._trace_lock, (self.run / "events.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(line)
