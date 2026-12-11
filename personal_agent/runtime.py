"""Supervise leased jobs in disposable processes. SQLite remains the source of truth."""

from __future__ import annotations

import multiprocessing
import os
import signal
import sqlite3
import sys
import threading
import time
from multiprocessing.connection import wait

from .model import run_job
from .store import is_busy

POLL_SECONDS = 0.5
SHUTDOWN_GRACE = 5


def run_child(store, job, model):
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    parent = multiprocessing.parent_process()

    def watch_parent():
        wait([parent.sentinel])
        try:
            store.release(job, timeout=0.25)
        finally:
            os._exit(1)

    threading.Thread(target=watch_parent, daemon=True).start()
    try:
        run_job(store, job, model)
    except Exception as exc:
        # Unexpected exceptions are charged to this job, not to the dispatcher.
        store.finish(job, error=f"{type(exc).__name__}: {exc}")


def stop_process(process):
    if process.is_alive():
        process.terminate()
        process.join(timeout=0.5)
        if process.is_alive():
            process.kill()
    process.join()


class WorkerPool:
    def __init__(self, store, model, limit):
        self.store = store
        self.model = model
        self.limit = limit
        self.active = {}
        self.context = multiprocessing.get_context("spawn")

    def reap(self):
        leases = self.store.live_tokens(self.active)
        now = time.time()
        for job, process in list(self.active.items()):
            lease = leases.get(job.token)
            current = lease is not None and lease["revision"] == job.revision
            if current and lease["expires"] > now and process.is_alive():
                continue
            stop_process(process)
            if lease is not None and not current:
                self.store.release(job, timeout=0.25)
            elif current and lease["expires"] > now:
                self.store.finish(job, error=f"Worker exited before delivery (exit code {process.exitcode})",
                                  timeout=0.25)
            # Expired leases are recovered atomically by claim, including retry limits.
            process.close()
            del self.active[job]

    def dispatch(self, stopped):
        while len(self.active) < self.limit and not stopped.is_set():
            job = self.store.claim(timeout=0.25)
            if job is None:
                break
            process = self.context.Process(target=run_child, args=(self.store, job, self.model), daemon=True)
            try:
                process.start()
                self.active[job] = process
            except OSError:
                try:
                    self.store.release(job, timeout=0.25)
                finally:
                    process.close()
                raise

    def close(self, grace):
        deadline = time.monotonic() + grace
        try:
            while self.active and time.monotonic() < deadline:
                try:
                    self.reap()
                except sqlite3.OperationalError as exc:
                    if not is_busy(exc):
                        raise
                if self.active:
                    time.sleep(0.05)
        finally:
            for job, process in self.active.items():
                stop_process(process)
                process.close()
                try:
                    self.store.release(job, timeout=0.25)
                except sqlite3.Error as exc:
                    print(f"Could not requeue {job.thread}; lease recovery will retry: {exc}", file=sys.stderr)
            self.active.clear()


def run_service(store, model, workers, inbox, stopped, *, poll=POLL_SECONDS, grace=SHUTDOWN_GRACE):
    with store.service_lock():
        pool = WorkerPool(store, model, workers)
        last_error = None
        inbox_error = None
        try:
            while not stopped.is_set():
                try:
                    pool.reap()
                    if inbox:
                        try:
                            inbox.scan(store)
                            inbox_error = None
                        except OSError as exc:
                            if str(exc) != inbox_error:
                                inbox_error = str(exc)
                                print(f"Inbox unavailable: {exc}", file=sys.stderr, flush=True)
                    pool.dispatch(stopped)
                    last_error = None
                except (sqlite3.OperationalError, OSError) as exc:
                    if isinstance(exc, sqlite3.OperationalError) and not is_busy(exc):
                        raise
                    if str(exc) != last_error:
                        print(f"Dispatcher will retry: {exc}", file=sys.stderr, flush=True)
                        last_error = str(exc)
                stopped.wait(poll)
        finally:
            pool.close(grace)
