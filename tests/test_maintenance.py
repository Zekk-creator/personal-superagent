import contextlib
import io
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from personal_agent import workout, workout_draft
from personal_agent.cli import main
from personal_agent.maintenance import backup_database, restore_database, verify_database
from personal_agent.store import Store


class MaintenanceTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = Store(self.root / "live" / "tasks.sqlite3")

    def seed(self, store, prefix):
        store.submit(prefix + "-done", "finished", ("meeting.md", "private snapshot"))
        job = store.claim()
        store.finish(job, reply="decision needed", questions=["Saturday or Sunday?"])
        store.submit(prefix + "-pending", "queued work")
        workout.record(store, "2026-12-08", "卧推", [8, 7], "57.5")
        draft = workout_draft.create(store, "卧推60公斤8、7", "2026-12-09")
        workout_draft.remove_set(store, draft, 1, 1)
        workout_draft.add_set(store, draft, 2, "卧推", 6, "55")
        return draft

    def test_online_backup_has_full_snapshot_during_concurrent_writes(self):
        self.store.submit("initial", "present before backup")
        backup_path = self.root / "snapshots" / "daily.sqlite3"
        backup_path.parent.mkdir()
        barrier = threading.Barrier(2)
        def write():
            barrier.wait()
            for number in range(60):
                self.store.submit(f"concurrent-{number}", "event")
        with ThreadPoolExecutor(max_workers=2) as pool:
            writer = pool.submit(write)
            barrier.wait()
            snapshot = backup_database(self.store, backup_path)
            writer.result(timeout=10)
        self.assertEqual(snapshot["schema"], 1)
        self.assertGreaterEqual(snapshot["tasks"], 1)
        self.assertEqual(verify_database(backup_path), snapshot)
        self.assertEqual(backup_path.stat().st_mode & 0o777, 0o600)
        self.assertFalse(list(backup_path.parent.glob("*.tmp")))
        with self.assertRaises(FileExistsError):
            backup_database(self.store, backup_path)
        self.store.submit("after-snapshot", "not in first snapshot")
        self.assertNotIn("after-snapshot", [r["thread"] for r in Store(backup_path).tasks()])
        updated = backup_database(self.store, backup_path, overwrite=True)
        self.assertIn("after-snapshot", [r["thread"] for r in Store(backup_path).tasks()])
        self.assertEqual(updated["tasks"], 62)

    def test_restore_recovers_working_set_drafts_decisions_and_queued_jobs(self):
        self.seed(self.store, "saved")
        backup_path = self.root / "saved.sqlite3"
        snapshot = backup_database(self.store, backup_path)
        self.store.submit("discard-me", "newer state")
        workout.record(self.store, "2026-12-10", "划船", [10], 40)
        active = self.store.claim()
        self.assertEqual(active.thread, "saved-pending")
        with self.assertRaisesRegex(ValueError, "running tasks"):
            restore_database(self.store, backup_path)
        self.store.release(active)
        requeued, restored = restore_database(self.store, backup_path)
        self.assertEqual(requeued, 0)
        self.assertEqual(restored, snapshot)
        self.assertIsNone(self.store.task("discard-me"))
        self.assertIsNotNone(self.store.task("saved-done"))
        self.assertEqual(self.store.task("saved-pending")["state"], "queued")
        self.assertEqual(self.store.history("saved-done")[-1]["text"], "decision needed")
        self.assertEqual(self.store.decisions("saved-done")[0]["question"], "Saturday or Sunday?")
        self.assertEqual(self.store.read_note("saved-done", "meeting.md", 0)["text"], "private snapshot")
        with self.store.connection() as conn:
            rows = workout.day_sets(conn, "2026-12-08")
            self.assertEqual([(r["grams"], r["reps"]) for r in rows], [(57500, 8), (57500, 7)])
        self.assertIn("3. 卧推", workout_draft.preview(self.store, 1))
        summary = verify_database(self.store.path)
        self.assertEqual((summary["training_sets"], summary["drafts"], summary["decisions"]), (2, 1, 1))

    def test_in_progress_tasks_inside_a_restored_snapshot_are_requeued(self):
        self.store.submit("running-task", "will be recovered")
        job = self.store.claim()
        backup_path = self.root / "running.sqlite3"
        self.assertEqual(backup_database(self.store, backup_path)["running"], 1)
        self.store.release(job)
        requeued, summary = restore_database(self.store, backup_path)
        row = self.store.task("running-task")
        self.assertEqual(requeued, 1)
        self.assertEqual(summary["running"], 0)
        self.assertEqual((row["state"], row["attempts"], row["token"], row["expires"]), ("queued", 0, None, None))
        replacement = self.store.claim()
        self.assertEqual(replacement.thread, job.thread)

    def test_restore_refuses_while_any_service_process_is_live(self):
        self.store.submit("done", "complete")
        job = self.store.claim()
        self.store.finish(job, reply="answer")
        backup = self.root / "service.sqlite3"
        backup_database(self.store, backup)
        with self.store.service_lock():
            with self.assertRaisesRegex(sqlite3.OperationalError, "agent service is running"):
                restore_database(self.store, backup)

    def test_cli_restore_refuses_a_live_service_then_succeeds_after_shutdown(self):
        self.store.submit("saved", "original")
        backup = self.root / "service-roundtrip.sqlite3"
        backup_database(self.store, backup)
        service = subprocess.Popen(
            [sys.executable, "-m", "personal_agent", "--home", str(self.store.path.parent),
             "serve", "--model", "offline-fixture"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            self.assertIn("Workers ready", service.stdout.readline())
            output = io.StringIO()
            with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
                code = main(["--home", str(self.store.path.parent), "db", "restore", str(backup)])
            self.assertEqual(code, 1)
            self.assertIn("agent service is running", output.getvalue())
            self.assertIsNone(service.poll())
        finally:
            service.terminate()
            service.wait(timeout=10)
            service.stdout.close()
            service.stderr.close()
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(main(["--home", str(self.store.path.parent), "db", "restore", str(backup)]), 0)
        self.assertIn("Database restored", output.getvalue())

    def test_corruption_and_schema_mismatch_are_rejected_before_restore(self):
        self.store.submit("keep", "existing")
        backup = self.root / "bad.sqlite3"
        backup_database(self.store, backup)
        self.store.submit("keep", "latest")
        with sqlite3.connect(backup) as conn:
            conn.execute("DROP TABLE workout_draft_removed_rows")
        with self.assertRaisesRegex(ValueError, "Missing tables"):
            verify_database(backup)
        with self.assertRaisesRegex(ValueError, "Missing tables"):
            restore_database(self.store, backup)
        self.assertEqual([r["text"] for r in self.store.history("keep")], ["existing", "latest"])
        with sqlite3.connect(backup) as conn:
            conn.execute("PRAGMA user_version=999")
        with self.assertRaisesRegex(ValueError, "Unsupported database schema"):
            verify_database(backup)

    def test_backup_verification_checks_task_lifecycle_invariants(self):
        self.store.submit("invalid", "no delivered reply")
        with self.store.connection(write=True) as conn:
            conn.execute("UPDATE tasks SET state='done' WHERE thread='invalid'")
        with self.assertRaisesRegex(ValueError, "inconsistent task"):
            verify_database(self.store.path)

    def test_bad_database_never_replaces_live_file(self):
        self.store.submit("keep", "latest")
        bad = self.root / "not-a-database.sqlite3"
        bad.write_bytes(b"not SQLite")
        with self.assertRaises(sqlite3.DatabaseError):
            verify_database(bad)
        with self.assertRaises(sqlite3.DatabaseError):
            restore_database(self.store, bad)
        self.assertEqual(self.store.history("keep")[-1]["text"], "latest")
        self.assertEqual(verify_database(self.store.path)["tasks"], 1)

    def test_failed_atomic_switch_keeps_the_live_database_intact(self):
        self.store.submit("keep", "current")
        backup = self.root / "snapshot.sqlite3"
        backup_database(self.store, backup)
        self.store.submit("keep", "latest")
        with patch("personal_agent.maintenance.os.replace", side_effect=OSError("simulated replace failure")):
            with self.assertRaisesRegex(OSError, "simulated replace failure"):
                restore_database(self.store, backup)
        self.assertEqual([r["text"] for r in self.store.history("keep")], ["current", "latest"])
        self.assertEqual(verify_database(self.store.path)["events"], 2)

    def test_file_lock_makes_maintenance_exclusive_and_times_out_cleanly(self):
        entered = threading.Event()
        release = threading.Event()
        submitted = threading.Event()
        def hold():
            with self.store.maintenance_lock(exclusive=True):
                entered.set()
                release.wait(2)
        thread = threading.Thread(target=hold)
        thread.start()
        self.assertTrue(entered.wait(1))
        def submit_after_unlock():
            self.store.submit("released", "this write waits for the restore lock")
            submitted.set()
        writer = threading.Thread(target=submit_after_unlock)
        writer.start()
        try:
            with self.assertRaisesRegex(sqlite3.OperationalError, "database is locked"):
                with self.store.maintenance_lock(timeout=0.05):
                    pass
            self.assertFalse(submitted.wait(0.1))
        finally:
            release.set()
            thread.join(timeout=3)
        writer.join(timeout=3)
        self.assertTrue(submitted.is_set())
        self.assertEqual(self.store.task("released")["state"], "queued")

    def test_maintenance_lock_coordinates_separate_agent_processes(self):
        script = (
            "import sys,time; from pathlib import Path; from personal_agent.store import Store; "
            "store=Store(Path(sys.argv[1])); "
            "lock=store.maintenance_lock(exclusive=True); lock.__enter__(); "
            "print('LOCKED',flush=True); time.sleep(0.7); lock.__exit__(None,None,None)"
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", script, str(self.store.path)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        def cleanup_process():
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            proc.stdout.close()
            proc.stderr.close()
        self.addCleanup(cleanup_process)
        self.assertEqual(proc.stdout.readline().strip(), "LOCKED")
        writer = threading.Thread(target=self.store.submit, args=("after-lock", "queued"))
        writer.start()
        time.sleep(0.1)
        self.assertTrue(writer.is_alive())
        writer.join(timeout=3)
        proc.wait(timeout=3)
        self.assertFalse(writer.is_alive())
        self.assertEqual(self.store.task("after-lock")["state"], "queued")

    def test_cli_backup_verify_restore_round_trip(self):
        self.seed(self.store, "cli")
        backup = self.root / "cli.sqlite3"
        def cli(*args):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(main(["--home", str(self.store.path.parent), "db", *args]), 0)
            return out.getvalue()
        self.assertIn("training_sets=2", cli("backup", str(backup)))
        self.assertIn("Backup verified", cli("verify", str(backup)))
        self.store.submit("extra", "discard")
        self.assertIn("Recovered 0", cli("restore", str(backup)))
        self.assertIsNone(self.store.task("extra"))
        self.assertIn("training_sets=2", cli("verify", str(self.store.path)))


if __name__ == "__main__":
    unittest.main()
