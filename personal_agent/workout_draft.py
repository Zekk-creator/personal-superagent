"""Offline Chinese workout shorthand, editable previews and atomic confirmation."""

from __future__ import annotations

import os
import re
import shlex
import unicodedata
from datetime import date
from pathlib import Path

from . import workout


BODYWEIGHT = {"俯卧撑", "引体向上", "卷腹", "仰卧起坐", "双杠臂屈伸", "波比跳"}
NUMBER = r"[0-9]+(?:\.[0-9]+)?"
LOAD = rf"(?:{NUMBER}\s*(?:公斤|千克|kg)|自重)"
CHANGE_VERB = r"(?:换(?:到|成|为)?|降到|减到|加到)"
CHANGE_PHRASE = rf"(?:最后(?:一|1)组)?(?:然后|接着|之后|再)?{CHANGE_VERB}"
CHANGE = re.compile(rf"[,、\s]*(?:{CHANGE_PHRASE}\s*|[,、]\s*)(?={LOAD})", re.I)
NAME = re.compile(r"^([^0-9,;、:×*+-]+?)\s*[:,]?\s*(?=[0-9]|自重)", re.I)
HAN_DIGITS = "零一二三四五六七八九"
HAN_COUNT = re.compile(r"([零〇一二两三四五六七八九十百]+)(?:点([零〇一二三四五六七八九]+))?"
                       r"(?=\s*(?:公斤|千克|kg|次|组|[,、;。]|$))", re.I)


def spoken_number(match):
    whole = match[1].replace("两", "二").replace("〇", "零")
    if len(whole) == 1 and whole in HAN_DIGITS:
        value = HAN_DIGITS.index(whole)
    else:
        # '一百二' may mean 120. Accept an explicit tens or zero place after hundreds.
        m = re.fullmatch(r"(?:([一二三四五六七八九])百)?(?:([一二三四五六七八九]?)十([一二三四五六七八九]?)|零([一二三四五六七八九]))?", whole)
        if not m or whole.startswith("零"):
            raise ValueError(f"数词「{match[0]}」不明确，请改用阿拉伯数字。")
        value = HAN_DIGITS.index(m[1]) * 100 if m[1] else 0
        if m[2] is not None:
            value += (HAN_DIGITS.index(m[2]) if m[2] else 1) * 10
        value += HAN_DIGITS.index(m[3] or m[4]) if m[3] or m[4] else 0
    fraction = match[2]
    if fraction:
        return str(value) + "." + "".join(str(HAN_DIGITS.index(c)) for c in fraction.replace("〇", "零"))
    return str(value)


def parse_reps(text):
    text = re.sub(r"^[\s,:×*]*(?:做了?|分别做)?\s*", "", text)
    repeated = re.fullmatch(r"([0-9]+)\s*组\s*[,、]?\s*每组\s*([0-9]+)\s*次?", text)
    if repeated:
        groups, reps = map(int, repeated.groups())
        if not 1 <= groups <= 100:
            raise ValueError("每段重量请记录 1 至 100 组。")
        return [reps] * groups
    if not re.fullmatch(r"[0-9]+\s*次?(?:\s*[,、]\s*[0-9]+\s*次?)*", text):
        raise ValueError(f"无法读出每组次数「{text}」。例如写 8、8、6 或 3组每组8次。")
    return [int(n) for n in re.findall(r"[0-9]+", text)]


