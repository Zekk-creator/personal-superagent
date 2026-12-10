"""Strength-training records and a bounded, repeatable view for one review."""

from __future__ import annotations

from datetime import date
from decimal import Decimal, InvalidOperation
import re


SCHEMA = """
CREATE TABLE IF NOT EXISTS workout_sets (
    id INTEGER PRIMARY KEY,
    day TEXT NOT NULL,
    exercise TEXT NOT NULL,
    reps INTEGER NOT NULL CHECK(reps > 0),
    grams INTEGER CHECK(grams >= 0)
);
CREATE INDEX IF NOT EXISTS workout_exercise_day ON workout_sets(exercise, day, id);
CREATE INDEX IF NOT EXISTS workout_day ON workout_sets(day);
CREATE TABLE IF NOT EXISTS workout_drafts (
    id INTEGER PRIMARY KEY,
    day TEXT NOT NULL,
    source TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1,
    confirmed INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS workout_draft_sets (
    draft_id INTEGER NOT NULL REFERENCES workout_drafts(id),
    position INTEGER NOT NULL,
    exercise TEXT NOT NULL,
    reps INTEGER NOT NULL CHECK(reps > 0),
    grams INTEGER CHECK(grams >= 0),
    PRIMARY KEY (draft_id, position)
);
CREATE TABLE IF NOT EXISTS workout_draft_removed_rows (
    draft_id INTEGER NOT NULL REFERENCES workout_drafts(id),
    position INTEGER NOT NULL,
    PRIMARY KEY (draft_id, position)
);
"""


def iso_day(value):
    try:
        parsed = date.fromisoformat(value)
    except (ValueError, TypeError) as exc:
        raise ValueError("Use a date in YYYY-MM-DD format") from exc
    if value != parsed.isoformat():
        raise ValueError("Use a date in YYYY-MM-DD format")
    return value


def dates_in_request(text, end):
    """Resolve explicit ISO or Chinese calendar dates against the review year."""
    pattern = r"(?<!\d)(\d{4})-(\d{2})-(\d{2})(?!\d)|(?:(\d{4})年)?(\d{1,2})月(\d{1,2})[日号]"
    found = []
    for match in re.finditer(pattern, text):
        year, month, day = match.groups()[:3] if match[1] else match.groups()[3:]
        try:
            value = date(int(year or end[:4]), int(month), int(day)).isoformat()
        except ValueError:
            continue
        if value not in found:
            found.append(value)
        if len(found) == 2:
            break
    return found


def validate_sets(exercise, reps):
    exercise = exercise.strip()
    if not exercise or len(exercise) > 100:
        raise ValueError("Use an exercise name of 1–100 characters")
    if not 1 <= len(reps) <= 100 or any(type(n) is not int or not 1 <= n <= 10000 for n in reps):
        raise ValueError("Enter 1–100 sets, each with 1–10000 reps")
    return exercise


def weight_grams(kg):
    if kg is None:
        return None
    try:
        weight = Decimal(str(kg))
    except InvalidOperation as exc:
        raise ValueError("Enter a weight in kilograms") from exc
    if not weight.is_finite() or not 0 <= weight <= 10000:
        raise ValueError("Enter a finite weight between 0 and 10000 kg")
    scaled = weight * 1000
    if scaled != scaled.to_integral_value():
        raise ValueError("Weight supports up to three decimal places in kg")
    return int(scaled)


def record(store, day, exercise, reps, kg=None):
    day = iso_day(day)
    exercise = validate_sets(exercise, reps)
    grams = weight_grams(kg)
    with store.connection(write=True) as conn:
        conn.executemany(
            "INSERT INTO workout_sets(day, exercise, reps, grams) VALUES (?, ?, ?, ?)",
            [(day, exercise, n, grams) for n in reps],
        )


def day_sets(conn, day, exercise=None):
    """Read confirmed sets in original log order, retaining the stored load in grams."""
    sql = "SELECT exercise, reps, grams, grams/1000.0 AS kg FROM workout_sets WHERE day=?"
    params = (day,)
    if exercise is not None:
        sql += " AND exercise=?"
        params = (day, exercise)
    return conn.execute(sql + " ORDER BY id", params).fetchall()


def day_report(store, day=None):
    with store.connection() as conn:
        conn.execute("BEGIN")
        if day is None:
            day = conn.execute("SELECT max(day) FROM workout_sets WHERE day<=?",
                               (date.today().isoformat(),)).fetchone()[0]
            if day is None:
                return "截至今天还没有已入库的训练记录。"
        else:
            day = iso_day(day)
        rows = day_sets(conn, day)
    if not rows:
        return f"{day} 没有已入库的训练记录。"
    exercises = len({row["exercise"] for row in rows})
    reps = sum(row["reps"] for row in rows)
    lines = [f"{day} · {exercises} 个动作，共 {len(rows)} 组、{reps} 次"]
    lines.extend(f"{i}. {row['exercise']}  {format_set(row)}" for i, row in enumerate(rows, 1))
    return "\n".join(lines)


