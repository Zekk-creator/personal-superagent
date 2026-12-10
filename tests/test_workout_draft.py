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

    def test_add_remove_then_confirm_preserves_row_identity_and_source(self):
        workout.record(self.store, "2026-12-08", "卧推", [8, 8, 7], 60)
        self.cli("repeat", "卧推", "--date", self.day)
        self.cli("remove-set", "1", "2", "--revision", "1")
        self.cli("add-set", "1", "卧推", "--reps", "6", "--kg", "57.5", "--revision", "2")
        self.cli("remove-set", "1", "4", "--revision", "3")
        preview = self.cli("add-set", "1", "俯卧撑", "--reps", "10", "--revision", "4")
        self.assertIn("5. 俯卧撑  自重 × 10", preview)
        self.cli("edit", "1", "4", "--reps", "5", success=False)
        self.cli("confirm", "1", "--revision", "4", success=False)
        self.cli("confirm", "1", "--revision", "5")
        self.cli("remove-set", "1", "3", "--revision", "5", success=False)
        self.assertEqual(self.logged(), [("卧推", 8, 60000), ("卧推", 8, 60000), ("卧推", 7, 60000),
                                         ("卧推", 8, 60000), ("卧推", 7, 60000), ("俯卧撑", 10, None)])

    def test_empty_draft_can_be_refilled_without_reusing_deleted_number(self):
        key = draft.create(self.store, "俯卧撑12")
        draft.remove_set(self.store, key, 1, 1)
        with self.assertRaisesRegex(ValueError, "没有训练组"):
            draft.confirm(self.store, key, 2)
        self.assertNotIn("确认入库：", draft.preview(self.store, key))
        self.assertEqual(self.logged(), [])
        draft.add_set(self.store, key, 2, "卧推", 5, 60)
        self.assertIn("2. 卧推", draft.preview(self.store, key))
        draft.confirm(self.store, key, 3)

    def test_concurrent_add_at_one_revision_only_appends_once(self):
        key = draft.create(self.store, "俯卧撑12")
        def add_once(_):
            try:
                draft.add_set(self.store, key, 1, "俯卧撑", 10)
                return True
            except ValueError as exc:
                self.assertIn("已更新", str(exc))
                return False
        with ThreadPoolExecutor(max_workers=6) as pool:
            self.assertEqual(list(pool.map(add_once, range(12))).count(True), 1)
        draft.confirm(self.store, key, 2)
        self.assertEqual(self.logged(), [("俯卧撑", 12, None), ("俯卧撑", 10, None)])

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

    def test_cli_repeat_copies_only_requested_exercise_and_preserves_source(self):
        self.cli("log", "卧推", "--date", "2026-12-07", "--kg", "50", "--reps", "10")
        self.cli("draft", "卧推60公斤8、8；俯卧撑12；卧推57.5公斤7", "--date", "2026-12-08")
        self.cli("confirm", "1", "--revision", "1")
        original = self.cli("day", "2026-12-08")
        self.assertEqual(original.splitlines()[1:], [
            "1. 卧推  60 kg × 8", "2. 卧推  60 kg × 8", "3. 俯卧撑  自重 × 12", "4. 卧推  57.5 kg × 7",
        ])
        self.assertIn("2 个动作，共 4 组、35 次", original)
        self.cli("log", "划船", "--date", "2026-12-09", "--kg", "40", "--reps", "9")
        pending = self.cli("repeat", "卧推", "--date", self.day)
        self.assertIn("复用 2026-12-08", pending)
        self.assertIn("3. 卧推  57.5 kg × 7", pending)
        self.assertNotIn("俯卧撑", pending)
        self.assertIn("没有已入库", self.cli("day", self.day))
        self.cli("edit", "2", "3", "--reps", "8")
        self.cli("confirm", "2", "--revision", "2")
        self.assertIn("新增 0 组", self.cli("confirm", "2", "--revision", "2"))
        self.assertIn("3. 卧推  57.5 kg × 8", self.cli("day", self.day))
        self.assertEqual(self.cli("day", "2026-12-08"), original)

    def test_repeat_uses_calendar_dates_and_excludes_target_future_and_pending(self):
        for day, reps in [(self.day, 1), ("2026-12-11", 2), ("2026-12-08", 3), ("2026-11-28", 4)]:
            workout.record(self.store, day, "俯卧撑", [reps])
        draft.create(self.store, "俯卧撑50", "2026-12-09")
        key = draft.repeat(self.store, "俯卧撑", self.day)
        self.assertIn("1. 俯卧撑  自重 × 3", draft.preview(self.store, key))
        historic = draft.repeat(self.store, "俯卧撑", "2026-12-01")
        self.assertIn("复用 2026-11-28", draft.preview(self.store, historic))
        exact = draft.repeat(self.store, "俯卧撑", self.day, "2026-11-28")
        self.assertIn("1. 俯卧撑  自重 × 4", draft.preview(self.store, exact))
        same_day = draft.repeat(self.store, "俯卧撑", self.day, self.day)
        self.assertIn("1. 俯卧撑  自重 × 1", draft.preview(self.store, same_day))

    def test_missing_or_invalid_source_does_not_create_a_draft(self):
        workout.record(self.store, "2026-12-08", "划船", [10], 40)
        for args in [
            ("卧推",), ("划船", "--from", "2026-12-07"), ("划船", "--from", "2026-12-11"),
            ("划船", "--from", "2026-02-30"), ("",),
        ]:
            self.cli("repeat", *args, "--date", self.day, success=False)
        self.cli("day", "2026-02-30", success=False)
        with self.store.connection() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM workout_drafts").fetchone()[0], 0)
        self.assertEqual(self.logged(), [("划船", 10, 40000)])

    def test_latest_day_ignores_future_dates_and_unconfirmed_drafts(self):
        workout.record(self.store, "9999-12-31", "深蹲", [1], 45)
        draft.create(self.store, "自重深蹲 10", "2000-02-02")
        self.assertIn("还没有已入库", self.cli("day"))
        workout.record(self.store, "2000-02-01", "深蹲", [10], 45)
        self.assertIn("2000-02-01", self.cli("day"))
        self.assertIn("45 kg × 1", self.cli("day", "9999-12-31"))

    def test_all_sets_are_copied_with_exact_stored_load_and_remain_a_snapshot(self):
        for count in (100, 5):
            workout.record(self.store, "2026-12-08", "器械训练", [2] * count, "1234.567")
        key = draft.repeat(self.store, "器械训练", self.day)
        workout.record(self.store, "2026-12-08", "器械训练", [5], 1)
        self.assertIn("105. 器械训练  1234.567 kg × 2", draft.preview(self.store, key))
        draft.confirm(self.store, key, 1)
        with self.store.connection() as conn:
            rows = workout.day_sets(conn, self.day)
        self.assertEqual([(r["grams"], r["reps"]) for r in rows], [(1234567, 2)] * 105)