def parse(text, explicit_day=None, *, today=None):
    if not text.strip() or len(text) > 8000:
        raise ValueError("请输入 1 至 8000 字的训练记录。")
    today = today or date.today()
    body = unicodedata.normalize("NFKC", text).strip().rstrip("。.")
    body = re.sub(r"^我(?=今天|昨天|前天|做了|练了)", "", body)
    prefix = re.match(r"^(今天|昨天|前天|[0-9]{4}-[0-9]{2}-[0-9]{2})[\s,:]*", body)
    day = workout.iso_day(explicit_day) if explicit_day else today.isoformat()
    if prefix:
        value = prefix[1]
        relative = {"今天": 0, "昨天": 1, "前天": 2}
        parsed = (date.fromordinal(today.toordinal() - relative[value]).isoformat()
                  if value in relative else workout.iso_day(value))
        if explicit_day and parsed != day:
            raise ValueError(f"原文日期 {parsed} 与 --date {day} 不一致。")
        day, body = parsed, body[prefix.end():]
    body = HAN_COUNT.sub(spoken_number, body)
    body = re.sub(rf"[;。\n]+\s*(?={CHANGE_PHRASE}\s*{LOAD})", ",", body, flags=re.I)
    body = re.sub(rf"[,、]?\s*(?:然后|接着|之后)(?!\s*{CHANGE_VERB})", ";", body)
    # A comma followed by another named exercise starts a new movement.
    body = re.sub(rf",\s*(?!{CHANGE_PHRASE})(?=(?:{'|'.join(sorted(BODYWEIGHT))})"
                  rf"|[A-Za-z\u3400-\u9fff ]+\s*{NUMBER}\s*(?:公斤|千克|kg))", ";", body, flags=re.I)
    rows = []
    for clause in re.split(r"[;。\n]+", body.strip(" ;\n")):
        clause = clause.strip()
        clause = re.sub(r"^(?:先|再|还)?(?:练了?|做了?)\s*", "", clause)
        match = NAME.match(clause)
        if not match:
            raise ValueError(f"请写明动作和每组次数：「{clause}」。")
        name = re.sub(r"(?:负重|做了?)\s*$", "", match[1]).strip()
        explicit_bodyweight = name.startswith("自重")
        if explicit_bodyweight:
            name = name[2:].strip()
        if not name or re.fullmatch(CHANGE_PHRASE, name) or re.search(r"(今天|昨天|前天|明天|上周|周[一二三四五六日天]|[年月日号])", name):
            raise ValueError(f"无法识别动作或训练日期「{name}」。可使用 --date YYYY-MM-DD。")
        for part in CHANGE.split(clause[match.end():].strip()):
            weight = re.match(rf"^({NUMBER})\s*(?:公斤|千克|kg)", part, re.I)
            if weight:
                grams, counts = workout.weight_grams(weight[1]), part[weight.end():]
            elif part.startswith("自重"):
                grams, counts = None, part[2:]
            elif name in BODYWEIGHT or explicit_bodyweight:
                grams, counts = None, part
            else:
                raise ValueError(f"「{name}」缺少负重单位。请写 60公斤 或明确写 自重，再提供次数。")
            reps = parse_reps(counts.strip())
            workout.validate_sets(name, reps)
            rows.extend((name, n, grams) for n in reps)
            if len(rows) > 100:
                raise ValueError("每份草稿最多支持 100 组。")
    return day, rows


def create(store, text, day=None):
    day, rows = parse(text, day)
    with store.connection(write=True) as conn:
        return _insert_draft(conn, day, text, rows)


def _insert_draft(conn, day, source, rows):
    draft = conn.execute("INSERT INTO workout_drafts(day, source) VALUES (?, ?)", (day, source)).lastrowid
    conn.executemany(
        "INSERT INTO workout_draft_sets(draft_id, position, exercise, reps, grams) VALUES (?, ?, ?, ?, ?)",
        ((draft, i, *row) for i, row in enumerate(rows, 1)),
    )
    return draft


def repeat(store, exercise, day, source_day=None):
    day = workout.iso_day(day)
    exercise = exercise.strip()
    if not exercise:
        raise ValueError("请提供要复用的动作名。")
    if source_day is not None and workout.iso_day(source_day) > day:
        raise ValueError("来源日期晚于本次训练日期。")
    with store.connection(write=True) as conn:
        if source_day is None:
            source_day = conn.execute(
                "SELECT max(day) FROM workout_sets WHERE exercise=? AND day<?", (exercise, day),
            ).fetchone()[0]
            if source_day is None:
                raise ValueError(f"{day} 之前没有「{exercise}」的已入库记录。")
        sets = workout.day_sets(conn, source_day, exercise)
        if not sets:
            raise ValueError(f"{source_day} 没有「{exercise}」的已入库记录。")
        source = f"复用 {source_day} 的「{exercise}」训练记录"
        return _insert_draft(conn, day, source, ((s["exercise"], s["reps"], s["grams"]) for s in sets))


def get_draft(conn, draft):
    row = conn.execute("SELECT * FROM workout_drafts WHERE id=?", (draft,)).fetchone()
    if row is None:
        raise ValueError(f"找不到草稿 #{draft}。")
    return row