def week_context(store, end):
    """Fence all tool reads at the same append-only log ID as the inline counts."""
    start = date.fromordinal(max(1, date.fromisoformat(end).toordinal() - 6)).isoformat()
    with store.connection() as conn:
        snapshot = conn.execute("SELECT coalesce(max(id), 0) FROM workout_sets").fetchone()[0]
        bounds = (start, end, snapshot)
        totals = conn.execute(
            """SELECT count(DISTINCT day) AS logged_days, count(*) AS sets,
               coalesce(sum(reps), 0) AS reps, count(DISTINCT exercise) AS exercise_count
               FROM workout_sets WHERE day BETWEEN ? AND ? AND id<=?""", bounds,
        ).fetchone()
        exercises = conn.execute(
            """SELECT exercise, count(*) AS sets, sum(reps) AS reps FROM workout_sets
               WHERE day BETWEEN ? AND ? AND id<=? GROUP BY exercise
               ORDER BY sets DESC, exercise LIMIT 8""", bounds,
        ).fetchall()
    return snapshot, {"start": start, "end": end, **dict(totals),
                      "exercises": [dict(row) for row in exercises]}


def history(store, exercise, end, snapshot, offset=0, day=None):
    if not isinstance(exercise, str) or not exercise.strip():
        raise ValueError("Specify the exact exercise name")
    if type(offset) is not int or not 0 <= offset <= 2**31:
        raise ValueError("offset must be a nonnegative integer within range")
    if day is not None:
        iso_day(day)
    with store.connection() as conn:
        rows = conn.execute(
            """SELECT day, reps, grams/1000.0 AS kg FROM workout_sets
               WHERE exercise=? AND day<=? AND id<=coalesce(?, (SELECT max(id) FROM workout_sets))
               AND (? IS NULL OR day=?)
               ORDER BY day DESC, id DESC LIMIT 21 OFFSET ?""",
            (exercise.strip(), end, snapshot, day, day, offset),
        ).fetchall()
    return {"exercise": exercise.strip(), "through": end, "day_filter": day,
            "sets_newest_first": [dict(row) for row in rows[:20]],
            "next_offset": offset + 20 if len(rows) > 20 else None}


def mentioned_sessions(store, request, end, snapshot):
    """Inline the latest recorded day for up to three exercises named in the request."""
    with store.connection() as conn:
        matches = conn.execute(
            """SELECT exercise, max(day) AS day FROM workout_sets
               WHERE day<=? AND id<=? AND instr(?, exercise)>0 GROUP BY exercise
               ORDER BY length(exercise) DESC, exercise LIMIT 3""", (end, snapshot, request),
        ).fetchall()
        sessions = []
        for match in matches:
            rows = conn.execute(
                """SELECT reps, grams/1000.0 AS kg, count(*) OVER () AS total FROM workout_sets
                   WHERE exercise=? AND day=? AND id<=? ORDER BY id LIMIT 12""",
                (match["exercise"], match["day"], snapshot),
            ).fetchall()
            sessions.append({**dict(match), "total_sets": rows[0]["total"],
                             "first_sets_in_logged_order": [{"reps": r["reps"], "kg": r["kg"]} for r in rows]})
        return sessions


def report(week, latest, pages, decisions, pending):
    """Render factual claims directly from the same rows the worker observed."""
    lines = [f"{week['start']} 至 {week['end']}：有记录 {week['logged_days']} 天，"
             f"共 {week['sets']} 组、{week['reps']} 次。"]
    for exercise in week["exercises"]:
        lines.append(f"- {exercise['exercise']}：{exercise['sets']} 组，{exercise['reps']} 次")
    for session in latest:
        sets = "、".join(format_set(row) for row in session["first_sets_in_logged_order"])
        lines.append(f"\n最近一个{session['exercise']}训练日（{session['day']}），共 {session['total_sets']} 组：{sets}")
        if session["total_sets"] > len(session["first_sets_in_logged_order"]):
            lines.append("此处展示最先录入的 12 组。")
    for page in pages:
        scope = page["day_filter"] or f"截至 {page['through']}"
        lines.append(f"\n{page['exercise']} 历史查询（{scope}，由新到旧）")
        for row in page["sets_newest_first"]:
            lines.append(f"- {row['day']}：{format_set(row)}")
        if not page["sets_newest_first"]:
            lines.append("该页没有已记录的组。")
    answered = {r["question"]: r["answer"] for r in decisions if r["answer"] is not None}
    for question, answer in answered.items():
        lines.append(f"\n已确认 · {question} → {answer}")
    open_questions = [r["question"] for r in decisions if r["answer"] is None]
    for question in dict.fromkeys([*open_questions, *pending]):
        if question not in answered:
            lines.append(f"\n待你决定 · {question}")
    return "\n".join(lines)


def format_set(row):
    if row["kg"] is None:
        load = "自重"
    else:
        kg = f"{row['kg']:.3f}".rstrip("0").rstrip(".")
        load = f"{kg} kg"
    return f"{load} × {row['reps']}"
