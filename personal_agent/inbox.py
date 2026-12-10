"""Turn new and changed text files into idempotent thread events."""

from __future__ import annotations

import hashlib
import os
import stat
import sys
from pathlib import Path

MAX_BYTES = 64 * 1024
INBOX_BRIEF = (
    "请整理这份最新笔记。列出已确定的事项、待办和仍需我决定的问题。"
    "只引用笔记里有依据的信息，保留我在这个任务里追加的要求。"
)


def read_text(path: Path):
    flags = os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0)
    with os.fdopen(os.open(path, flags), "rb") as file:
        if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
            raise ValueError("expected a regular file")
        data = file.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError("note exceeds 64 KiB")
    return data.decode("utf-8-sig")


class Inbox:
    def __init__(self, directory: Path):
        self.directory = directory.resolve(strict=True)
        if not self.directory.is_dir():
            raise ValueError(f"Expected an inbox directory: {directory}")
        # The same filename in two inboxes must not share a task's context.
        self.namespace = hashlib.sha256(os.fsencode(self.directory)).hexdigest()[:10]
        self.stamps = {}
        self.read_errors = {}

    def scan(self, store):
        seen = {}
        read_errors = {}
        for path in sorted(self.directory.iterdir()):
            if path.name.startswith(".") or path.suffix.lower() not in (".txt", ".md"):
                continue
            try:
                info = path.lstat()
                if not stat.S_ISREG(info.st_mode):
                    continue
                stamp = (info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
                if self.stamps.get(path) == stamp:
                    seen[path] = stamp
                    continue
                body = read_text(path)
                digest = hashlib.sha256(body.encode()).hexdigest()
                thread = f"inbox/{self.namespace}/{path.name}"
                if store.submit(thread, INBOX_BRIEF, (path.name, body), source=(str(path), digest)):
                    print(f"queued  {thread}", flush=True)
                seen[path] = stamp
            except FileNotFoundError:
                continue
            except ValueError as exc:
                seen[path] = stamp  # invalid content; try again when the file changes
                print(f"Skipped {path.name}: {exc}", file=sys.stderr)
            except OSError as exc:
                read_errors[path] = str(exc)
                if self.read_errors.get(path) != str(exc):
                    print(f"Will retry {path.name}: {exc}", file=sys.stderr)
        self.stamps = seen
        self.read_errors = read_errors
