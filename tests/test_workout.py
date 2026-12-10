import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from personal_agent import workout
from personal_agent.cli import main
from personal_agent.model import Ollama, TaskContext, parse_delivery, run_job
from personal_agent.store import Store


class WorkoutTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.store = Store(self.home / "tasks.sqlite3")
        self.thread = "fitness/2026-12-10"

    def review(self, message="卧推最近一次如何？"):
        self.store.submit(self.thread, message, review_end="2026-12-10")
        return TaskContext(self.store, self.thread)

    def test_seven_day_window_counts_logged_days_and_distinct_sets(self):
        for day, exercise, reps, kg in [
            ("2026-12-03", "卧推", [5], 52.5), ("2026-12-04", "卧推", [8, 8], 55),
            ("2026-12-08", "卧推", [8, 8, 6], 60), ("2026-12-08", "俯卧撑", [12, 10], None),
            ("2026-12-11", "卧推", [2], 65),
        ]:
            workout.record(self.store, day, exercise, reps, kg)
        snapshot, week = workout.week_context(self.store, "2026-12-10")
        self.assertEqual((week["logged_days"], week["sets"], week["reps"]), (2, 7, 60))
        sessions = workout.mentioned_sessions(self.store, "上次卧推", week["end"], snapshot)
        self.assertEqual(sessions[0]["day"], "2026-12-08")
        self.assertEqual([r["reps"] for r in sessions[0]["first_sets_in_logged_order"]], [8, 8, 6])
        self.assertEqual(sessions[0]["total_sets"], 3)
        dated = workout.history(self.store, "卧推", week["end"], snapshot, day="2026-12-04")
        self.assertEqual([(r["kg"], r["reps"]) for r in dated["sets_newest_first"]], [(55, 8), (55, 8)])
        future = workout.history(self.store, "卧推", week["end"], snapshot, day="2026-12-11")
        self.assertFalse(future["sets_newest_first"])
        self.assertIsNone(workout.history(self.store, "俯卧撑", week["end"], snapshot)["sets_newest_first"][0]["kg"])

    def test_detail_scope_snapshot_and_pagination(self):
        workout.record(self.store, "2026-12-01", "划船", [6] * 21, 32.5)
        context = self.review("统计天数")
        workout.record(self.store, "2026-12-09", "划船", [12], 40)
        self.assertNotIn("32.5", str(context.messages))
        p1 = context.invoke("get_exercise_history", {"exercise": "划船"})
        p2 = context.invoke("get_exercise_history", {"exercise": "划船", "offset": p1["next_offset"]})
        rows = p1["sets_newest_first"] + p2["sets_newest_first"]
        self.assertEqual(len(rows), 21)
        self.assertTrue(all(r["kg"] == 32.5 for r in rows))
        self.assertIsNone(p2["next_offset"])
        self.store.submit("普通任务", "看笔记", decisions=True)
        plain = TaskContext(self.store, "普通任务")
        self.assertNotIn("get_exercise_history", plain.tools)
        self.assertIn("error", plain.invoke("get_exercise_history", {"exercise": "划船"}))
        self.assertNotIn("Training log summary", str(plain.messages))

    def test_limited_previews_keep_correct_totals_and_unknowns(self):
        for i in range(10):
            workout.record(self.store, "2026-12-08", f"E{i}", [1] * 15)
        snapshot, week = workout.week_context(self.store, "2026-12-10")
        self.assertEqual(week["sets"], 150)
        self.assertEqual(week["exercise_count"], 10)
        self.assertEqual(len(week["exercises"]), 8)
        named = workout.mentioned_sessions(self.store, "E0 E1 E2 E3", week["end"], snapshot)
        self.assertEqual(len(named), 3)
        self.assertEqual(named[0]["total_sets"], 15)
        self.assertEqual(len(named[0]["first_sets_in_logged_order"]), 12)
        empty = workout.history(self.store, "无记录", week["end"], snapshot)
        self.assertEqual(empty["sets_newest_first"], [])

    def test_explicit_dated_request_recalls_correct_record_before_model_runs(self):
        workout.record(self.store, "2026-12-04", "卧推", [8], 55)
        workout.record(self.store, "2026-12-08", "卧推", [6], 60)
        context = self.review("12月4日卧推多少？也查一下 2025-12-04。")
        self.assertEqual([page["day_filter"] for page in context.pages], ["2026-12-04", "2025-12-04"])
        self.assertEqual(context.pages[0]["sets_newest_first"][0]["kg"], 55)
        self.assertFalse(context.pages[1]["sets_newest_first"])
        self.assertEqual(parse_delivery('{"reply":"确认","pending_decisions":["",{"question":"周末哪天？"}]}'),
                         ("确认", ["周末哪天？"]))

    def test_validation_leaves_no_partial_sets(self):
        for day, reps, kg in [
            ("2026-02-30", [8], 60), ("2026-12-08", [8, 0], 60),
            ("2026-12-08", [8], "nan"), ("2026-12-08", [8], "0.0005"),
        ]:
            with self.assertRaises(ValueError):
                workout.record(self.store, day, "卧推", reps, kg)
        self.assertEqual(workout.week_context(self.store, "2026-12-10")[1]["sets"], 0)

    def test_delivery_fallback_and_durable_answer(self):
        self.review()
        class PlainModel:
            def chat(self, messages, *, tools):
                return {"content": "周末想在哪天训练？"}

            def format_delivery(self, messages, draft):
                return parse_delivery(json.dumps({"reply": draft, "pending_decisions": [draft, draft]}))

        run_job(self.store, self.store.claim(), PlainModel())
        [choice] = self.store.decisions()
        reopened = Store(self.store.path)
        before = reopened.task(self.thread)["revision"]
        self.assertEqual(reopened.answer_decision(choice["id"], "周日"), self.thread)
        with self.assertRaises(ValueError):
            reopened.answer_decision(choice["id"], "周六")
        self.assertFalse(reopened.decisions())
        self.assertEqual(reopened.task(self.thread)["revision"], before + 1)
        self.assertIn("周日", reopened.history(self.thread)[-1]["text"])
        self.assertIn("周日", str(TaskContext(reopened, self.thread).messages))

    def test_formatting_after_a_tool_call_keeps_evidence_without_replaying_the_call(self):
        client = Ollama("test", "http://localhost")
        transcript = [
            {"role": "user", "content": "上次划船？"},
            {"role": "assistant", "tool_calls": [{"function": {"name": "get_exercise_history"}}]},
            {"role": "tool", "tool_name": "get_exercise_history", "content": "30 kg"},
        ]
        wrapped = '```json\n{"reply":"30 kg","pending_decisions":[]}\n```'
        with patch.object(client, "_request", return_value={"content": wrapped}) as request:
            self.assertEqual(client.format_delivery(transcript, "30 kg"), ("30 kg", []))
        payload = request.call_args.args[0]
        self.assertIn("format", payload)
        self.assertNotIn("tools", payload)
        self.assertFalse(any(m["role"] == "tool" or "tool_calls" in m for m in payload["messages"]))
        self.assertIn("Result of get_exercise_history: 30 kg", str(payload["messages"]))

    def test_stale_worker_and_bad_delivery_publish_no_decisions(self):
        self.review()
        stale = self.store.claim()
        self.store.submit(self.thread, "修改安排")
        self.store.finish(stale, reply="旧结果", questions=["旧问题？"])
        self.assertEqual(self.store.decisions(), [])
        class MalformedModel:
            def chat(self, messages, *, tools):
                return {"content": "plain draft"}

            def format_delivery(self, messages, draft):
                return parse_delivery('{"reply":"draft","pending_decisions":"invalid"}')
        run_job(self.store, self.store.claim(), MalformedModel())
        self.assertEqual(self.store.task(self.thread)["state"], "queued")
        self.assertFalse(self.store.decisions())

    def test_worker_dispatches_history_tool_and_publishes_structured_result(self):
        self.review("查历史")
        workout.record(self.store, "2026-11-01", "划船", [10], 30)
        responses = iter([
            {"role": "assistant", "tool_calls": [{"function": {"name": "get_exercise_history",
                                                              "arguments": {"exercise": "划船"}}}]},
            {"role": "assistant", "content": '{"reply":"模型把重量猜成99 kg","pending_decisions":["训练地点？"]}'},
        ])
        seen = []
        class Model:
            def chat(self, messages, *, tools):
                seen.append(messages[-1].copy())
                return next(responses)
        run_job(self.store, self.store.claim(), Model())
        self.assertEqual(seen[-1]["tool_name"], "get_exercise_history")
        self.assertEqual(json.loads(seen[-1]["content"])["sets_newest_first"][0]["kg"], 30)
        report = self.store.history(self.thread)[-1]["text"]
        self.assertIn("30 kg × 10", report)
        self.assertNotIn("99 kg", report)
        self.assertEqual(self.store.decisions()[0]["question"], "训练地点？")

    def test_public_cli_commands(self):
        def cli(*args):
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                self.assertEqual(main(["--home", str(self.home), *args]), 0)
            return output.getvalue()
        cli("workout", "log", "卧推", "--reps", "8", "6", "--kg", "60", "--date", "2026-12-08")
        self.assertIn("60 kg × 6", cli("workout", "history", "卧推", "--end", "2026-12-10"))
        self.assertIn(self.thread, cli("workout", "review", "--end", "2026-12-10"))
        job = self.store.claim()
        self.store.finish(job, reply="请选择日期", questions=["周六还是周日？"])
        self.assertIn("#1", cli("decisions", "list"))
        self.assertIn(self.thread, cli("decisions", "answer", "1", "周日"))
        self.assertIn("No pending", cli("decisions", "list"))
