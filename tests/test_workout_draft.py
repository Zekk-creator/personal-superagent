import contextlib
import io
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path

from personal_agent import workout, workout_draft as draft
from personal_agent.cli import main
from personal_agent.store import Store


class WorkoutDraftTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.store = Store(self.home / "tasks.sqlite3")
        self.sample = "卧推60公斤，8、8、6；俯卧撑12、10"
        self.day = "2026-12-10"

    def cli(self, *args, success=True):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = main(["--home", str(self.home), "workout", *args])
        self.assertEqual(code, 0 if success else 1, out.getvalue())
        return out.getvalue()

    def logged(self):
        with self.store.connection() as conn:
            return [tuple(r) for r in conn.execute("SELECT exercise, reps, grams FROM workout_sets ORDER BY id")]

    def test_cli_full_flow_survives_restart(self):
        view = self.cli("draft", self.sample, "--date", self.day)
        self.assertIn("2 个动作，共 5 组", view)
        self.assertIn("3. 卧推  60 kg × 6", view)
        self.assertIn("--home", view)
        self.assertEqual(self.logged(), [])
        self.assertEqual(self.cli("preview", "1"), view)
        self.assertIn("3. 卧推  60 kg × 7", self.cli("edit", "1", "3", "--reps", "7"))
        self.assertIn("已更新", self.cli("confirm", "1", "--revision", "1", success=False))
        self.assertEqual(self.logged(), [])
        self.cli("confirm", "1", "--revision", "2")
        self.assertIn("新增 0 组", self.cli("confirm", "1", "--revision", "2"))
        self.assertIn("已入库", self.cli("edit", "1", "5", "--reps", "9", success=False))
        self.assertEqual(self.logged(), [("卧推", 8, 60000), ("卧推", 8, 60000), ("卧推", 7, 60000),
                                         ("俯卧撑", 12, None), ("俯卧撑", 10, None)])
        self.assertEqual(workout.week_context(self.store, self.day)[1]["sets"], 5)

    def test_relative_and_explicit_dates(self):
        anchor = date(2026, 1, 1)
        parsed, _ = draft.parse("昨天俯卧撑12", today=anchor)
        self.assertEqual(parsed, "2025-12-31")
        self.assertEqual(draft.parse("2026-01-01 俯卧撑12", today=anchor)[0], "2026-01-01")
        with self.assertRaisesRegex(ValueError, "不一致"):
            draft.parse("昨天俯卧撑12", "2026-01-01", today=anchor)

    def test_spoken_input_changes_weight_and_keeps_exercise_order(self):
        _, rows = draft.parse("我今天练了卧推六十公斤，八、八，最后一组降到五十五公斤六次，然后做了俯卧撑十二、十")
        self.assertEqual(rows, [("卧推", 8, 60000), ("卧推", 8, 60000), ("卧推", 6, 55000),
                                ("俯卧撑", 12, None), ("俯卧撑", 10, None)])
        for transition in ["，接着换到", "，换成", "；换", "，"]:
            with self.subTest(transition=transition):
                _, rows = draft.parse("卧推60KG做8次" + transition + "55kg做6次")
                self.assertEqual(rows, [("卧推", 8, 60000), ("卧推", 6, 55000)])

    def test_explicit_bodyweight_decimal_and_repeated_sets(self):
        _, rows = draft.parse("卧推：六十二点五公斤，三组每组八次；自重深蹲10、8；俯卧撑负重5公斤6次")
        self.assertEqual(rows, [("卧推", 8, 62500)] * 3 + [("深蹲", 10, None), ("深蹲", 8, None), ("俯卧撑", 6, 5000)])

    def test_ambiguous_or_invalid_entry_creates_no_partial_draft(self):
        for text in ["俯卧撑12；卧推60，8、6", "卧推100磅8次", "卧推60公斤8次；最后一组忘了",
                     "卧推一百二公斤8次", "卧推60公斤0次", "俯卧撑101组每组2次"]:
            with self.subTest(text=text), self.assertRaises(ValueError):
                draft.create(self.store, text)
        with self.store.connection() as conn:
            for table in ["workout_drafts", "workout_draft_sets", "workout_sets"]:
                self.assertEqual(conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0)

    def test_edit_load_or_bodyweight_targets_one_row(self):
        key = draft.create(self.store, self.sample)
        draft.edit(self.store, key, 2, kg="57.5")
        draft.edit(self.store, key, 3, bodyweight=True)
        with self.assertRaises(ValueError):
            draft.edit(self.store, key, 6, reps=1)
        with self.assertRaises(ValueError):
            draft.edit(self.store, key, 1, reps=0)
        draft.confirm(self.store, key, 3)
        self.assertEqual([r[2] for r in self.logged()], [60000, 57500, None, None, None])

    def test_concurrent_confirmation_commits_once(self):
        key = draft.create(self.store, self.sample)
        with ThreadPoolExecutor(max_workers=6) as pool:
            writes = list(pool.map(lambda _: draft.confirm(self.store, key, 1), range(12)))
        self.assertEqual(writes.count(True), 1)
        self.assertEqual(len(self.logged()), 5)

    def test_commit_failure_rolls_back_all_sets_and_allows_retry(self):
        key = draft.create(self.store, self.sample)
        with self.store.connection(write=True) as conn:
            conn.execute("""CREATE TRIGGER simulate_failure BEFORE UPDATE OF confirmed ON workout_drafts
                            BEGIN SELECT RAISE(ABORT, 'simulated failure'); END""")
        with self.assertRaises(sqlite3.DatabaseError):
            draft.confirm(self.store, key, 1)
        self.assertEqual(self.logged(), [])
        self.assertIn("待确认", draft.preview(self.store, key))
        with self.store.connection(write=True) as conn:
            conn.execute("DROP TRIGGER simulate_failure")
        self.assertTrue(draft.confirm(self.store, key, 1))
        self.assertEqual(len(self.logged()), 5)
