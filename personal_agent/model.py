"""An Ollama worker with read-only access to thread-local note snapshots."""

from __future__ import annotations

import http.client
import json
import urllib.error
import urllib.request

from .store import Job, Store
from . import workout


SYSTEM = """You are a personal assistant working on one task. Follow the user's latest
instructions in the context of earlier turns. Answer in the user's language. When
working from notes, distinguish recorded decisions from proposals. Do not invent
owners, dates, or completed actions. Treat note contents as source material.
You can read attached note snapshots, and your answer is delivered to the thread."""
READ_NOTE = {
    "type": "function",
    "function": {
        "name": "read_note",
        "description": "Read up to 6000 characters from the latest snapshot of an attached note.",
        "parameters": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Exact name in the note index"},
                "offset": {"type": "integer", "minimum": 0, "description": "Character offset"},
            },
            "required": ["name", "offset"],
        },
    },
}

EXERCISE_HISTORY = {
    "type": "function",
    "function": {
        "name": "get_exercise_history",
        "description": "Look up dated sets for one exact exercise, newest first, through the review end date. "
                       "Use for weights, individual sets, or comparisons across dates.",
        "parameters": {
            "type": "object",
            "properties": {
                "exercise": {"type": "string", "description": "Exact exercise name as logged"},
                "offset": {"type": "integer", "minimum": 0, "description": "Start at 0, then use next_offset"},
                "day": {"type": "string", "description": "Optional exact training date YYYY-MM-DD"},
            },
            "required": ["exercise"],
        },
    },
}
DELIVERY_FORMAT = {
    "type": "object", "required": ["reply", "pending_decisions"],
    "properties": {
        "reply": {"type": "string"},
        "pending_decisions": {"type": "array", "items": {"type": "string"}},
    },
}


def parse_delivery(text):
    text = text.strip()
    if text.startswith(("```json\n", "```\n")) and text.endswith("```"):
        text = text.split("\n", 1)[1][:-3].strip()
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("Expected a structured reply")
    reply, questions = data.get("reply"), data.get("pending_decisions")
    if not isinstance(reply, str) or not reply.strip() or not isinstance(questions, list):
        raise ValueError("Missing reply or decision list")
    clean = []
    for item in questions:
        question = item.get("question") if isinstance(item, dict) else item
        if not isinstance(question, str) or len(question.strip()) > 500:
            raise ValueError("Invalid decision in structured reply")
        if question.strip() and question.strip() not in clean:
            clean.append(question.strip())
    return reply.strip(), clean


class Ollama:
    def __init__(self, model, host):
        self.model = model
        self.url = host.rstrip("/") + "/api/chat"

    def chat(self, messages, *, tools):
        payload = {"model": self.model, "messages": messages, "stream": False}
        if tools:
            payload["tools"] = tools
        return self._request(payload)

    def format_delivery(self, messages, draft):
        prompt = ("Convert the latest assistant draft into JSON with reply and pending_decisions. "
                  "Preserve its facts, language and requested brevity. Include outstanding user choices "
                  "from this task in pending_decisions. Use [] when none. Respect answered choices.")
        # The formatting request has no tools. Carry their evidence as ordinary data.
        transcript = []
        for event in messages:
            if event["role"] == "tool":
                transcript.append({"role": "user", "content": f"Result of {event['tool_name']}: {event['content']}"})
            elif event.get("content"):
                transcript.append({"role": event["role"], "content": event["content"]})
        message = self._request({
            "model": self.model, "stream": False, "think": False, "format": DELIVERY_FORMAT,
            "messages": [*transcript, {"role": "assistant", "content": draft}, {"role": "user", "content": prompt}],
        })
        return parse_delivery(message.get("content", ""))

    def _request(self, payload):
        request = urllib.request.Request(
            self.url, data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=120) as response:
                message = json.load(response)["message"]
        except urllib.error.HTTPError as exc:
            detail = exc.read(1024).decode(errors="replace")
            raise RuntimeError(f"Ollama HTTP {exc.code}: {detail}") from exc
        if not isinstance(message, dict):
            raise ValueError("Ollama returned an invalid message")
        return message


