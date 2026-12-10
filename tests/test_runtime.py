"""Process-level regression tests for the dispatcher, receipts and lease recovery."""

import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from personal_agent.inbox import Inbox
from personal_agent.runtime import WorkerPool
from personal_agent.store import SCHEMA_VERSION, Store


class HangingModel:
    def chat(self, messages, *, tools):
        time.sleep(60)


class CrashingModel:
    def chat(self, messages, *, tools):
        os._exit(23)


def wait_for(condition, timeout=15):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if condition():
            return
        time.sleep(0.03)
    raise AssertionError("Timed out waiting for " + str(condition))


class RuntimeTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = Store(self.root / "tasks.sqlite3")

    def make_server(self):
        counts = Counter()
        lock = threading.Lock()
        blocked = threading.Event()
        unblock = threading.Event()

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                prompt = body["messages"][-1]["content"]
                with lock:
                    counts[prompt] += 1
                    attempt = counts[prompt]
                if prompt == "block" and attempt == 1:
                    blocked.set()
                    unblock.wait(45)
                if (prompt == "transient" and attempt == 1) or prompt == "persistent":
                    self.send_error(503)
                    return
                self.send_response(200)
                self.end_headers()
                try:
                    if prompt == "bad-json" and attempt == 1:
                        self.wfile.write(b'{"message":')
                    else:
                        self.wfile.write(json.dumps({"message": {"content": "reply " + prompt}}).encode())
                except OSError:
                    pass  # A killed client may leave a request running on the model server.

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        def cleanup_server():
            unblock.set()
            server.shutdown()
            server.server_close()
            worker.join()
        self.addCleanup(cleanup_server)
        return f"http://127.0.0.1:{server.server_port}", counts, blocked

    def serve(self, host, workers=2):
        proc = subprocess.Popen([sys.executable, "-u", "-m", "personal_agent", "--home", str(self.root),
                                 "serve", "--model", "test", "--host", host, "--workers", str(workers)],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        def stop():
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
        self.addCleanup(stop)
        return proc

    def test_killed_dispatcher_restarts_without_duplicate_delivery(self):
        host, counts, blocked = self.make_server()
        self.store.submit("one", "block")
        first = self.serve(host, workers=1)
        self.assertTrue(blocked.wait(10))
        first.kill()
        first.wait(timeout=3)
        second = self.serve(host, workers=1)
        wait_for(lambda: self.store.task("one")["state"] == "done")
        self.assertEqual(counts["block"], 2)
        self.assertEqual([r["text"] for r in self.store.history("one")], ["block", "reply block"])
        self.assertIsNone(second.poll())

    def test_force_stop_after_grace_requeues_without_spending_a_retry(self):
        host, _, blocked = self.make_server()
        self.store.submit("one", "block")
        proc = self.serve(host, workers=1)
        self.assertTrue(blocked.wait(10))
        proc.terminate()
        self.assertEqual(proc.wait(timeout=12), 0)
        row = self.store.task("one")
        self.assertEqual((row["state"], row["attempts"], row["token"]), ("queued", 0, None))
        self.serve(host)
        wait_for(lambda: self.store.task("one")["state"] == "done")

    def test_new_input_fences_blocked_request_and_releases_slot(self):
        host, counts, blocked = self.make_server()
        self.store.submit("week", "block")
        self.serve(host, workers=1)
        self.assertTrue(blocked.wait(10))
        self.store.submit("week", "updated")
        wait_for(lambda: self.store.task("week")["state"] == "done")
        self.assertEqual([r["text"] for r in self.store.history("week")], ["block", "updated", "reply updated"])
        self.assertEqual(counts["updated"], 1)

    def test_model_failures_are_local_and_back_off(self):
        host, counts, _ = self.make_server()
        for name in ["transient", "bad-json", "persistent", "healthy"]:
            self.store.submit(name, name)
        proc = self.serve(host, workers=4)
        wait_for(lambda: all(r["state"] in ("done", "failed") for r in self.store.tasks()), timeout=25)
        self.assertEqual(self.store.task("persistent")["state"], "failed")
        self.assertEqual(counts["persistent"], 3)
        for name in ("transient", "bad-json", "healthy"):
            self.assertEqual(self.store.history(name)[-1]["text"], "reply " + name)
        self.assertIsNone(proc.poll())

    def test_busy_database_recovers_without_exiting(self):
        host, _, _ = self.make_server()
        self.store.submit("ready", "ready")
        with sqlite3.connect(self.store.path) as lock:
            lock.execute("BEGIN IMMEDIATE")
            proc = self.serve(host, workers=1)
            time.sleep(1.5)
            self.assertIsNone(proc.poll())
            self.assertEqual(self.store.task("ready")["state"], "queued")
        wait_for(lambda: self.store.task("ready")["state"] == "done")
        self.assertIsNone(proc.poll())

    def test_two_dispatchers_drain_concurrent_inputs_without_duplicate_delivery(self):
        host, counts, _ = self.make_server()
        first, second = self.serve(host), self.serve(host)
        names = [f"work-{i}" for i in range(24)]
        with ThreadPoolExecutor(max_workers=6) as writers:
            list(writers.map(lambda name: self.store.submit(name, name), names))
        wait_for(lambda: all(row["state"] == "done" for row in self.store.tasks()), timeout=25)
        for name in names:
            self.assertEqual(counts[name], 1)
            self.assertEqual([r["text"] for r in self.store.history(name)], [name, "reply " + name])
        self.assertIsNone(first.poll())
        self.assertIsNone(second.poll())

    def test_worker_exit_and_lease_timeout_are_reclaimed(self):
        for model, lease, error in [(CrashingModel(), 30, "23"), (HangingModel(), 0.5, "lease expired")]:
            with self.subTest(model=type(model).__name__):
                store = Store(self.root / (type(model).__name__ + ".sqlite3"), lease_seconds=lease)
                store.submit("job", "work")
                pool = WorkerPool(store, model, 1)
                try:
                    pool.dispatch(threading.Event())
                    def reaped():
                        pool.reap()
                        return not pool.active
                    wait_for(reaped, timeout=10)
                    if isinstance(model, HangingModel):
                        # Before assigning its next lease, claim recovers the expired one.
                        job = store.claim()
                        self.assertEqual(job.thread, "job")
                    row = store.task("job")
                    self.assertIn(error, row["error"])
                    self.assertEqual(len(store.history("job")), 1)
                finally:
                    pool.close(0)

    def test_transient_inbox_read_is_retried_without_a_file_change(self):
        folder = self.root / "notes"
        folder.mkdir()
        (folder / "test.md").write_text("synthetic")
        inbox = Inbox(folder)
        with patch("personal_agent.inbox.read_text", side_effect=OSError("temporary")), redirect_stderr(io.StringIO()):
            inbox.scan(self.store)
        self.assertEqual(self.store.tasks(), [])
        inbox.scan(self.store)
        inbox.scan(self.store)
        [task] = self.store.tasks()
        self.assertEqual(len(self.store.history(task["thread"])), 1)

    def test_schema_failure_rolls_back_and_concurrent_reopen_succeeds(self):
        target = self.root / "new.sqlite3"
        with patch("personal_agent.store.workout.SCHEMA", "CREATE TABLE broken(;\n"):
            with self.assertRaises(sqlite3.OperationalError):
                Store(target)
        with sqlite3.connect(target) as conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT count(*) FROM sqlite_master WHERE type='table'").fetchone()[0], 0)
        gate = threading.Barrier(8)
        def start(n):
            gate.wait()
            Store(target).submit(str(n), "sample")
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(start, range(8)))
        reopened = Store(target)
        self.assertEqual(len(reopened.tasks()), 8)
        with reopened.connection() as conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
            self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")

    def test_reopening_existing_schema_and_polling_empty_queue_are_read_only(self):
        with sqlite3.connect(self.store.path) as locker:
            locker.execute("BEGIN IMMEDIATE")
            reopened = Store(self.store.path)
            self.assertIsNone(reopened.claim(timeout=0))
