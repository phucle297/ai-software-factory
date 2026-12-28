"""Selective, durable memory. One SQLite connection per operation."""

import json
import math
import re
import sqlite3
import time
from contextlib import contextmanager, closing
from pathlib import Path
from uuid import uuid4


def _text(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("expected nonempty memory text")
    return value.strip()


def _score(value):
    if type(value) not in (int, float) or not 0 <= value <= 1:
        raise ValueError("memory scores must be between zero and one")
    return value


def _decode(row):
    if row is None:
        raise ValueError("unknown memory")
    return {**row, "related": json.loads(row["related"]),
            "provenance": json.loads(row["provenance"])}


class Memory:
    def __init__(self, path: Path, *, organization="*", clock=time.time):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.clock, self.organization = clock, _text(organization)
        with self._connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS memories(
                    id TEXT PRIMARY KEY, scope TEXT NOT NULL, entity TEXT NOT NULL,
                    content TEXT NOT NULL, source TEXT NOT NULL,
                    created_at REAL NOT NULL, updated_at REAL NOT NULL, expires_at REAL,
                    confidence REAL NOT NULL, relevance REAL NOT NULL,
                    related TEXT NOT NULL, provenance TEXT NOT NULL,
                    kind TEXT NOT NULL, status TEXT NOT NULL);
                CREATE UNIQUE INDEX IF NOT EXISTS active_identity
                    ON memories(scope, entity, content, source, kind) WHERE status='active';
                CREATE INDEX IF NOT EXISTS active_scope ON memories(scope, entity, status);
                CREATE INDEX IF NOT EXISTS expiration ON memories(expires_at) WHERE status='active';
            """)

    @contextmanager
    def _connect(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.row_factory = sqlite3.Row
            yield db

    def _insert(self, db, scope, entity, content, source, confidence, relevance,
                related, provenance, kind, expires):
        if scope not in ("organization", "project", "role", "task"):
            raise ValueError("unknown memory scope")
        entity, content, source = map(_text, (entity, content, source))
        if scope == "organization" and entity != self.organization:
            raise ValueError("unexpected organization")
        if not isinstance(related, list):
            raise ValueError("expected related entities")
        now = self.clock()
        identifier = uuid4().hex
        identity = (scope, entity, content, source)
        self._expire(db, now)
        db.execute("""INSERT INTO memories VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,'active')
                      ON CONFLICT DO NOTHING""",
                   (identifier, *identity, now, now, expires, _score(confidence), _score(relevance),
                    json.dumps(list(map(_text, related))), json.dumps(provenance, allow_nan=False), kind))
        return db.execute("""SELECT id FROM memories WHERE scope=? AND entity=? AND content=?
                             AND source=? AND kind=? AND status='active'""",
                          (*identity, kind)).fetchone()["id"]

    def capture(self, *, scope, entity, content, source, confidence=.5, relevance=.5,
                ttl=30 * 86400, related=None, provenance=None):
        if type(ttl) not in (int, float) or not math.isfinite(ttl) or ttl <= 0:
            raise ValueError("hypotheses require a positive lifetime in seconds")
        with self._connect() as db:
            return self._insert(db, scope, entity, content, source, confidence, relevance,
                                [] if related is None else related,
                                [{"source": source, "details": provenance}],
                                "hypothesis", self.clock() + ttl)

    def get(self, identifier):
        with self._connect() as db:
            return _decode(db.execute("SELECT * FROM memories WHERE id=?", (identifier,)).fetchone())

    def _active(self, db, identifier):
        db.execute("BEGIN IMMEDIATE")
        return _decode(db.execute("""SELECT * FROM memories WHERE id=? AND status='active'
                                     AND (expires_at IS NULL OR expires_at>?)""",
                                  (identifier, self.clock())).fetchone())

    def promote(self, identifier, *, source, evidence, scope=None, entity=None):
        """Record a curator's explicit verification as a separate permanent fact."""
        with self._connect() as db:
            entry = self._active(db, identifier)
            if entry["kind"] != "hypothesis" or (scope is None) != (entity is None):
                raise ValueError("expected a hypothesis and a complete destination")
            entry["provenance"].append({"from": identifier, "evidence": _text(evidence),
                                        "source": _text(source)})
            return self._insert(db, entry["scope"] if scope is None else scope,
                                entry["entity"] if entity is None else entity,
                                entry["content"], source, 1, entry["relevance"],
                                entry["related"], entry["provenance"], "fact", None)

    def update(self, identifier, *, source, confidence=None, relevance=None):
        with self._connect() as db:
            entry = self._active(db, identifier)
            change = {"source": _text(source), "at": self.clock()}
            for key, value in (("confidence", confidence), ("relevance", relevance)):
                if value is not None:
                    change[key] = entry[key] = _score(value)
            entry["provenance"].append(change)
            db.execute("""UPDATE memories SET confidence=?,relevance=?,updated_at=?,provenance=?
                          WHERE id=?""", (entry["confidence"], entry["relevance"], change["at"],
                                          json.dumps(entry["provenance"]), identifier))

    def archive(self, identifier):
        with self._connect() as db:
            if not db.execute("UPDATE memories SET status='archived',updated_at=? WHERE id=?",
                              (self.clock(), identifier)).rowcount:
                raise ValueError("unknown memory")

    @staticmethod
    def _expire(db, now):
        return db.execute("""UPDATE memories SET status='expired', updated_at=?
                             WHERE status='active' AND expires_at<=?""", (now, now)).rowcount

    def expire(self):
        with self._connect() as db:
            return self._expire(db, self.clock())

    def retrieve(self, *, project, role, task, query, limit=8):
        if type(limit) is not int or not 0 <= limit <= 64 or not isinstance(query, str):
            raise ValueError("invalid memory query or limit")
        # Bound work per row. Only the selected rows leave SQLite.
        words = list(dict.fromkeys(re.findall(r"\w+", query[:4096].lower())))[:16]
        rank = " + ".join(["(instr(lower(content), ?) > 0)"] * len(words)) or "0"
        sql = f"""SELECT *, {rank} AS matches FROM memories
                  WHERE ((scope='organization' AND entity=?) OR (scope='project' AND entity=?)
                     OR (scope='role' AND entity=?) OR (scope='task' AND entity=?))
                  AND status='active' AND (expires_at IS NULL OR expires_at>?)
                  AND (matches > 0 OR scope='task' OR ?)
                  ORDER BY matches DESC, kind='fact' DESC, relevance DESC,
                           confidence DESC, updated_at DESC, id LIMIT ?"""
        with self._connect() as db:
            rows = db.execute(sql, (*words, self.organization, project, role, task,
                                    self.clock(), not words, limit))
            return [_decode(row) for row in rows]
