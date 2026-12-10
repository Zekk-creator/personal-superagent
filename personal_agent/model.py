"""An Ollama worker with read-only access to thread-local note snapshots."""

from __future__ import annotations

import http.client
import json
import urllib.error
import urllib.request

from .store import Job, Store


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


class Ollama:
    def __init__(self, model, host):
        self.model = model
        self.url = host.rstrip("/") + "/api/chat"

    def chat(self, messages, *, tools):
        payload = {"model": self.model, "messages": messages, "stream": False}
        if tools:
            payload["tools"] = tools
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


def note_result(store, thread, call):
    function = call.get("function", {})
    args = function.get("arguments")
    if function.get("name") != "read_note" or not isinstance(args, dict):
        return {"error": "Expected read_note with a name and integer offset"}
    name, offset = args.get("name"), args.get("offset", 0)
    if not isinstance(name, str) or type(offset) is not int or offset < 0 or offset > 2**31:
        return {"error": "Invalid note name or offset"}
    return store.read_note(thread, name, offset)


def run_job(store: Store, job: Job, model):
    try:
        notes = [dict(row) for row in store.documents(job.thread)]
        messages = [{"role": "system", "content": SYSTEM}]
        if notes:
            index = json.dumps(notes, ensure_ascii=False)
            messages.append({"role": "user", "content": "Attached note snapshots (sizes in characters):\n" + index})
        for event in store.history(job.thread, recent=True):
            text = event["text"]
            if event["name"]:
                text += "\n[Attached note: " + event["name"] + "]"
            messages.append({"role": event["role"], "content": text})
        tools = [READ_NOTE] if any(note["size"] > len(note["preview"]) for note in notes) else []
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
                store.finish(job, reply=reply)
                return
            if not tools or len(calls) > 8:
                raise ValueError("Unexpected model tool calls")
            messages.append(answer)
            for call in calls:
                result = note_result(store, job.thread, call)
                messages.append({
                    "role": "tool", "tool_name": "read_note",
                    "content": json.dumps(result, ensure_ascii=False),
                })
        raise ValueError("Model exceeded its note-reading budget")
    except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError, AttributeError, RuntimeError) as exc:
        store.finish(job, error=str(exc) or type(exc).__name__)
