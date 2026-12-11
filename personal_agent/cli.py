from __future__ import annotations

import argparse
import os
import signal
import sqlite3
import sys
import threading
from datetime import date
from pathlib import Path

from .inbox import Inbox, read_text
from .model import Ollama
from .runtime import run_service
from .store import Store
from . import workout, workout_draft
from .maintenance import backup_database, restore_database, verify_database


def parser():
    cli = argparse.ArgumentParser(prog="personal-agent", description="Personal tasks and note inbox")
    cli.add_argument("--home", type=Path, default=os.environ.get("PERSONAL_AGENT_HOME", "~/.personal-agent"),
                     help="directory for the private SQLite task history")
    commands = cli.add_subparsers(dest="command", required=True)
    send = commands.add_parser("send", help="start or continue a named task")
    send.add_argument("thread")
    send.add_argument("message")
    send.add_argument("--file", type=Path, help="attach a UTF-8 note (up to 64 KiB)")
    send.add_argument("--decisions", action="store_true", help="enable the decision list for this task")
    train = commands.add_parser("workout", help="log strength training and review a week")
    training = train.add_subparsers(dest="action", required=True)
    log = training.add_parser("log", help="record the reps of each set at one load")
    log.add_argument("exercise")
    log.add_argument("--reps", type=int, nargs="+", required=True)
    log.add_argument("--kg", help="external weight in kilograms; omit for bodyweight")
    log.add_argument("--date", default=date.today().isoformat())
    history = training.add_parser("history", help="show recorded sets, newest first")
    history.add_argument("exercise")
    history.add_argument("--end", default=date.today().isoformat())
    history.add_argument("--offset", type=int, default=0)
    day = training.add_parser("day", help="show all confirmed sets on a training day in log order")
    day.add_argument("date", nargs="?", help="YYYY-MM-DD (defaults to the latest logged day through today)")
    repeat = training.add_parser("repeat", help="draft this exercise from an earlier training day")
    repeat.add_argument("exercise", help="exact exercise name as recorded")
    repeat.add_argument("--date", default=date.today().isoformat(), help="target date (default: today)")
    repeat.add_argument("--from", dest="source_day", help="exact source date (default: latest before target)")
    review = training.add_parser("review", help="start or continue a seven-day training review")
    review.add_argument("message", nargs="?", default="请复盘最近七天已记录的训练，概括训练天数、动作和组数。")
    review.add_argument("--end", default=date.today().isoformat())
    draft = training.add_parser("draft", help="preview a Chinese training entry, without logging its sets")
    draft.add_argument("text")
    draft.add_argument("--date", help="training date YYYY-MM-DD (defaults to the date in the entry or today)")
    preview = training.add_parser("preview", help="reopen a saved workout draft")
    preview.add_argument("id", type=int)
    edit = training.add_parser("edit", help="correct one numbered set in an open draft")
    edit.add_argument("id", type=int)
    edit.add_argument("position", type=int)
    edit.add_argument("--reps", type=int)
    load = edit.add_mutually_exclusive_group()
    load.add_argument("--kg")
    load.add_argument("--bodyweight", action="store_true")
    add = training.add_parser("add-set", help="append one set to a reviewed draft")
    add.add_argument("id", type=int)
    add.add_argument("exercise")
    add.add_argument("--reps", type=int, required=True)
    add.add_argument("--kg", help="kilograms; omit for bodyweight")
    add.add_argument("--revision", type=int, required=True)
    remove = training.add_parser("remove-set", help="remove one numbered set from a reviewed draft")
    remove.add_argument("id", type=int)
    remove.add_argument("position", type=int)
    remove.add_argument("--revision", type=int, required=True)
    confirm = training.add_parser("confirm", help="log all sets from a reviewed draft once")
    confirm.add_argument("id", type=int)
    confirm.add_argument("--revision", type=int, required=True, help="version displayed in the preview")
    decisions = commands.add_parser("decisions", help="list or answer open decisions from your tasks")
    choices = decisions.add_subparsers(dest="action", required=True)
    choices.add_parser("list")
    answer = choices.add_parser("answer")
    answer.add_argument("id", type=int)
    answer.add_argument("answer")
    db = commands.add_parser("db", help="create, inspect, and restore SQLite backups")
    db_commands = db.add_subparsers(dest="db_action", required=True)
    backup = db_commands.add_parser("backup", help="create a consistent online backup")
    backup.add_argument("path", type=Path)
    backup.add_argument("--overwrite", action="store_true", help="replace an existing backup atomically")
    verify = db_commands.add_parser("verify", help="check backup integrity and record counts")
    verify.add_argument("path", type=Path)
    restore = db_commands.add_parser("restore", help="replace the task database from a verified backup")
    restore.add_argument("path", type=Path)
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
    run_service(store, model, args.workers, inbox, stopped)


