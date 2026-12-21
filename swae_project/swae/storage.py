"""Persistence layer. `Storage` is an interface; SQLiteStorage is the default.
A PostgreSQL backend only needs to implement the same 9 coroutines (e.g. with asyncpg)."""
from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import threading
from abc import ABC, abstractmethod
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .models import RunState, StepRecord, utcnow


class Storage(ABC):
    @abstractmethod
    async def init(self) -> None: ...
    @abstractmethod
    async def close(self) -> None: ...
    @abstractmethod
    async def save_run(self, state: RunState) -> None: ...
    @abstractmethod
    async def load_run(self, run_id: str) -> RunState | None: ...
    @abstractmethod
    async def list_runs(self, limit: int = 50) -> list[dict[str, Any]]: ...
    @abstractmethod
    async def log_step(self, run_id: str, rec: StepRecord) -> None: ...
    @abstractmethod
    async def save_session(self, session_id: str, state: dict, expires_at: datetime) -> None: ...
    @abstractmethod
    async def load_session(self, session_id: str) -> tuple[dict, datetime] | None: ...
    @abstractmethod
    async def delete_session(self, session_id: str) -> None: ...
    @abstractmethod
    async def save_fingerprint(self, key: str, tokens: list[str]) -> None: ...
    @abstractmethod
    async def load_fingerprint(self, key: str) -> list[str] | None: ...


_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs(
  run_id TEXT PRIMARY KEY, workflow TEXT NOT NULL, status TEXT NOT NULL,
  state_json TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS step_logs(
  id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL, step_id TEXT NOT NULL,
  idx INTEGER, attempt INTEGER, status TEXT, error_kind TEXT, error TEXT,
  duration_ms INTEGER, ts TEXT);
CREATE INDEX IF NOT EXISTS ix_steps_run ON step_logs(run_id);
CREATE TABLE IF NOT EXISTS sessions(
  session_id TEXT PRIMARY KEY, state_json TEXT NOT NULL, updated_at TEXT, expires_at TEXT);
CREATE TABLE IF NOT EXISTS fingerprints(
  key TEXT PRIMARY KEY, tokens_json TEXT NOT NULL, updated_at TEXT);
"""


class SQLiteStorage(Storage):
    """sqlite3 is blocking, so every call goes through asyncio.to_thread behind one lock.
    WAL mode keeps writes from concurrent workflows cheap."""

    def __init__(self, path: str = "swae.db"):
        self.path = path
        self._lock = threading.Lock()
        self._conn: sqlite3.Connection | None = None

    def _do(self, sql: str, params: tuple = (), fetch: bool = False):
        with self._lock:
            assert self._conn is not None, "storage not initialised"
            cur = self._conn.execute(sql, params)
            rows = cur.fetchall() if fetch else None
            self._conn.commit()
            return rows

    async def _x(self, sql: str, params: tuple = (), fetch: bool = False):
        return await asyncio.to_thread(self._do, sql, params, fetch)

    def _open(self) -> None:
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.executescript(_SCHEMA)
        if self.path != ":memory:":
            try:
                os.chmod(self.path, 0o600)  # the DB holds session cookies
            except OSError:
                pass

    async def init(self) -> None:
        if self._conn is None:
            await asyncio.to_thread(self._open)

    async def close(self) -> None:
        if self._conn is not None:
            await asyncio.to_thread(self._conn.close)
            self._conn = None

    async def save_run(self, state: RunState) -> None:
        state.updated_at = utcnow()
        await self._x(
            """INSERT INTO runs(run_id,workflow,status,state_json,created_at,updated_at)
               VALUES(?,?,?,?,?,?) ON CONFLICT(run_id) DO UPDATE SET
               status=excluded.status, state_json=excluded.state_json, updated_at=excluded.updated_at""",
            (state.run_id, state.workflow, state.status.value, state.model_dump_json(),
             state.created_at.isoformat(), state.updated_at.isoformat()))

    async def load_run(self, run_id: str) -> RunState | None:
        rows = await self._x("SELECT state_json FROM runs WHERE run_id=?", (run_id,), True)
        return RunState.model_validate_json(rows[0]["state_json"]) if rows else None

    async def list_runs(self, limit: int = 50) -> list[dict[str, Any]]:
        rows = await self._x("SELECT run_id,workflow,status,updated_at FROM runs ORDER BY updated_at DESC LIMIT ?",
                             (limit,), True)
        return [dict(r) for r in rows]

    async def log_step(self, run_id: str, rec: StepRecord) -> None:
        await self._x(
            "INSERT INTO step_logs(run_id,step_id,idx,attempt,status,error_kind,error,duration_ms,ts) VALUES(?,?,?,?,?,?,?,?,?)",
            (run_id, rec.step_id, rec.index, rec.attempt, rec.status, rec.error_kind,
             (rec.error or "")[:1000], rec.duration_ms, rec.ts.isoformat()))

    async def save_session(self, session_id: str, state: dict, expires_at: datetime) -> None:
        now = utcnow().isoformat()
        await self._x(
            """INSERT INTO sessions(session_id,state_json,updated_at,expires_at) VALUES(?,?,?,?)
               ON CONFLICT(session_id) DO UPDATE SET state_json=excluded.state_json,
               updated_at=excluded.updated_at, expires_at=excluded.expires_at""",
            (session_id, json.dumps(state), now, expires_at.isoformat()))

    async def load_session(self, session_id: str) -> tuple[dict, datetime] | None:
        rows = await self._x("SELECT state_json,expires_at FROM sessions WHERE session_id=?", (session_id,), True)
        if not rows:
            return None
        exp = datetime.fromisoformat(rows[0]["expires_at"])
        if exp.tzinfo is None:
            exp = exp.replace(tzinfo=timezone.utc)
        return json.loads(rows[0]["state_json"]), exp

    async def delete_session(self, session_id: str) -> None:
        await self._x("DELETE FROM sessions WHERE session_id=?", (session_id,))

    async def save_fingerprint(self, key: str, tokens: list[str]) -> None:
        await self._x(
            """INSERT INTO fingerprints(key,tokens_json,updated_at) VALUES(?,?,?)
               ON CONFLICT(key) DO UPDATE SET tokens_json=excluded.tokens_json, updated_at=excluded.updated_at""",
            (key, json.dumps(tokens), utcnow().isoformat()))

    async def load_fingerprint(self, key: str) -> list[str] | None:
        rows = await self._x("SELECT tokens_json FROM fingerprints WHERE key=?", (key,), True)
        return json.loads(rows[0]["tokens_json"]) if rows else None
