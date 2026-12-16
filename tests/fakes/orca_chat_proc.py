"""A stand-in for an agent process Orca's chat view starts (adapters/orca.py), run as its own
process so its command line, environment, folder and listening port are real:
  serve --stdio --port 0   OpenCode 2's private server under `opencode acp`: GET /api/session,
                           GET /api/session/<id>, POST /api/session/<id>/prompt; Basic auth
                           opencode:$OPENCODE_PASSWORD
  acp                      OpenCode 1's `opencode acp`, which listens like a TUI: GET /session,
                           GET /session/status, POST /session/<id>/prompt_async; no password
  app-server               Codex's `codex app-server`: holds
                           $CODEX_HOME/thread-writer-locks/$FAKE_THREAD.lock open
anything else              only waits
FAKE_SESSIONS: the session ids it holds (JSON list), made just after it started, in its folder.
FAKE_POSTS: a file each POST is appended to. Prints "ready" once set up."""
import base64
import json
import os
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

args = sys.argv[1:]
cwd = os.getcwd()
made = int(time.time() * 1000) + 1500  # after the start time, which is rounded down to seconds
ids = json.loads(os.environ.get("FAKE_SESSIONS") or "[]")
password = os.environ.get("OPENCODE_PASSWORD", "")


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, status, body=None):
        data = json.dumps(body).encode() if body is not None else b""
        self.send_response(status)
        self.send_header("Content-Length", str(len(data)))
        if data:
            self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(data)

    def _authorized(self):
        if "serve" not in args:
            return True
        want = "Basic " + base64.b64encode(f"opencode:{password}".encode()).decode()
        return self.headers.get("Authorization") == want

    def do_GET(self):
        if not self._authorized():
            return self._send(401)
        path = self.path.split("?")[0]
        if "serve" in args:
            rows = [{"id": i, "location": {"directory": cwd}, "time": {"created": made, "updated": made}}
                    for i in ids]
            if path == "/api/session":
                return self._send(200, {"data": rows})
            for r in rows:
                if path == f"/api/session/{r['id']}":
                    return self._send(200, {"data": r})
            return self._send(404)
        if path == "/session":
            return self._send(200, [{"id": i, "directory": cwd, "time": {"created": made, "updated": made}}
                                    for i in ids])
        if path == "/session/status":
            return self._send(200, {})
        return self._send(404)

    def do_POST(self):
        if not self._authorized():
            return self._send(401)
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        with open(os.environ["FAKE_POSTS"], "a") as f:
            f.write(json.dumps([self.path, body.decode()]) + "\n")
        return self._send(204)


if "serve" in args or "acp" in args:
    import threading

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
elif "app-server" in args:
    locks = os.path.join(os.environ["CODEX_HOME"], "thread-writer-locks")
    os.makedirs(locks, exist_ok=True)
    held = [open(os.path.join(locks, f"{t}.lock"), "a") for t in json.loads(os.environ["FAKE_THREADS"])]
print("ready", flush=True)
time.sleep(120)
