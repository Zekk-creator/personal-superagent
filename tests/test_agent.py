import io
import json
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from personal_agent.inbox import Inbox
from personal_agent.model import Ollama, run_job
from personal_agent.store import Store


class AgentTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.store = Store(self.home / "tasks.sqlite3")

    def test_concurrent_dispatch_is_unique(self):
        for i in range(4):
            self.store.submit(str(i), "plan")
        with ThreadPoolExecutor(max_workers=8) as pool:
            jobs = list(pool.map(lambda _: self.store.claim(), range(12)))
        self.assertCountEqual([job.thread for job in jobs if job], ["0", "1", "2", "3"])

    def test_followup_supersedes_inflight_reply(self):
        self.store.submit("week", "make a plan")
        stale = self.store.claim()
        self.store.submit("week", "only Monday")
        self.assertIsNone(self.store.claim())
        self.store.finish(stale, reply="a whole week")
        fresh = self.store.claim()
        self.store.finish(fresh, reply="Monday plan")
        self.assertEqual([r["text"] for r in self.store.history("week")],
                         ["make a plan", "only Monday", "Monday plan"])

    def test_expired_worker_cannot_publish_after_restart(self):
        with patch("personal_agent.store.time.time", return_value=100):
            self.store.submit("meet", "notes")
            lost = self.store.claim()
        with patch("personal_agent.store.time.time", return_value=260):
            reopened = Store(self.store.path)
            new = reopened.claim()
            self.assertNotEqual(new.token, lost.token)
            self.assertFalse(reopened.renew(lost))
            reopened.finish(lost, reply="duplicate")
            reopened.finish(new, reply="recovered")
            self.assertEqual([e["text"] for e in reopened.history("meet")], ["notes", "recovered"])

    def test_errors_back_off_then_allow_manual_retry(self):
        self.store.submit("ideas", "draft")
        for now in [100, 110, 130]:
            with patch("personal_agent.store.time.time", return_value=now):
                job = self.store.claim()
                self.store.finish(job, error="offline")
                self.assertIsNone(self.store.claim())
        self.assertEqual(self.store.task("ideas")["state"], "failed")
        self.assertEqual(self.store.task("ideas")["error"], "offline")
        self.assertTrue(self.store.retry("ideas"))
        self.store.finish(self.store.claim(), reply="draft ready")
        self.assertEqual(self.store.task("ideas")["state"], "done")

    def test_inbox_restart_and_edits(self):
        directory = self.home / "inbox"
        directory.mkdir()
        note = directory / "meeting.md"
        note.write_text("version one")
        (directory / "alias.md").symlink_to(note)
        (directory / "ignored.pdf").touch()
        with redirect_stdout(io.StringIO()):
            Inbox(directory).scan(self.store)
            Inbox(directory).scan(self.store)
            note.write_text("version two")
            Inbox(directory).scan(self.store)
        [task] = self.store.tasks()
        self.assertEqual(len(self.store.history(task["thread"])), 2)
        self.assertEqual(self.store.read_note(task["thread"], note.name, 0)["text"], "version two")

    def test_tool_reads_only_current_threads_snapshot(self):
        self.store.submit("work", "find the booking code", ("brief.md", "a" * 1500 + "W12"))
        self.store.submit("home", "private note", ("private.md", "H99"))
        requests = []

        class FakeModel:
            def chat(self, messages, *, tools):
                requests.append(json.loads(json.dumps(messages)))
                if len(requests) == 1:
                    return {"role": "assistant", "content": "", "tool_calls": [
                        {"function": {"name": "read_note", "arguments": {"name": name, "offset": offset}}}
                        for name, offset in [("private.md", 0), ("brief.md", 1500)]
                    ]}
                return {"role": "assistant", "content": "W12"}

        job = self.store.claim()
        run_job(self.store, job, FakeModel())
        self.assertNotIn("H99", str(requests))
        self.assertIn("Unknown note", requests[1][-2]["content"])
        self.assertEqual(json.loads(requests[1][-1]["content"])["text"], "W12")
        self.assertEqual(self.store.history("work")[-1]["text"], "W12")

    def test_ollama_http_protocol(self):
        received = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                received.append((self.path, json.load(io.BytesIO(self.rfile.read(int(self.headers["Content-Length"]))))))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"message":{"role":"assistant","content":"draft"}}')

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            self.store.submit("book", "plan")
            client = Ollama("test-model", f"http://127.0.0.1:{server.server_port}")
            run_job(self.store, self.store.claim(), client)
        finally:
            server.shutdown()
            server.server_close()
            thread.join()
        self.assertEqual(received[0][0], "/api/chat")
        self.assertFalse(received[0][1]["stream"])
        self.assertEqual(received[0][1]["model"], "test-model")
        self.assertEqual(self.store.history("book")[-1]["text"], "draft")

    def test_cli_submission_is_durable_without_service(self):
        args = [sys.executable, "-m", "personal_agent", "--home", str(self.home)]
        note = self.home / "brief.md"
        note.write_text("hello")
        subprocess.run(args + ["send", "reading", "summarize", "--file", str(note)],
                       capture_output=True, check=True)
        view = subprocess.check_output(args + ["show", "reading"], text=True)
        self.assertIn("[queued]", view)
        self.assertIn("brief.md", view)
        missing = subprocess.run(args + ["show", "other"], capture_output=True)
        self.assertNotEqual(missing.returncode, 0)


if __name__ == "__main__":
    unittest.main()
