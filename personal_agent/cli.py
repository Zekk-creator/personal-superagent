from __future__ import annotations

import argparse
import os
import signal
import sqlite3
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .inbox import Inbox, read_text
from .model import Ollama, run_job
from .store import Store


def parser():
    cli = argparse.ArgumentParser(prog="personal-agent", description="Personal tasks and note inbox")
    cli.add_argument("--home", type=Path, default=os.environ.get("PERSONAL_AGENT_HOME", "~/.personal-agent"),
                     help="directory for the private SQLite task history")
    commands = cli.add_subparsers(dest="command", required=True)
    send = commands.add_parser("send", help="start or continue a named task")
    send.add_argument("thread")
    send.add_argument("message")
    send.add_argument("--file", type=Path, help="attach a UTF-8 note (up to 64 KiB)")
    commands.add_parser("list", help="list tasks and their states")
    show = commands.add_parser("show", help="view a task and its replies")
    show.add_argument("thread")
    retry = commands.add_parser("retry", help="requeue a failed task")
    retry.add_argument("thread")
    serve = commands.add_parser("serve", help="run workers and optionally watch a note inbox")
    serve.add_argument("--model", default=os.environ.get("PERSONAL_AGENT_MODEL"), help="installed Ollama chat model")
    serve.add_argument("--host", default=os.environ.get("PERSONAL_AGENT_OLLAMA_URL", "http://127.0.0.1:11434"))
    serve.add_argument("--workers", type=int, default=2)
    serve.add_argument("--inbox", type=Path)
    return cli


def serve(store, args):
    if not args.model:
        raise ValueError("Select an installed Ollama model using --model or PERSONAL_AGENT_MODEL")
    if args.workers < 1 or args.workers > 32:
        raise ValueError("--workers must be between 1 and 32")
    inbox = Inbox(args.inbox) if args.inbox else None
    model = Ollama(args.model, args.host)
    stopped = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stopped.set())
    print(f"Workers ready ({args.model}, concurrency {args.workers}).", flush=True)
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        active = set()
        scan_error = None
        while not stopped.is_set():
            if inbox:
                try:
                    inbox.scan(store)
                    scan_error = None
                except OSError as exc:
                    if str(exc) != scan_error:
                        scan_error = str(exc)
                        print(f"Inbox unavailable: {exc}", file=sys.stderr, flush=True)
            for future in list(active):
                if future.done():
                    active.remove(future)
                    future.result()
            while len(active) < args.workers and not stopped.is_set():
                job = store.claim()
                if not job:
                    break
                active.add(pool.submit(run_job, store, job, model))
            stopped.wait(0.5)
        for future in active:
            future.result()


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        store = Store(args.home.expanduser() / "tasks.sqlite3")
        if args.command == "serve":
            serve(store, args)
        elif args.command == "send":
            thread = args.thread.strip()
            if not thread or "\n" in thread or len(thread) > 512:
                raise ValueError("Use a non-empty, single-line thread name of at most 512 characters")
            if not args.message.strip():
                raise ValueError("Provide a message")
            attachment = (args.file.name, read_text(args.file)) if args.file else None
            store.submit(thread, args.message, attachment)
            print(f"queued  {thread}")
        elif args.command == "list":
            for row in store.tasks():
                print(f"{row['state']:8}  {row['thread']}")
        elif args.command == "show":
            row = store.task(args.thread)
            if not row:
                raise ValueError(f"Unknown task: {args.thread}")
            print(f"{row['thread']}  [{row['state']}]")
            for event in store.history(args.thread):
                attachment = f"  [{event['name']}]" if event["name"] else ""
                print(f"\n{event['role']}{attachment}\n{event['text']}")
            if row["error"]:
                print(f"\nWorker: {row['error']}")
        elif args.command == "retry":
            if not store.retry(args.thread):
                raise ValueError("Only failed tasks can be retried; check personal-agent list")
            print(f"queued  {args.thread}")
        return 0
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(f"personal-agent: {exc}", file=sys.stderr)
        return 1
