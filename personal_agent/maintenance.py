"""Consistent SQLite snapshots, integrity checks, and coordinated restore."""

from __future__ import annotations

import os
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path
from urllib.parse import quote

from .store import SCHEMA_VERSION, Store


REQUIRED_TABLES = {
    "tasks", "events", "inbox_files", "task_options", "decisions",
    "workout_sets", "workout_drafts", "workout_draft_sets", "workout_draft_removed_rows",
}


def readonly(path):
    uri = "file:" + quote(str(Path(path).resolve()), safe="/") + "?mode=ro"
    return sqlite3.connect(uri, uri=True, timeout=10)


def verify_database(path):
    path = Path(path)
    if not path.is_file():
        raise FileNotFoundError(path)
    with closing(readonly(path)) as conn:
        integrity = [row[0] for row in conn.execute("PRAGMA integrity_check")]
        if integrity != ["ok"]:
            raise ValueError("SQLite integrity check failed: " + "; ".join(integrity[:5]))
        foreign_keys = list(conn.execute("PRAGMA foreign_key_check"))
        if foreign_keys:
            raise ValueError(f"SQLite foreign-key check failed for {len(foreign_keys)} row(s)")
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version != SCHEMA_VERSION:
            raise ValueError(f"Unsupported database schema version {version}")
        tables = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )}
        missing = REQUIRED_TABLES - tables
        if missing:
            raise ValueError("Missing tables: " + ", ".join(sorted(missing)))
        states = {row[0] for row in conn.execute("SELECT DISTINCT state FROM tasks")}
        if states - {"queued", "running", "done", "failed"}:
            raise ValueError("Database contains an unknown task state")
        inconsistent = conn.execute(
            """SELECT count(*) FROM tasks AS task WHERE
                 (task.state='running' AND (task.token IS NULL OR task.expires IS NULL)) OR
                 (task.state!='running' AND (task.token IS NOT NULL OR task.expires IS NOT NULL)) OR
                 (task.state='done' AND NOT EXISTS
                    (SELECT 1 FROM events WHERE events.thread=task.thread AND events.role='assistant')) OR
                 (task.state='failed' AND task.error IS NULL)"""
        ).fetchone()[0]
        if inconsistent:
            raise ValueError(f"Database contains {inconsistent} inconsistent task record(s)")
        return {
            "schema": version,
            "tasks": conn.execute("SELECT count(*) FROM tasks").fetchone()[0],
            "events": conn.execute("SELECT count(*) FROM events").fetchone()[0],
            "training_sets": conn.execute("SELECT count(*) FROM workout_sets").fetchone()[0],
            "drafts": conn.execute("SELECT count(*) FROM workout_drafts").fetchone()[0],
            "decisions": conn.execute("SELECT count(*) FROM decisions").fetchone()[0],
            "running": conn.execute("SELECT count(*) FROM tasks WHERE state='running'").fetchone()[0],
        }


def sync_directory(directory):
    descriptor = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def prepare_target(path, source):
    destination = Path(path).expanduser().absolute()
    parent = destination.parent.resolve(strict=True)
    destination = parent / destination.name
    if destination.resolve(strict=False) == source.resolve(strict=True):
        raise ValueError("The backup path must differ from the live database")
    return destination


def backup_database(store: Store, path, *, overwrite=False):
    destination = prepare_target(path, store.path)
    if destination.exists() and not overwrite:
        raise FileExistsError(f"Backup already exists: {destination}")
    descriptor, temporary = tempfile.mkstemp(prefix=f".{destination.name}.", suffix=".tmp", dir=destination.parent)
    os.close(descriptor)
    temporary = Path(temporary)
    try:
        with store.maintenance_lock():
            with closing(readonly(store.path)) as source, closing(sqlite3.connect(temporary)) as target:
                source.backup(target, pages=128, sleep=0.01)
            verify_database(temporary)
            descriptor = os.open(temporary, os.O_RDONLY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
            if overwrite:
                os.replace(temporary, destination)
            else:
                os.link(temporary, destination)
                temporary.unlink()
            sync_directory(destination.parent)
        return verify_database(destination)
    finally:
        temporary.unlink(missing_ok=True)


def restore_database(store: Store, source_path):
    source_path = Path(source_path).expanduser().resolve(strict=True)
    if source_path == store.path.resolve(strict=False):
        raise ValueError("The restore source must differ from the live database")
    verify_database(source_path)
    descriptor, temporary = tempfile.mkstemp(
        prefix=f".{store.path.name}.restore.", suffix=".tmp", dir=store.path.parent,
    )
    os.close(descriptor)
    temporary = Path(temporary)
    try:
        with store.service_lock(exclusive=True, timeout=0):
            with store.maintenance_lock(exclusive=True):
                with closing(readonly(store.path)) as live:
                    active = live.execute("SELECT count(*) FROM tasks WHERE state='running'").fetchone()[0]
                    if active:
                        raise ValueError("Wait for running tasks before restoring the database")
                with closing(readonly(source_path)) as source, closing(sqlite3.connect(temporary)) as target:
                    source.backup(target, pages=128, sleep=0.01)
                os.chmod(temporary, 0o600)
                with closing(sqlite3.connect(temporary)) as recovered:
                    changed = recovered.execute(
                        """UPDATE tasks SET state='queued', ready=0, token=NULL, expires=NULL, error=NULL,
                           attempts=max(attempts-1, 0) WHERE state='running'"""
                    ).rowcount
                    recovered.commit()
                verify_database(temporary)
                descriptor = os.open(temporary, os.O_RDONLY)
                try:
                    os.fsync(descriptor)
                finally:
                    os.close(descriptor)
                with closing(sqlite3.connect(store.path, timeout=10)) as live:
                    result = live.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                    if result and result[0]:
                        raise sqlite3.OperationalError("Could not checkpoint the live database")
                    mode = live.execute("PRAGMA journal_mode=DELETE").fetchone()[0]
                    if mode.lower() != "delete":
                        raise sqlite3.OperationalError("Could not close the live database journal")
                for suffix in ("-wal", "-shm"):
                    Path(str(store.path) + suffix).unlink(missing_ok=True)
                os.replace(temporary, store.path)
                sync_directory(store.path.parent)
        return changed, verify_database(store.path)
    finally:
        temporary.unlink(missing_ok=True)
