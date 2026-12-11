"""Durable thread routing, ordered input events, and fenced worker leases."""

from __future__ import annotations

import fcntl
import os
import sqlite3
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from . import workout


@dataclass(frozen=True)
class Job:
    thread: str
    revision: int
    token: str


MAX_ATTEMPTS = 3
LEASE_SECONDS = 150
SCHEMA_VERSION = 1

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    thread TEXT PRIMARY KEY,
    state TEXT NOT NULL,
    revision INTEGER NOT NULL,
    updated REAL NOT NULL,
    ready REAL NOT NULL DEFAULT 0,
    token TEXT,
    expires REAL,
    attempts INTEGER NOT NULL DEFAULT 0,
    error TEXT
);
CREATE INDEX IF NOT EXISTS queued_tasks ON tasks(updated, thread) WHERE state='queued';
CREATE INDEX IF NOT EXISTS running_expiry ON tasks(expires) WHERE state='running';
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY,
    thread TEXT NOT NULL REFERENCES tasks(thread),
    role TEXT NOT NULL,
    text TEXT NOT NULL,
    name TEXT,
    body TEXT
);
CREATE INDEX IF NOT EXISTS thread_events ON events(thread, id);
CREATE TABLE IF NOT EXISTS inbox_files (
    path TEXT PRIMARY KEY,
    digest TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS task_options (
    thread TEXT PRIMARY KEY REFERENCES tasks(thread),
    review_end TEXT
);
CREATE TABLE IF NOT EXISTS decisions (
    id INTEGER PRIMARY KEY,
    thread TEXT NOT NULL REFERENCES tasks(thread),
    question TEXT NOT NULL,
    answer TEXT,
    UNIQUE(thread, question)
);
"""


def is_busy(exc):
    code = getattr(exc, "sqlite_errorcode", None)
    if code is not None:
        return (code & 0xff) in (5, 6)  # SQLITE_BUSY, SQLITE_LOCKED
    return str(exc).lower() in {"database is locked", "database table is locked", "database schema is locked"}


class Store:
    def __init__(self, path: Path, *, lease_seconds=LEASE_SECONDS):
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path = path
        self.lease_seconds = lease_seconds
        deadline = time.monotonic() + 10
        while True:
            try:
                self._initialize()
                break
            except sqlite3.OperationalError as exc:
                if not is_busy(exc) or time.monotonic() >= deadline:
                    raise
                time.sleep(0.05)

    def _initialize(self):
        with self.connection(timeout=0.25) as conn:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version > SCHEMA_VERSION:
                raise ValueError(f"Database schema {version} requires a newer personal-agent")
            if conn.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
                conn.execute("PRAGMA journal_mode=WAL")
            if version == SCHEMA_VERSION:
                return
            conn.execute("BEGIN IMMEDIATE")
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version > SCHEMA_VERSION:
                raise ValueError(f"Database schema {version} requires a newer personal-agent")
            if version < SCHEMA_VERSION:
                # executescript would implicitly commit before the migration.
                statement = ""
                for line in (SCHEMA + workout.SCHEMA).splitlines(keepends=True):
                    statement += line
                    if sqlite3.complete_statement(statement):
                        conn.execute(statement)
                        statement = ""
                conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            conn.commit()

    @contextmanager
    def connection(self, *, write=False, timeout=10):
        with self.maintenance_lock(timeout=timeout):
            conn = sqlite3.connect(self.path, timeout=timeout, isolation_level=None)
            conn.row_factory = sqlite3.Row
            try:
                conn.execute("PRAGMA foreign_keys=ON")
                if write:
                    conn.execute("BEGIN IMMEDIATE")
                yield conn
                if write:
                    conn.commit()
            finally:
                conn.close()

    @contextmanager
    def maintenance_lock(self, *, exclusive=False, timeout=10):
        """Coordinate snapshots and restore with all processes using this Store."""
        lock_path = self.path.with_name(self.path.name + ".maintenance.lock")
        descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        operation = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        deadline = time.monotonic() + timeout
        try:
            while True:
                try:
                    fcntl.flock(descriptor, operation | fcntl.LOCK_NB)
                    break
                except BlockingIOError as exc:
                    if time.monotonic() >= deadline:
                        raise sqlite3.OperationalError("database is locked") from exc
                    time.sleep(min(0.05, max(0, deadline - time.monotonic())))
            yield
        finally:
            os.close(descriptor)

    @contextmanager
    def service_lock(self, *, exclusive=False, timeout=None):
        """Let multiple services run while allowing restore to exclude all of them."""
        lock_path = self.path.with_name(self.path.name + ".service.lock")
        descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        operation = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        try:
            if timeout is None:
                fcntl.flock(descriptor, operation)
            else:
                deadline = time.monotonic() + timeout
                while True:
                    try:
                        fcntl.flock(descriptor, operation | fcntl.LOCK_NB)
                        break
                    except BlockingIOError as exc:
                        if time.monotonic() >= deadline:
                            raise sqlite3.OperationalError("agent service is running") from exc
                        time.sleep(min(0.05, max(0, deadline - time.monotonic())))
            yield
        finally:
            os.close(descriptor)

    def submit(self, thread, message, attachment=None, *, source=None, decisions=False, review_end=None):
        """Source is an optional (absolute inbox path, content digest) pair."""
        with self.connection(write=True) as conn:
            if source:
                path, digest = source
                row = conn.execute("SELECT digest FROM inbox_files WHERE path=?", (path,)).fetchone()
                if row and row["digest"] == digest:
                    return False
                conn.execute("INSERT OR REPLACE INTO inbox_files VALUES (?, ?)", source)
            self._add_input(conn, thread, message, attachment)
            if decisions or review_end:
                conn.execute(
                    """INSERT INTO task_options(thread, review_end) VALUES (?, ?)
                       ON CONFLICT(thread) DO UPDATE SET review_end=coalesce(excluded.review_end, review_end)""",
                    (thread, review_end),
                )
        return True

    @staticmethod
    def _add_input(conn, thread, message, attachment=None):
        now = time.time()
        conn.execute(
            """INSERT INTO tasks(thread, state, revision, updated) VALUES (?, 'queued', 1, ?)
               ON CONFLICT(thread) DO UPDATE SET
               state=CASE WHEN state='running' THEN 'running' ELSE 'queued' END,
               revision=revision+1, updated=excluded.updated, ready=0, attempts=0, error=NULL""",
            (thread, now),
        )
        name, body = attachment or (None, None)
        conn.execute(
            "INSERT INTO events(thread, role, text, name, body) VALUES (?, 'user', ?, ?, ?)",
            (thread, message, name, body),
        )

    def options(self, thread):
        with self.connection() as conn:
            return conn.execute("SELECT * FROM task_options WHERE thread=?", (thread,)).fetchone()

    def decisions(self, thread=None):
        with self.connection() as conn:
            if thread is None:
                return conn.execute("SELECT * FROM decisions WHERE answer IS NULL ORDER BY id").fetchall()
            return conn.execute(
                """SELECT * FROM decisions WHERE thread=?
                   ORDER BY (answer IS NULL) DESC, id DESC LIMIT 12""", (thread,),
            ).fetchall()

    def answer_decision(self, decision_id, answer):
        answer = answer.strip()
        if not answer:
            raise ValueError("Provide an answer")
        with self.connection(write=True) as conn:
            row = conn.execute(
                "SELECT thread, question FROM decisions WHERE id=? AND answer IS NULL", (decision_id,),
            ).fetchone()
            if row is None:
                raise ValueError("Unknown or already answered decision")
            conn.execute("UPDATE decisions SET answer=? WHERE id=?", (answer, decision_id))
            self._add_input(conn, row["thread"], f"已确认：{row['question']}\n我的回答：{answer}")
            return row["thread"]

    def claim(self, *, timeout=10):
        now = time.time()
        with self.connection(timeout=timeout) as conn:
            ready = conn.execute(
                """SELECT 1 FROM tasks WHERE state='queued' AND ready<=?
                   UNION ALL SELECT 1 FROM tasks WHERE state='running' AND expires<=? LIMIT 1""",
                (now, now),
            ).fetchone()
        if ready is None:
            return None
        # A competing service may have claimed the candidate since the read.
        with self.connection(write=True, timeout=timeout) as conn:
            now = time.time()
            conn.execute(
                """UPDATE tasks SET state=CASE WHEN attempts>=? THEN 'failed' ELSE 'queued' END,
                   token=NULL, expires=NULL, ready=0, error='Worker lease expired'
                   WHERE state='running' AND expires<=?""",
                (MAX_ATTEMPTS, now),
            )
            row = conn.execute(
                """SELECT thread, revision FROM tasks WHERE state='queued' AND ready<=?
                   ORDER BY updated, thread LIMIT 1""",
                (now,),
            ).fetchone()
            if row is None:
                return None
            job = Job(row["thread"], row["revision"], uuid.uuid4().hex)
            conn.execute(
                """UPDATE tasks SET state='running', attempts=attempts+1, token=?, expires=?
                   WHERE thread=?""",
                (job.token, now + self.lease_seconds, job.thread),
            )
            return job

    def renew(self, job):
        """Check for new input before each model call and fence expired workers."""
        with self.connection(write=True) as conn:
            now = time.time()
            return bool(conn.execute(
                """UPDATE tasks SET expires=? WHERE thread=? AND token=?
                   AND revision=? AND expires>?""",
                (now + self.lease_seconds, job.thread, job.token, job.revision, now),
            ).rowcount)

    def live_tokens(self, jobs):
        if not jobs:
            return {}
        tokens = tuple(job.token for job in jobs)
        marks = ",".join("?" for _ in tokens)
        with self.connection(timeout=0.25) as conn:
            rows = conn.execute(
                f"SELECT token, revision, expires FROM tasks WHERE state='running' AND token IN ({marks})", tokens,
            )
            return {r["token"]: r for r in rows}

    def release(self, job, *, timeout=10):
        """Return interrupted work to the queue without spending a model retry."""
        with self.connection(write=True, timeout=timeout) as conn:
            conn.execute(
                """UPDATE tasks SET state='queued', token=NULL, expires=NULL, ready=0,
                   attempts=CASE WHEN revision=? THEN max(attempts-1, 0) ELSE attempts END
                   WHERE thread=? AND state='running' AND token=?""",
                (job.revision, job.thread, job.token),
            )

    def finish(self, job, *, reply=None, error=None, questions=(), timeout=10):
        with self.connection(write=True, timeout=timeout) as conn:
            now = time.time()
            row = conn.execute(
                "SELECT * FROM tasks WHERE thread=? AND token=? AND expires>?",
                (job.thread, job.token, now),
            ).fetchone()
            if row is None:
                return
            ready = 0
            if row["revision"] != job.revision:
                state, error = "queued", None
            elif error is not None:
                state = "failed" if row["attempts"] >= MAX_ATTEMPTS else "queued"
                ready = now + 2 ** row["attempts"]
            elif reply:
                conn.execute(
                    "INSERT INTO events(thread, role, text) VALUES (?, 'assistant', ?)",
                    (job.thread, reply),
                )
                conn.executemany(
                    """INSERT INTO decisions(thread, question) VALUES (?, ?)
                       ON CONFLICT(thread, question) DO NOTHING""",
                    [(job.thread, question) for question in questions],
                )
                state = "done"
            else:
                raise ValueError("worker returned no result")
            conn.execute(
                """UPDATE tasks SET state=?, ready=?, token=NULL, expires=NULL, error=?, updated=?
                   WHERE thread=?""",
                (state, ready, error, now, job.thread),
            )

    def retry(self, thread):
        with self.connection(write=True) as conn:
            return bool(conn.execute(
                """UPDATE tasks SET state='queued', ready=0, attempts=0, error=NULL
                   WHERE thread=? AND state='failed'""", (thread,),
            ).rowcount)

    def tasks(self):
        with self.connection() as conn:
            return conn.execute("SELECT * FROM tasks ORDER BY updated DESC, thread").fetchall()

    def task(self, thread):
        with self.connection() as conn:
            return conn.execute("SELECT * FROM tasks WHERE thread=?", (thread,)).fetchone()

    def history(self, thread, *, recent=False):
        with self.connection() as conn:
            fields = "id, role, text, name"
            if recent:
                # Retain the original brief as well as the most recent turns.
                return conn.execute(
                    f"""SELECT {fields} FROM events WHERE thread=? AND
                        (id=(SELECT MIN(id) FROM events WHERE thread=?) OR
                         id IN (SELECT id FROM events WHERE thread=? ORDER BY id DESC LIMIT 16))
                        ORDER BY id""", (thread, thread, thread),
                ).fetchall()
            return conn.execute(
                f"SELECT {fields} FROM events WHERE thread=? ORDER BY id", (thread,),
            ).fetchall()

    def documents(self, thread):
        with self.connection() as conn:
            return conn.execute(
                """SELECT name, length(body) AS size, substr(body, 1, 1200) AS preview
                   FROM events WHERE id IN
                   (SELECT max(id) FROM events WHERE thread=? AND name IS NOT NULL GROUP BY name)
                   ORDER BY id DESC LIMIT 12""", (thread,),
            ).fetchall()

    def read_note(self, thread, name, offset):
        with self.connection() as conn:
            row = conn.execute(
                """SELECT substr(body, ?, 6000) AS part, length(body) AS size FROM events
                   WHERE thread=? AND name=? ORDER BY id DESC LIMIT 1""",
                (offset + 1, thread, name),
            ).fetchone()
            if row is None:
                return {"error": "Unknown note in this thread"}
            end = offset + len(row["part"])
            return {"text": row["part"], "next_offset": end if end < row["size"] else None}