def preview(store, draft):
    with store.connection() as conn:
        conn.execute("BEGIN")
        header = get_draft(conn, draft)
        rows = conn.execute(
            """SELECT position, exercise, reps, grams/1000.0 AS kg FROM workout_draft_sets
               WHERE draft_id=? ORDER BY position""", (draft,),
        ).fetchall()
    state = "已入库" if header["confirmed"] else "待确认"
    lines = [f"草稿 #{draft} · 第 {header['revision']} 版 · {state} · {header['day']}",
             f"来源：{header['source']}", f"{len({r['exercise'] for r in rows})} 个动作，共 {len(rows)} 组"]
    lines.extend(f"{r['position']}. {r['exercise']}  {workout.format_set(r)}" for r in rows)
    if not header["confirmed"] and rows:
        command = ["personal-agent"]
        default_home = Path(os.environ.get("PERSONAL_AGENT_HOME", "~/.personal-agent")).expanduser().resolve()
        if store.path.parent.resolve() != default_home:
            command.extend(["--home", str(store.path.parent.resolve())])
        command.extend(["workout", "confirm", str(draft), "--revision", str(header["revision"])])
        lines.append("确认入库：" + shlex.join(command))
    return "\n".join(lines)


def check_version(header, revision):
    if revision != header["revision"]:
        raise ValueError(f"草稿已更新到第 {header['revision']} 版，请重新执行 workout preview {header['id']}。")


def add_set(store, draft, revision, exercise, reps, kg=None):
    exercise = workout.validate_sets(exercise, [reps])
    grams = workout.weight_grams(kg)
    with store.connection(write=True) as conn:
        header = get_draft(conn, draft)
        check_version(header, revision)
        if header["confirmed"]:
            raise ValueError("这份草稿已入库。")
        # Keep existing line numbers stable, including when the last line was removed.
        position = conn.execute(
            """SELECT coalesce(max(position), 0)+1 FROM (
                   SELECT max(position) AS position FROM workout_draft_sets WHERE draft_id=?
                   UNION ALL SELECT max(position) FROM workout_draft_removed_rows WHERE draft_id=?
               )""", (draft, draft),
        ).fetchone()[0]
        conn.execute("INSERT INTO workout_draft_sets(draft_id, position, exercise, reps, grams) VALUES (?, ?, ?, ?, ?)",
                     (draft, position, exercise, reps, grams))
        conn.execute("UPDATE workout_drafts SET revision=revision+1 WHERE id=?", (draft,))


def remove_set(store, draft, revision, position):
    with store.connection(write=True) as conn:
        header = get_draft(conn, draft)
        check_version(header, revision)
        if header["confirmed"]:
            raise ValueError("这份草稿已入库。")
        deleted = conn.execute("DELETE FROM workout_draft_sets WHERE draft_id=? AND position=?", (draft, position))
        if not deleted.rowcount:
            raise ValueError(f"草稿 #{draft} 没有第 {position} 行。")
        conn.execute("INSERT INTO workout_draft_removed_rows VALUES (?, ?)", (draft, position))
        conn.execute("UPDATE workout_drafts SET revision=revision+1 WHERE id=?", (draft,))


def edit(store, draft, position, *, reps=None, kg=None, bodyweight=False):
    if reps is None and kg is None and not bodyweight:
        raise ValueError("请提供 --reps、--kg 或 --bodyweight。")
    with store.connection(write=True) as conn:
        header = get_draft(conn, draft)
        if header["confirmed"]:
            raise ValueError("这份草稿已入库。")
        row = conn.execute("SELECT * FROM workout_draft_sets WHERE draft_id=? AND position=?",
                           (draft, position)).fetchone()
        if not row:
            raise ValueError(f"草稿 #{draft} 没有第 {position} 行。")
        reps = row["reps"] if reps is None else reps
        workout.validate_sets(row["exercise"], [reps])
        grams = workout.weight_grams(kg) if bodyweight or kg is not None else row["grams"]
        conn.execute("UPDATE workout_draft_sets SET reps=?, grams=? WHERE draft_id=? AND position=?",
                     (reps, grams, draft, position))
        conn.execute("UPDATE workout_drafts SET revision=revision+1 WHERE id=?", (draft,))


def confirm(store, draft, revision):
    with store.connection(write=True) as conn:
        header = get_draft(conn, draft)
        check_version(header, revision)
        if header["confirmed"]:
            return False
        inserted = conn.execute(
            """INSERT INTO workout_sets(day, exercise, reps, grams)
               SELECT ?, exercise, reps, grams FROM workout_draft_sets WHERE draft_id=? ORDER BY position""",
            (header["day"], draft),
        )
        if not inserted.rowcount:
            raise ValueError("草稿没有训练组，请先添加一组再确认。")
        conn.execute("UPDATE workout_drafts SET confirmed=1 WHERE id=?", (draft,))
    return True
