"""A tiny OpenAI-compatible chat server for driving a real agent tool with no account (Kimi Code
in tests/test_kimi_slow.py). POST /v1/chat/completions, streamed or not, answers every request
with one short text; anything else is 404 (Kimi's own client-config lookups, as its test kit's
stub does). Each request body is appended to <log> as one JSON line, so a test can read what
reached the model. A user message holding `wait:<seconds>` is answered that much later, so a
test can watch a turn that runs; one holding `call:<tool>:<text>` is answered with a call of the
offered tool whose name ends in `kaptyorka__<tool>` with {"text": <text>}, one holding
`spawn:<prompt>` with a call of Kimi's Agent tool (a subagent with that prompt); once the call's
result is back, with text.

Run: python3 openai_server.py <port> <log>"""
import json
import re
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LOG = sys.argv[2] if len(sys.argv) > 2 else ""


def _text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(str(p.get("text", "")) for p in content if isinstance(p, dict))
    return ""


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def _send(self, status: int, body: bytes, kind: str = "application/json") -> None:
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.rstrip("/").endswith("/models"):
            self._send(200, json.dumps({"object": "list", "data": [
                {"id": "fake-1", "object": "model", "owned_by": "test"}]}).encode())
            return
        self._send(404, b'{"error": "not found"}')

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b""
        if not self.path.split("?")[0].endswith("/chat/completions"):
            self._send(404, b'{"error": "not found"}')
            return
        try:
            req = json.loads(raw or b"{}")
        except ValueError:
            self._send(400, b'{"error": "bad json"}')
            return
        if LOG:
            with open(LOG, "a") as f:
                f.write(json.dumps(req) + "\n")
        users = [_text(m.get("content")) for m in req.get("messages", [])
                 if isinstance(m, dict) and m.get("role") == "user"]
        users = [u for u in users if not u.lstrip().startswith("<system-reminder>")]
        last = users[-1] if users else ""
        msgs = [m for m in req.get("messages", []) if isinstance(m, dict)]
        after_user = msgs[max((i for i, m in enumerate(msgs) if m.get("role") == "user"
                               and not _text(m.get("content")).lstrip().startswith("<system-reminder>")),
                              default=0):]
        call = re.search(r"call:(\w+):(\S+)", last)
        tool = next((t["function"]["name"] for t in req.get("tools") or []
                     if isinstance(t, dict) and call
                     and str(t.get("function", {}).get("name", "")).endswith(f"kaptyorka__{call.group(1)}")),
                    None)
        if "spawn:" in last and not any(m.get("role") == "tool" for m in after_user):
            prompt = last.split("spawn:", 1)[1].strip() or "sub task"
            self._tool_call(req, "Agent", json.dumps({"prompt": prompt, "description": "sub task"}))
            return
        if tool and not any(m.get("role") == "tool" for m in after_user):
            self._tool_call(req, tool, json.dumps({"text": call.group(2)}))
            return
        m = re.search(r"wait:(\d+(?:\.\d+)?)", last)
        if m:
            time.sleep(min(float(m.group(1)), 120))
        reply = f"ack {len(users)}"
        usage = {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12}
        made = int(time.time())
        if not req.get("stream"):
            self._send(200, json.dumps({
                "id": "chatcmpl-fake", "object": "chat.completion", "created": made,
                "model": req.get("model", "fake-1"),
                "choices": [{"index": 0, "finish_reason": "stop",
                             "message": {"role": "assistant", "content": reply}}],
                "usage": usage}).encode())
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()

        def chunk(delta, finish=None, extra=None):
            body = {"id": "chatcmpl-fake", "object": "chat.completion.chunk", "created": made,
                    "model": req.get("model", "fake-1"),
                    "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
            if extra:
                body.update(extra)
            self.wfile.write(b"data: " + json.dumps(body).encode() + b"\n\n")
            self.wfile.flush()

        chunk({"role": "assistant", "content": reply})
        chunk({}, "stop", {"usage": usage})
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()
        self.close_connection = True


    def _tool_call(self, req, name, arguments):
        made = int(time.time())
        call = {"index": 0, "id": "call_fake_1", "type": "function",
                "function": {"name": name, "arguments": arguments}}
        if not req.get("stream"):
            self._send(200, json.dumps({
                "id": "chatcmpl-fake", "object": "chat.completion", "created": made,
                "model": req.get("model", "fake-1"),
                "choices": [{"index": 0, "finish_reason": "tool_calls", "message": {
                    "role": "assistant", "content": None, "tool_calls": [
                        {k: v for k, v in call.items() if k != "index"}]}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12}}).encode())
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Connection", "close")
        self.end_headers()
        for delta, finish in (({"role": "assistant", "tool_calls": [call]}, None), ({}, "tool_calls")):
            body = {"id": "chatcmpl-fake", "object": "chat.completion.chunk", "created": made,
                    "model": req.get("model", "fake-1"),
                    "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
            if finish:
                body["usage"] = {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12}
            self.wfile.write(b"data: " + json.dumps(body).encode() + b"\n\n")
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()
        self.close_connection = True


if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", int(sys.argv[1])), Handler).serve_forever()