def workout_command(store, args):
    if args.action in ("draft", "repeat"):
        if args.action == "repeat":
            draft = workout_draft.repeat(store, args.exercise, args.date, args.source_day)
        else:
            draft = workout_draft.create(store, args.text, args.date)
        print(workout_draft.preview(store, draft))
    elif args.action == "day":
        print(workout.day_report(store, args.date))
    elif args.action == "preview":
        print(workout_draft.preview(store, args.id))
    elif args.action == "edit":
        workout_draft.edit(store, args.id, args.position, reps=args.reps, kg=args.kg, bodyweight=args.bodyweight)
        print(workout_draft.preview(store, args.id))
    elif args.action == "add-set":
        workout_draft.add_set(store, args.id, args.revision, args.exercise, args.reps, args.kg)
        print(workout_draft.preview(store, args.id))
    elif args.action == "remove-set":
        workout_draft.remove_set(store, args.id, args.revision, args.position)
        print(workout_draft.preview(store, args.id))
    elif args.action == "confirm":
        added = workout_draft.confirm(store, args.id, args.revision)
        print(f"草稿 #{args.id} 已入库。" if added else f"草稿 #{args.id} 已经入库，本次新增 0 组。")
    elif args.action == "log":
        workout.record(store, args.date, args.exercise, args.reps, args.kg)
        print(f"{args.date}  {args.exercise}  {len(args.reps)} sets recorded")
    elif args.action == "history":
        end = workout.iso_day(args.end)
        page = workout.history(store, args.exercise, end, None, args.offset)
        if not page["sets_newest_first"]:
            print("No recorded sets on this page.")
        for row in page["sets_newest_first"]:
            load = "bodyweight" if row["kg"] is None else f"{row['kg']:g} kg"
            print(f"{row['day']}  {args.exercise}  {load} × {row['reps']}")
        if page["next_offset"] is not None:
            print(f"Next page: --offset {page['next_offset']}")
    else:
        end = workout.iso_day(args.end)
        if not args.message.strip():
            raise ValueError("Provide a review request")
        thread = f"fitness/{end}"
        store.submit(thread, args.message, review_end=end)
        print(f"queued  {thread}")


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
            store.submit(thread, args.message, attachment, decisions=args.decisions)
            print(f"queued  {thread}")
        elif args.command == "workout":
            workout_command(store, args)
        elif args.command == "decisions":
            if args.action == "answer":
                thread = store.answer_decision(args.id, args.answer)
                print(f"queued  {thread}")
            else:
                rows = store.decisions()
                for row in rows:
                    print(f"#{row['id']}  {row['thread']}  {row['question']}")
                if not rows:
                    print("No pending decisions.")
        elif args.command == "db":
            if args.db_action == "backup":
                summary = backup_database(store, args.path, overwrite=args.overwrite)
                print(f"Backup created: {args.path.expanduser().absolute()}")
            elif args.db_action == "verify":
                summary = verify_database(args.path.expanduser())
                print(f"Backup verified: {args.path.expanduser().absolute()}")
            else:
                requeued, summary = restore_database(store, args.path)
                print(f"Database restored: {args.path.expanduser().absolute()}")
                print(f"Recovered {requeued} in-progress task(s) to the queue.")
            print("  " + ", ".join(f"{name}={value}" for name, value in summary.items()))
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