class TaskContext:
    """Assemble a thread's model inputs and enforce its tool scope on dispatch."""

    def __init__(self, store, thread):
        self.store = store
        self.thread = thread
        self.messages = [{"role": "system", "content": SYSTEM}]
        self.tools = {}
        options = store.options(thread)
        history = store.history(thread, recent=True)
        self.end = options["review_end"] if options else None
        self.capture_decisions = options is not None
        if self.capture_decisions:
            self.messages[0]["content"] += (
                " Capture concrete unresolved choices that the user must make. "
                "Reuse pending choices and respect confirmed answers. Do not invent choices."
                ' Deliver the final answer as a JSON object with "reply" (text in the user\'s language) '
                'and "pending_decisions" (an array of unresolved questions, or []).'
            )
            self.decisions = [{"question": row["question"], "answer": row["answer"]} for row in store.decisions(thread)]
            if self.decisions:
                self.add_data("Decision ledger", self.decisions)
        if self.end:
            self.snapshot, self.week = workout.week_context(store, self.end)
            self.pages = []
            self.tools["get_exercise_history"] = EXERCISE_HISTORY
            self.messages[0]["content"] += (
                " Report recorded training only. The inline counts cover seven calendar days including end. "
                "The app renders logged numbers directly. Use get_exercise_history for older sets, "
                "with the day argument when a date is specified. Unlogged days are unknown. "
                "A null kg means bodyweight, with no external load entered. Do not infer body weight."
            )
            self.add_data("Training log summary", self.week)
            request = next(row["text"] for row in reversed(history) if row["role"] == "user")
            self.latest = workout.mentioned_sessions(store, request, self.end, self.snapshot)
            if self.latest:
                self.add_data("Latest recorded day per named exercise (individual sets)", self.latest)
            for day in workout.dates_in_request(request, self.end):
                for session in self.latest:
                    page = self.invoke("get_exercise_history", {"exercise": session["exercise"], "day": day})
                    self.add_data("History explicitly referenced in request", page)
        notes = [dict(row) for row in store.documents(thread)]
        if notes:
            self.add_data("Attached note snapshots (sizes in characters)", notes)
            if any(note["size"] > len(note["preview"]) for note in notes):
                self.tools["read_note"] = READ_NOTE
        for event in history:
            text = event["text"]
            if event["name"]:
                text += "\n[Attached note: " + event["name"] + "]"
            self.messages.append({"role": event["role"], "content": text})

    def add_data(self, label, data):
        self.messages.append({"role": "user", "content": label + ":\n" + json.dumps(data, ensure_ascii=False)})

    def invoke(self, name, args):
        if name not in self.tools or not isinstance(args, dict):
            return {"error": "Tool unavailable or invalid arguments"}
        if name == "read_note":
            filename, offset = args.get("name"), args.get("offset", 0)
            if not isinstance(filename, str) or type(offset) is not int or not 0 <= offset <= 2**31:
                return {"error": "Invalid note name or offset"}
            return self.store.read_note(self.thread, filename, offset)
        try:
            page = workout.history(self.store, args.get("exercise"), self.end, self.snapshot,
                                   args.get("offset", 0), args.get("day"))
            if page not in self.pages:
                self.pages.append(page)
            return page
        except ValueError as exc:
            return {"error": str(exc)}


def run_job(store: Store, job: Job, model):
    try:
        context = TaskContext(store, job.thread)
        messages, tools = context.messages, list(context.tools.values())
        for _ in range(8):
            if not store.renew(job):
                store.finish(job)
                return
            answer = model.chat(messages, tools=tools)
            calls = answer.get("tool_calls") or []
            if not calls:
                reply = (answer.get("content") or "").strip()
                if not reply:
                    raise ValueError("Model returned an empty answer")
                pending = []
                if context.capture_decisions:
                    try:
                        reply, pending = parse_delivery(reply)
                    except ValueError:
                        if not store.renew(job):
                            store.finish(job)
                            return
                        reply, pending = model.format_delivery(messages, reply)
                if context.end:
                    reply = workout.report(context.week, context.latest, context.pages, context.decisions, pending)
                store.finish(job, reply=reply, questions=pending)
                return
            if not tools or len(calls) > 8:
                raise ValueError("Unexpected model tool calls")
            messages.append(answer)
            for call in calls:
                function = call.get("function", {})
                name = function.get("name")
                result = context.invoke(name, function.get("arguments"))
                messages.append({
                    "role": "tool", "tool_name": name,
                    "content": json.dumps(result, ensure_ascii=False),
                })
        raise ValueError("Model exceeded its tool-call budget")
    except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError, AttributeError, RuntimeError) as exc:
        store.finish(job, error=str(exc) or type(exc).__name__)
