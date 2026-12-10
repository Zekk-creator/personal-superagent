"""Durable thread routing, ordered input events, and fenced worker leases."""

from __future__ import annotations

import sqlite3
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Job:
    thread: str
    revision: int
    token: str


MAX_ATTEMPTS = 3
LEASE_SECONDS = 150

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
"""


class Store:
    def __init__(self, path: Path):
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path = path
        with self.connection() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(SCHEMA)

    @contextmanager
    def connection(self, *, write=False):
        conn = sqlite3.connect(self.path, timeout=10, isolation_level=None)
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

    def submit(self, thread, message, attachment=None, *, source=None):
        """Source is an optional (absolute inbox path, content digest) pair."""
        with self.connection(write=True) as conn:
            if source:
                path, digest = source
                row = conn.execute("SELECT digest FROM inbox_files WHERE path=?", (path,)).fetchone()
                if row and row["digest"] == digest:
                    return False
                conn.execute("INSERT OR REPLACE INTO inbox_files VALUES (?, ?)", source)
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
        return True

    def claim(self):
        with self.connection(write=True) as conn:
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
                (job.token, now + LEASE_SECONDS, job.thread),
            )
            return job

    def renew(self, job):
        """Check for new input before each model call and fence expired workers."""
        with self.connection(write=True) as conn:
            now = time.time()
            return bool(conn.execute(
                """UPDATE tasks SET expires=? WHERE thread=? AND token=?
                   AND revision=? AND expires>?""",
                (now + LEASE_SECONDS, job.thread, job.token, job.revision, now),
            ).rowcount)

    def finish(self, job, *, reply=None, error=None):
        with self.connection(write=True) as conn:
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
