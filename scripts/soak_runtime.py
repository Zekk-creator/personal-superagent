"""Run a long-lived mock-model soak test and sample Agent process resources."""

from __future__ import annotations

import argparse
import json
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from personal_agent.store import Store


def resource_sample(service_pid):
    output = subprocess.check_output(["ps", "-axo", "pid=,ppid=,rss="], text=True)
    processes = {}
    for line in output.splitlines():
        pid, parent, rss = map(int, line.split())
        processes[pid] = (parent, rss)
    descendants = {service_pid}
    while True:
        additions = {pid for pid, (parent, _) in processes.items() if parent in descendants}
        if additions <= descendants:
            break
        descendants |= additions
    rss_kb = sum(processes[pid][1] for pid in descendants if pid in processes)
    descriptors = 0
    for pid in descendants:
        proc_fd = Path(f"/proc/{pid}/fd")
        if proc_fd.is_dir():
            descriptors += len(list(proc_fd.iterdir()))
        elif subprocess.run(["lsof", "-nP", "-p", str(pid)], capture_output=True).returncode == 0:
            result = subprocess.run(["lsof", "-nP", "-p", str(pid)], capture_output=True, text=True)
            descriptors += max(0, len(result.stdout.splitlines()) - 1)
    return {"processes": len(descendants), "rss_kb": rss_kb, "file_descriptors": descriptors}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--duration", type=int, default=600, help="soak duration in seconds (default: 600)")
    parser.add_argument("--rate", type=float, default=1, help="new independent tasks per second (default: 1)")
    parser.add_argument("--sample", type=int, default=30, help="resource sample interval in seconds")
    args = parser.parse_args()
    if args.duration < 1 or args.rate <= 0 or args.sample < 1:
        parser.error("duration, rate, and sample interval must be positive")

    request_count = Counter()
    request_lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            prompt = request["messages"][-1]["content"]
            with request_lock:
                request_count[prompt] += 1
            response = json.dumps({"message": {"role": "assistant", "content": "Recorded: " + prompt}})
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(response.encode())

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()

    with tempfile.TemporaryDirectory(prefix="personal-agent-soak-") as temporary:
        root = Path(temporary)
        store = Store(root / "tasks.sqlite3")
        service = subprocess.Popen([
            sys.executable, "-u", "-m", "personal_agent", "--home", temporary, "serve",
            "--model", "soak-fixture", "--host", f"http://127.0.0.1:{server.server_port}",
            "--workers", "2",
        ], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        created = 0
        start = time.monotonic()
        next_submit = start
        next_sample = start
        samples = []
        try:
            print(json.dumps({"event": "started", "duration_seconds": args.duration,
                              "tasks_per_second": args.rate, "sample_seconds": args.sample}), flush=True)
            while time.monotonic() < start + args.duration:
                if service.poll() is not None:
                    raise RuntimeError("Agent service exited: " + service.stderr.read()[-2000:])
                now = time.monotonic()
                if now >= next_submit:
                    store.submit(f"soak-{created:08d}", f"sample task {created}")
                    created += 1
                    next_submit += 1 / args.rate
                    if next_submit < now:
                        next_submit = now + 1 / args.rate
                if now >= next_sample:
                    sample = resource_sample(service.pid)
                    sample["elapsed_seconds"] = round(now - start, 1)
                    samples.append(sample)
                    print(json.dumps({"event": "sample", **sample}), flush=True)
                    next_sample += args.sample
                time.sleep(0.05)

            deadline = time.monotonic() + 90
            while time.monotonic() < deadline:
                if service.poll() is not None:
                    raise RuntimeError("Agent service exited during drain: " + service.stderr.read()[-2000:])
                with store.connection() as conn:
                    counts = dict(conn.execute("SELECT state, count(*) FROM tasks GROUP BY state"))
                if counts.get("done", 0) == created and len(counts) == 1:
                    break
                time.sleep(0.25)
            else:
                raise TimeoutError(f"Worker drain timed out: {counts}")

            with store.connection() as conn:
                integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
                foreign_keys = list(conn.execute("PRAGMA foreign_key_check"))
            with request_lock:
                requests = sum(request_count.values())
            if integrity != "ok" or foreign_keys or requests != created:
                raise AssertionError({"integrity": integrity, "foreign_keys": len(foreign_keys),
                                      "requests": requests, "tasks": created})
            service.terminate()
            service.wait(timeout=15)
            report = {
                "event": "complete", "duration_seconds": round(time.monotonic() - start, 1),
                "tasks_created": created, "model_requests": requests, "task_states": counts,
                "integrity_check": integrity, "foreign_key_violations": len(foreign_keys),
                "samples": len(samples),
                "rss_kb_min": min(s["rss_kb"] for s in samples),
                "rss_kb_max": max(s["rss_kb"] for s in samples),
                "file_descriptors_min": min(s["file_descriptors"] for s in samples),
                "file_descriptors_max": max(s["file_descriptors"] for s in samples),
                "service_exit": service.returncode,
            }
            print(json.dumps(report), flush=True)
        finally:
            if service.poll() is None:
                service.terminate()
                try:
                    service.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    service.kill()
                    service.wait()
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    main()
